/* viread: VI bytes -> the files `pylabview -x` writes for that VI, in memory.
 *
 * Every rule here is pylabview's (runtime/app/pylabview), for files of LabVIEW 2020 and later. A construct this file does
 * not know, or that no VI of the test corpus has, is never guessed: bail() gives up on the whole VI and the caller runs
 * pylabview.
 *
 * Globals and no locks: the caller loads the DLL with ctypes.PyDLL, which holds the GIL for the call.
 */
#include <setjmp.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <zlib.h>
#ifdef _WIN32
#define EXPORT __declspec(dllexport)
#else
#define EXPORT __attribute__((visibility("default")))
#define __mingw_vsnprintf vsnprintf
#define __mingw_sprintf sprintf
#endif

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int32_t s32;
typedef int64_t s64;
#include "viread_tables.h"

#define LIST_LIMIT 4095   /* pylabview's typedesc_list_limit */
#define MAX_DEPTH 200     /* of nested types and heap nodes; Python would stop at about 1000 frames */

/* ---- errors ---- */

static jmp_buf bail_jmp, raw_jmp; /* raw_jmp: pylabview itself gives up on the section and stores it raw */
static char reason[200];

static __attribute__((noreturn, format(gnu_printf, 1, 2))) void bail(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    __mingw_vsnprintf(reason, sizeof reason, fmt, ap);
    va_end(ap);
    longjmp(bail_jmp, 1);
}

/* ---- memory: one arena for each call ---- */

typedef struct Chunk { struct Chunk *next; size_t size; } Chunk;
static Chunk *chunks;
static char *arena, *arena_end;

static void *alloc(size_t n) {
    n = (n + 7) & ~(size_t)7;
    if ((size_t)(arena_end - arena) < n) {
        size_t size = n > 1 << 20 ? n : 1 << 20;
        Chunk *c = malloc(sizeof(Chunk) + 8 + size);
        if (!c) bail("out of memory");
        c->next = chunks;
        chunks = c;
        arena = (char *)(((uintptr_t)(c + 1) + 7) & ~(uintptr_t)7);
        arena_end = arena + size;
    }
    void *p = arena;
    arena += n;
    return p;
}
static void *zalloc(size_t n) { return memset(alloc(n), 0, n); }

typedef struct { char *p; size_t len, cap; } Buf;
static Buf out;

static void grow(Buf *b, size_t n) {
    if (b->cap - b->len >= n) return;
    size_t cap = b->cap ? b->cap : 1 << 20;
    while (cap - b->len < n) cap *= 2;
    char *p = realloc(b->p, cap);
    if (!p) bail("out of memory");
    b->p = p;
    b->cap = cap;
}
static inline void put(Buf *b, const char *s, size_t n) {
    grow(b, n);
    memcpy(b->p + b->len, s, n);
    b->len += n;
}

/* Text of the tree: mac_roman bytes, or utf-8 ones when `utf8` (file names, which come from the caller). */
typedef struct { const char *p; u32 len; u8 utf8; } Str;

static Str str(const char *s) { return (Str){s, (u32)strlen(s), 0}; }
static Str strn(const void *s, size_t n) { return (Str){s, (u32)n, 0}; }
static __attribute__((format(gnu_printf, 1, 2))) Str strf(const char *fmt, ...) {
    char tmp[1024];
    va_list ap;
    va_start(ap, fmt);
    int n = __mingw_vsnprintf(tmp, sizeof tmp, fmt, ap);
    va_end(ap);
    if (n < 0 || n >= (int)sizeof tmp) bail("text too long");
    char *p = alloc(n + 1);
    memcpy(p, tmp, n + 1);
    return (Str){p, n, 0};
}
static Str hexs(const u8 *p, size_t n, int upper) {
    const char *d = upper ? "0123456789ABCDEF" : "0123456789abcdef";
    char *t = alloc(2 * n + 1);
    for (size_t i = 0; i < n; i++) t[2 * i] = d[p[i] >> 4], t[2 * i + 1] = d[p[i] & 15];
    t[2 * n] = 0;
    return strn(t, 2 * n);
}
static Str ints(s64 v) {
    char tmp[24], *e = tmp + 24, *q = e;
    u64 u = v < 0 ? 0 - (u64)v : (u64)v;
    do *--q = '0' + u % 10; while (u /= 10);
    if (v < 0) *--q = '-';
    char *p = alloc(e - q);
    memcpy(p, q, e - q);
    return strn(p, e - q);
}

/* ---- the XML tree ---- */

typedef struct Attr { struct Attr *next; const char *name; Str val; } Attr;
typedef struct Node {
    struct Node *first, *last, *next;
    Attr *attrs, *last_attr;
    const char *tag; /* 0 for a comment */
    Str text;        /* p = 0 is Python's None */
} Node;

static Node *node(Node *parent, const char *tag) {
    Node *n = zalloc(sizeof(Node));
    n->tag = tag;
    if (parent) {
        if (parent->last) parent->last->next = n; else parent->first = n;
        parent->last = n;
    }
    return n;
}
/* The children of `from`, made before the place for them was known, go to `n`. */
static void adopt(Node *n, const Node *from) { n->first = from->first; n->last = from->last; }
static Node *comment(Node *parent, Str text) {
    Node *n = node(parent, 0);
    n->text = text;
    return n;
}
static Node *textnode(Node *parent, const char *tag, Str text) {
    Node *n = node(parent, tag);
    n->text = text;
    return n;
}
/* A name that is there keeps its place and takes the new value, as in a dict. */
static void attr(Node *n, const char *name, Str val) {
    Attr *a;
    for (a = n->attrs; a; a = a->next)
        if (a->name == name || !strcmp(a->name, name)) { a->val = val; return; }
    a = alloc(sizeof(Attr));
    *a = (Attr){0, name, val};
    if (n->last_attr) n->last_attr->next = a; else n->attrs = a;
    n->last_attr = a;
}
static void attri(Node *n, const char *name, s64 v) { attr(n, name, ints(v)); }
#define attrf(n, name, ...) attr(n, name, strf(__VA_ARGS__))
static void inline_(Node *n) { attr(n, "Format", str("inline")); }

static u32 put_char(char *q, u8 c, int utf8) {
    if (c < 0x80 || utf8) { q[0] = c; return 1; }
    u32 u = MAC_ROMAN[c - 0x80];
    if (u < 0x800) { q[0] = 0xC0 | u >> 6; q[1] = 0x80 | (u & 63); return 2; }
    q[0] = 0xE0 | u >> 12; q[1] = 0x80 | (u >> 6 & 63); q[2] = 0x80 | (u & 63);
    return 3;
}
static u32 put_ref(char *q, u8 c) { return __mingw_sprintf(q, "&#x%02X;", c); }

/* LVxml._escape_cdata: text with control characters goes into a CDATA section, with those characters written as
 * references and nothing else escaped. */
static void put_text(Str s) {
    grow(&out, 6 * (size_t)s.len + 16);
    char *q = out.p + out.len;
    int control = 0;
    for (u32 i = 0; i < s.len; i++) {
        u8 c = s.p[i];
        if (c < 32 && c != '\t' && c != '\n') { control = 1; break; }
    }
    if (control) memcpy(q, "<![CDATA[", 9), q += 9;
    for (u32 i = 0; i < s.len; i++) {
        u8 c = s.p[i];
        if (c < 32 && c != '\t' && c != '\n') q += put_ref(q, c);
        else if (!control && c == '&') memcpy(q, "&amp;", 5), q += 5;
        else if (!control && c == '<') memcpy(q, "&lt;", 4), q += 4;
        else if (!control && c == '>') memcpy(q, "&gt;", 4), q += 4;
        else q += put_char(q, c, s.utf8);
    }
    if (control) memcpy(q, "]]>", 3), q += 3;
    out.len = q - out.p;
}
/* LVxml._escape_attrib */
static void put_attr(Str s) {
    grow(&out, 6 * (size_t)s.len);
    char *q = out.p + out.len;
    for (u32 i = 0; i < s.len; i++) {
        u8 c = s.p[i];
        if (c < 32) q += put_ref(q, c);
        else if (c == '&') memcpy(q, "&amp;", 5), q += 5;
        else if (c == '<') memcpy(q, "&lt;", 4), q += 4;
        else if (c == '>') memcpy(q, "&gt;", 4), q += 4;
        else if (c == '"') memcpy(q, "&quot;", 6), q += 6;
        else q += put_char(q, c, s.utf8);
    }
    out.len = q - out.p;
}
static void put_indent(int level) {
    grow(&out, 1 + 2 * level);
    out.p[out.len] = '\n';
    memset(out.p + out.len + 1, ' ', 2 * level);
    out.len += 1 + 2 * level;
}
/* ElementTree's writer after pretty_element_tree_heap: the closing tag stands at the indent of the children. */
static void put_node(const Node *n, int level) {
    if (!n->tag) {
        put(&out, "<!--", 4);
        grow(&out, 3 * (size_t)n->text.len);
        for (u32 i = 0; i < n->text.len; i++) out.len += put_char(out.p + out.len, n->text.p[i], n->text.utf8);
        put(&out, "-->", 3);
        return;
    }
    size_t taglen = strlen(n->tag);
    put(&out, "<", 1);
    put(&out, n->tag, taglen);
    for (const Attr *a = n->attrs; a; a = a->next) {
        put(&out, " ", 1);
        put(&out, a->name, strlen(a->name));
        put(&out, "=\"", 2);
        put_attr(a->val);
        put(&out, "\"", 1);
    }
    if (!n->first && !n->text.len) { put(&out, " />", 3); return; }
    put(&out, ">", 1);
    if (n->text.p) put_text(n->text);
    else put_indent(level + 1);
    for (const Node *c = n->first; c; c = c->next) {
        put_node(c, level + 1);
        put_indent(level + 1);
    }
    put(&out, "</", 2);
    put(&out, n->tag, taglen);
    put(&out, ">", 1);
}
static void put_document(const Node *root) {
    static const char head[] = "<?xml version='1.0' encoding='utf-8'?>\n";
    put(&out, head, sizeof head - 1);
    put_node(root, 0);
    put_indent(0);
}

/* ---- the files of the bundle: records [u32 kind][u32 name length][u32 data length][name][data] in `out` ----
 * kind 0: the bytes of the file. kind 1: a 32x32 icon, as a palette of 256 RGB colours and a byte for each pixel. The
 * caller makes the PNG when somebody wants the file. */

static size_t file_begin(u32 kind, Str name) {
    u32 head[3] = {kind, name.len, 0};
    size_t at = out.len;
    put(&out, (char *)head, 12);
    put(&out, name.p, name.len);
    return at;
}
static void file_end(size_t at) {
    u32 head[3];
    memcpy(head, out.p + at, 12);
    size_t len = out.len - at - 12 - head[1];
    if (len > 0xFFFFFFFFu) bail("file too long");
    head[2] = (u32)len;
    memcpy(out.p + at, head, 12);
}
static Str fname(Str base, const char *suffix) {
    size_t n = strlen(suffix);
    char *p = alloc(base.len + n + 1);
    memcpy(p, base.p, base.len);
    memcpy(p + base.len, suffix, n + 1);
    return (Str){p, base.len + (u32)n, 1};
}
#define fnamef(base, ...) fname(base, strf(__VA_ARGS__).p)
/* A sidecar file and the attributes that name it. */
static void sidecar(Node *n, Str name, u32 kind, const char *format, const u8 *p, size_t len) {
    size_t at = file_begin(kind, name);
    put(&out, (const char *)p, len);
    file_end(at);
    attr(n, "Format", str(format));
    attr(n, "File", name);
}

/* ---- big endian reader ---- */

typedef struct { const u8 *p; u32 len, pos; } Rd;

static const u8 *rd(Rd *r, u32 n) {
    if (r->len - r->pos < n) bail("short read"); /* Python reads on with what is there */
    const u8 *p = r->p + r->pos;
    r->pos += n;
    return p;
}
static u32 be16(const u8 *p) { return p[0] << 8 | p[1]; }
static u32 be32(const u8 *p) { return (u32)p[0] << 24 | p[1] << 16 | p[2] << 8 | p[3]; }
static u64 be64(const u8 *p) { return (u64)be32(p) << 32 | be32(p + 4); }
static u32 r8(Rd *r) { return *rd(r, 1); }
static u32 r16(Rd *r) { return be16(rd(r, 2)); }
static u32 r32(Rd *r) { return be32(rd(r, 4)); }
static u64 r64(Rd *r) { return be64(rd(r, 8)); }
static u32 ru2p2(Rd *r) {
    u32 v = r16(r);
    return v & 0x8000 ? (v & 0x7FFF) << 16 | r16(r) : v;
}
static void align(Rd *r, u32 to) { if (r->pos % to) rd(r, to - r->pos % to); }
static Str rpstr(Rd *r, u32 padto) {
    u32 n = r8(r);
    Str s = strn(rd(r, n), n);
    if ((n + 1) % padto) rd(r, padto - (n + 1) % padto);
    return s;
}
static Str rlstr(Rd *r) {
    u32 n = r32(r);
    if (n > 0x20000000) bail("string of %u bytes", n);
    return strn(rd(r, n), n);
}
static u32 rcount(Rd *r) {
    u32 n = r32(r);
    if (n > LIST_LIMIT) bail("list of %u", n);
    return n;
}

static Str float64(const u8 *p) {
    u64 bits = be64(p);
    double d;
    memcpy(&d, &bits, 8);
    if (d != d) bail("NaN");
    if (d > -1e15 && d < 1e15 && d == (double)(s64)d && (d != 0 || !bits))
        return strf("%lld (0x%016llX)", (long long)d, (unsigned long long)bits);
    return strf("%.17g (0x%016llX)", d, (unsigned long long)bits);
}
static Str float32(const u8 *p) {
    u32 bits = be32(p);
    float f;
    memcpy(&f, &bits, 4);
    if (f != f) bail("NaN");
    return strf("%.9g (0x%08X)", (double)f, bits);
}
static Str quad(const u8 *p) {
    if (be64(p + 8) == 0)
        for (size_t i = 0; i < sizeof QUADS / sizeof *QUADS; i++)
            if (QUADS[i].hi == be64(p)) return str(QUADS[i].text);
    bail("extended float");
}
static Str name_or_int(const char *const *names, u32 count, u32 v) {
    return v < count && names[v] ? str(names[v]) : ints(v);
}
static Str pretty_ident(const u8 *p) {
    char *s = alloc(5), *q = s;
    for (int i = 0; i < 4; i++) {
        int letter = (p[i] | 32) >= 'a' && (p[i] | 32) <= 'z';
        if (p[i] >= 128 || (q == s && !letter)) bail("identifier %02X%02X%02X%02X", p[0], p[1], p[2], p[3]);
        if (p[i] == '#') bail("identifier with #");
        if (letter || (p[i] >= '0' && p[i] <= '9') || p[i] == '_' || p[i] == '-') *q++ = p[i];
    }
    if (q - s < 3) bail("identifier %02X%02X%02X%02X", p[0], p[1], p[2], p[3]);
    *q = 0;
    return strn(s, q - s);
}
static void bits(Node *n, const BitName *names, u32 value, u32 skip) {
    for (; names->name; names++)
        if (!(names->mask & skip) && (names->always || value & names->mask))
            attri(n, names->name, (value & names->mask) >> __builtin_ctz(names->mask));
}

/* ---- the container ---- */

typedef struct { s32 idx; Str name; const u8 *data; u32 size; } Section;
typedef struct { Str ident; const char *doc; Section *sect; u32 count; } Block;

static Block *blocks;
static u32 block_count;
static Str base;       /* of the file names, utf-8 */
static u32 version;    /* of the file, as encoded in LVSR */

static Block *find_block(const char *ident) {
    for (u32 i = 0; i < block_count; i++)
        if (!memcmp(blocks[i].ident.p, ident, 4)) return &blocks[i];
    return 0;
}
static void version_attrs(Node *n, u32 v) {
    static const char *const stages[] = {"unknown", "development", "alpha", "beta", "release"};
    u32 stage = v >> 13 & 7;
    if (stage > 4) bail("version %08X", v);
    attri(n, "Major", (v >> 28) * 10 + (v >> 24 & 15));
    attri(n, "Minor", v >> 20 & 15);
    attri(n, "Bugfix", v >> 16 & 15);
    attr(n, "Stage", str(stages[stage]));
    attri(n, "Build", (v >> 12 & 1) * 1000 + (v >> 8 & 15) * 100 + (v >> 4 & 15) * 10 + (v & 15));
}

/* Data of a zlib coded section, after the size checks of Block.getData. */
static Rd inflate_section(const Section *s) {
    if (s->size < 6) bail("no coded data");
    u32 size = s->size - 4, usize = be32(s->data);
    if ((size > 16 && usize < size / 2) || (size > 128 && usize < (u64)size * 9 / 10) || usize > (u64)size * 1032)
        bail("odd size of coded data");
    u8 *p = alloc((size_t)usize + 1);
    uLongf got = usize + 1;
    if (uncompress(p, &got, s->data + 4, size) != Z_OK || got != usize) bail("bad coded data");
    return (Rd){p, usize, 0};
}

#include "viread_types.h"
#include "viread_heap.h"
#include "viread_blocks.h"

/* The resource file: two headers, the list of blocks, the list of their sections, the names of the sections. */
static Node *container(const u8 *data, u32 len) {
    Rd r = {data, len, 0};
    const u8 *h;
    u32 at = 0;
    for (int hops = 0;; hops++) {
        h = rd(&r, 32);
        if (memcmp(h, "RSRC\r\n\0\3", 8) || (memcmp(h + 8, "LVIN", 4) && memcmp(h + 8, "LVCC", 4)) || memcmp(h + 12, "LBVW", 4))
            bail("not a VI");
        u32 next = be32(h + 16);
        if (next == at) break;
        if (next < at || hops > 8 || next > len) bail("bad header");
        r.pos = at = next;
    }
    u32 info_size = be32(h + 20), data_at = be32(h + 24), data_size = be32(h + 28);
    if (data_at < 32 || data_at > len || data_size > len - data_at || info_size > len - at) bail("bad header");
    rd(&r, 8);
    if (r32(&r) != 32 || r32(&r) != 52) bail("bad header");
    r.pos = at + 52;
    block_count = r32(&r) + 1;
    if (block_count > 512) bail("%u blocks", block_count);
    blocks = zalloc(block_count * sizeof(Block));
    u32 starts = r.pos + block_count * 12, total = 0;
    for (u32 i = 0; i < block_count; i++) {
        Block *b = &blocks[i];
        b->ident = pretty_ident(rd(&r, 4));
        b->count = r32(&r) + 1;
        if (r32(&r) != 4 + block_count * 12 + total * 20) bail("sections out of order");
        for (u32 j = 0; j < i; j++)
            if (!memcmp(blocks[j].ident.p, b->ident.p, 4)) bail("two %s blocks", b->ident.p);
        if (b->count > 65536 || (total += b->count) > len) bail("%u sections", b->count);
    }
    rd(&r, total * 20);
    u32 names = r.pos;
    s64 last_name = -1;
    for (u32 i = 0; i < block_count; i++) {
        Block *b = &blocks[i];
        b->sect = zalloc(b->count * sizeof(Section));
        for (u32 j = 0; j < b->count; j++) {
            Section *s = &b->sect[j];
            const u8 *q = data + starts;
            starts += 20;
            u32 name_at = be32(q + 4), sect_at = be32(q + 12);
            s->idx = (s32)be32(q);
            for (u32 k = 0; k < j; k++) if (b->sect[k].idx == s->idx) bail("section twice");
            if (name_at != 0xFFFFFFFF) {
                if ((u64)names + name_at >= (u64)at + info_size) bail("bad name");
                if (name_at <= last_name) bail("names out of order");
                last_name = name_at;
                r.pos = names + name_at;
                s->name = rpstr(&r, 1);
                if (s->name.len >= 12 && !memcmp(s->name.p, "PTH", 3)) bail("path as a name");
            }
            if ((u64)sect_at + 4 > data_size) bail("bad section");
            r.pos = data_at + sect_at;
            s->size = r32(&r);
            if (s->size > data_size - sect_at - 4) bail("bad section");
            s->data = rd(&r, s->size);
        }
    }
    Node *root = node(0, "RSRC");
    attri(root, "FormatVersion", 3);
    attr(root, "Type", strn(h + 8, 4));
    attr(root, "Encoding", str("mac_roman"));
    return root;
}

static void decode(const u8 *data, u32 len) {
    Node *root = container(data, len);
    Block *lvsr = find_block("LVSR");
    if (!lvsr || lvsr->count != 1 || lvsr->sect[0].size < 4) bail("no LVSR");
    version = be32(lvsr->sect[0].data);
    if (version < 0x20000000) bail("file version %08X", version);
    if (base.p[0] == '-' || base.p[0] == '+') bail("file name"); /* pylabview changes the first character */
    read_types();
    read_heap_types();
    for (u32 i = 0; i < block_count; i++) block(node(root, blocks[i].ident.p), &blocks[i]);
    size_t at = file_begin(0, fname(base, ".xml"));
    put_document(root);
    file_end(at);
}

/* Decode a VI. `name` is its file name without the extension, utf-8. Gives the records of the bundle (see file_begin),
 * which viread_free frees, or 0 with the reason in viread_reason(). */
EXPORT const char *viread(const u8 *data, u32 len, const char *name, size_t *size) {
    const char *got = 0;
    out = (Buf){0};
    chunks = 0;
    arena = arena_end = 0;
    base = str(name);
    base.utf8 = 1;
    if (!setjmp(bail_jmp)) {
        decode(data, len);
        *size = out.len;
        got = out.p;
    } else free(out.p);
    for (Chunk *c = chunks, *next; c; c = next) next = c->next, free(c);
    return got;
}
EXPORT void viread_free(char *p) { free(p); }
EXPORT const char *viread_reason(void) { return reason; }

/* ---- constants in a diagram heap ---- */

/* One bDConstDCO of a heap, as viread_consts gives it. Offsets count from the start of the heap's bytes. */
typedef struct {
    s32 dco_uid, ddo_uid;  /* -1: no uid attribute */
    u32 item, head, end;   /* the ConstValue item: where it starts, where its size and content start, where it ends;
                              item is 0xFFFFFFFF without one */
    u32 twice;             /* the constant holds two ConstValue or two ddo items: patch nothing */
} Const;

/* Finds every bDConstDCO in the bytes of a BDHb heap (the inflated section: a u32 length, then the items), with the
 * place of its ConstValue item, so a caller can put a new value there without decoding the heap. Walks the items by the
 * rules of heap() and builds nothing. Gives an array of Const, which viread_free frees, or 0 with the reason in
 * viread_reason(). */
EXPORT const char *viread_consts(const u8 *data, u32 len, size_t *size) {
    typedef struct { const ClassInfo *owner; int is_const; Const c; } Open;
    static Open stack[MAX_DEPTH];
    const ClassInfo *const_class = 0;
    for (u32 i = 0; i < CLASS_COUNT; i++)
        if (CLASSES[i].name && !strcmp(CLASSES[i].name, "bDConstDCO")) const_class = &CLASSES[i];
    const char *got = 0;
    out = (Buf){0};
    if (!setjmp(bail_jmp)) {
        if (!const_class) bail("no bDConstDCO class");
        Rd r = {data, len, 0};
        u32 length = r32(&r), start = r.pos;
        int depth = 0;
        while (r.pos - start < length) {
            u32 item = r.pos;
            const u8 *cmd = rd(&r, 2);
            u32 size = cmd[0] >> 5, has_attrs = cmd[0] >> 4 & 1, scope = cmd[0] >> 2 & 3, raw = cmd[1] | (cmd[0] & 3) << 8;
            if (raw == 1023 || scope == 3) bail("heap tag %u, scope %u", raw, scope);
            if (scope == 2) {
                if (!depth) bail("heap closes twice");
                Open *o = &stack[--depth];
                if (o->is_const) put(&out, (const char *)&o->c, sizeof o->c);
            }
            const ClassInfo *owner = depth ? stack[depth - 1].owner : &CLASSES[DEFAULT_CLASS];
            const TagInfo *tag = &TAGS[TAG_INDEX[owner->tags][raw]];
            const ClassInfo *cls = 0;
            s32 uid = -1;
            if (has_attrs) {
                u32 count = r8(&r);
                if (count >= 254) bail("heap node with many attributes");
                for (; count; count--) {
                    s32 aid = (int8_t)r8(&r), v = (int16_t)r16(&r);
                    if (v == -0x8000) v = (s32)r32(&r);
                    if (aid == ATTR_class) {
                        if (tag->flags & F_LISTBOX_STRINGS && !v) cls = &MULTI_DIM_CLASS;
                        else if (v >= 0 && v < CLASS_COUNT) cls = &CLASSES[v];
                        else bail("heap class %d", v);
                    } else if (aid == ATTR_uid) uid = v;
                }
            }
            u32 head = r.pos, n = size;
            if (size == 5) bail("heap node with content None");
            if (size == 0 || size == 7) n = 0;
            else if (size == 6) {
                n = r8(&r);
                if (n == 255) n = r16(&r); else if (n == 254) n = r32(&r);
                if (!n) bail("heap node with content None");
            }
            rd(&r, n);
            if (scope == 2) continue;
            Open *up = depth ? &stack[depth - 1] : 0;
            if (up && up->is_const && tag->name) {
                if (!strcmp(tag->name, "ddo")) {
                    if (up->c.ddo_uid != -1) up->c.twice = 1;
                    up->c.ddo_uid = uid;
                } else if (!strcmp(tag->name, "ConstValue")) {
                    if (up->c.item != 0xFFFFFFFF) up->c.twice = 1;
                    up->c.item = item, up->c.head = head, up->c.end = r.pos;
                }
            }
            if (scope == 0) {
                if (depth == MAX_DEPTH) bail("heap too deep");
                Open *o = &stack[depth++];
                o->owner = cls ? cls : owner;
                o->is_const = cls == const_class;
                o->c = (Const){uid, -1, 0xFFFFFFFF, 0, 0, 0};
            }
        }
        if (depth || r.pos != r.len || r.pos - start != length) bail("heap without an end");
        *size = out.len;
        got = out.p ? out.p : calloc(1, 1);
    } else free(out.p);
    return got;
}
