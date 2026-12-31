/* The blocks of LVblock.py that go into the main XML, and the link objects of LVlinkinfo.py. Part of viread.c. */

/* ---- paths, names and link objects ---- */

static void strings(Node *n, Rd *r) {
    for (u32 count = rcount(r); count; count--) textnode(n, "String", rpstr(r, 1));
}
static void path(Node *n, Rd *r) {
    Str ident = strn(rd(r, 4), 4);
    if (memcmp(ident.p, "PTH0", 4)) bail("path %02X%02X%02X%02X", (u8)ident.p[0], (u8)ident.p[1], (u8)ident.p[2], (u8)ident.p[3]);
    u32 total = r32(r), tp = r16(r), count = r16(r), from = r->pos;
    attr(n, "Ident", ident);
    attri(n, "TpVal", tp);
    if (!total) attr(n, "ZeroFill", str("True"));
    for (u32 i = 0; i < count; i++) textnode(n, "String", rpstr(r, 1));
    if (total ? total != 4 + r->pos - from : tp || count) bail("path size");
}
static void offsets(Node *parent, const char *tag, Rd *r) {
    Node *n = node(parent, tag);
    for (u32 count = rcount(r); count; count--) textnode(n, "Offset", strf("0x%04X", r32(r)));
}

static void link_basic(Node *n, Rd *r) {
    align(r, 4);
    attr(n, "LinkSaveFlag", (Str){0}); /* its place in the list */
    strings(node(n, "LinkSaveQualName"), r);
    align(r, 2);
    path(node(n, "LinkSavePathRef"), r);
    attri(n, "LinkSaveFlag", r32(r));
}
static void link_typed(Node *n, Rd *r) {
    link_basic(n, r);
    u32 type = ru2p2(r), b = r8(r), field4 = b >> 6;
    u64 ver = b >> 1 & 31;
    s32 d = 0;
    const u8 *fb = 0, *fc = 0;
    if (b == 255) field4 = r32(r), ver = r64(r), fb = rd(r, 4), fc = rd(r, 4), d = (s32)r32(r);
    attrf(n, "VILinkLibVersion", "%llu", (unsigned long long)ver);
    attri(n, "VILinkFieldA", b == 255 ? 0 : b & 1);
    attri(n, "VILinkField4", field4);
    attr(n, "VILinkFieldB", hexs(fb, fb ? 4 : 0, 0));
    attr(n, "VILinkFieldC", hexs(fc, fc ? 4 : 0, 0));
    attri(n, "VILinkFieldD", d);
    attri(node(n, "TypeDesc"), "TypeID", type);
    attri(n, "TypedLinkFlags", r32(r));
}
static void link_offset(Node *n, Rd *r) {
    link_typed(n, r);
    offsets(n, "LinkOffsetList", r);
}
static Node *api_entry(Node *parent, const char *tag, Rd *r) {
    Node *n = node(parent, tag);
    strings(node(n, "QualifiedName"), r);
    path(node(n, "PathRef"), r);
    return n;
}
static void link_api(Node *n, Rd *r) {
    link_basic(n, r);
    align(r, 4);
    attrf(n, "APILinkLibVersion", "%llu", (unsigned long long)r64(r));
    attri(n, "APILinkIsInternal", r8(r));
    attri(n, "APILinkBool2", r8(r));
    attri(n, "APILinkCallParentNodes", r8(r));
    Str content = rlstr(r);
    u32 count = rcount(r);
    if (count) {
        Node *e = node(n, "APILinkAncestors");
        for (; count; count--) {
            Node *a = api_entry(e, "Ancestor", r);
            attri(a, "Flag", r8(r));
        }
    }
    attri(n, "APILinkTailByte", r8(r));
    if (r32(r)) bail("class hierarchy in a link");
    textnode(n, "APILinkContent", content);
}
static void link_gi(Node *n, Rd *r) {
    attri(n, "GILinkProp1", r16(r));
    attri(n, "GILinkProp2", r16(r));
    attri(n, "GILinkProp3", r16(r));
    attri(n, "GILinkProp4", r16(r));
    attri(n, "GILinkProp5", r32(r));
}
static void link_symbol(Node *n, Rd *r) {
    Str symbol = rlstr(r);
    textnode(n, "String", rlstr(r));
    attri(n, "CCSymbolLinkBool", r8(r));
    textnode(n, "CCSymbolStr", symbol);
}

static void link_file(Node *n, Rd *r, Str fbase) {
    link_basic(n, r);
    textnode(n, "FileSaveStr", rlstr(r));
    align(r, 4);
    attri(n, "FileSaveProp3", r32(r));
    offsets(n, "LinkOffsetList", r);
    u32 count = r32(r);
    for (u32 i = 0; i < count; i++) {
        Node *list = node(n, "FileLinkTDList");
        Str tbase = count > 1 ? fnamef(fbase, "_%04u", i) : fbase;
        u32 many = rcount(r);
        Td *t = zalloc((many + 1) * sizeof(Td));
        for (u32 k = 0; k < many; k++) td_read(&t[k], r);
        u32 has = ru2p2(r);
        if (has > 1) bail("top type");
        if (has) attri(list, "TopTypeID", ru2p2(r));
        for (u32 k = 0; k < many; k++) {
            Node *e = node(list, "TypeDesc");
            td_type(e, &t[k]);
            td_export(&t[k], e, fnamef(tbase, "_%04u", k), -1, 0);
        }
        attri(list, "FileLinkProp2", r32(r));
    }
}

static void link_object(Node *list, Rd *r, const char *list_ident, Str fbase) {
    const u8 *ident = rd(r, 4);
    u32 i = 0, count = sizeof LINKS / sizeof *LINKS;
    while (i < count && (memcmp(LINKS[i].ident, ident, 4) || memcmp(LINKS[i].list, list_ident, 4))) i++;
    if (i == count) longjmp(raw_jmp, 1); /* pylabview does not know it either */
    if (*LINKS[i].doc) comment(list, strf(" %s ", LINKS[i].doc));
    Node *n = node(list, pretty_ident(ident).p);
    switch (LINKS[i].handler) {
    case L_AX:
        link_offset(n, r);
        textnode(n, "AXLinkStr", strn(rd(r, 40), 40));
        break;
    case L_BSVR:
        link_typed(n, r);
        attri(n, "VILinkProp2", r32(r));
        break;
    case L_HEAPAPI:
        link_api(n, r);
        align(r, 4);
        offsets(n, "APILinkCacheList", r);
        break;
    case L_DNHEAP: case L_DNVI:
        if (LINKS[i].handler == L_DNHEAP) link_offset(n, r); else link_basic(n, r);
        align(r, 2);
        path(node(n, "VILSPathRef"), r);
        break;
    case L_H2CC: link_offset(n, r); link_symbol(n, r); break;
    case L_V2CC: link_basic(n, r); link_symbol(n, r); break;
    case L_OFFGI: link_offset(n, r); link_gi(n, r); break;
    case L_GI: link_basic(n, r); link_gi(n, r); break;
    case L_HEAPVI: case L_IUVI:
        link_offset(n, r);
        path(node(n, "VILSPathRef"), r);
        if (LINKS[i].handler == L_IUVI) textnode(n, "IUseStr", rpstr(r, 2));
        break;
    case L_NEXF:
        link_basic(n, r);
        offsets(n, "LinkOffsetList", r);
        textnode(n, "ExtFuncLinkStr", rpstr(r, 2));
        attri(n, "ExtFuncProp3", r8(r));
        attri(n, "ExtFuncProp4", r8(r));
        attri(n, "ExtFuncProp6", r8(r));
        break;
    case L_NSCR:
        link_basic(n, r);
        textnode(n, "NSCRWords", hexs(rd(r, 7), 7, 0));
        offsets(n, "LinkOffsetList", r);
        break;
    case L_TYPED: link_typed(n, r); break;
    case L_BASIC: link_basic(n, r); break;
    case L_VIAPI: link_api(n, r); break;
    case L_VIVI:
        link_typed(n, r);
        if (r8(r)) textnode(n, "StdViGUID", hexs(rd(r, 36), 36, 0));
        break;
    case L_RAISES: longjmp(raw_jmp, 1); /* pylabview does not read it */
    case L_RCFL: link_file(n, r, fbase); break;
    case L_DSDS: link_offset(n, r); offsets(n, "DSOffsetList", r); break;
    case L_OFFSET: link_offset(n, r); break;
    default: bail("link object %s", n->tag);
    }
}
static void links(Node *sec, Rd *r, Str fbase) {
    if (r16(r) != 1) bail("link list start");
    const u8 *raw = rd(r, 4);
    u32 known = 0;
    while (known < sizeof LINKS / sizeof *LINKS && memcmp(LINKS[known].list, raw, 4)) known++;
    if (known == sizeof LINKS / sizeof *LINKS) bail("unknown link list");
    Str ident = str(LINKS[known].list);
    Node *list = node(sec, ident.p);
    u32 count = r32(r), n = 0, next;
    while ((next = r16(r)) == 2) link_object(list, r, ident.p, fnamef(fbase, "_li%04u", n)), n++;
    if (next != 3 || n != count) bail("link list end");
}

/* ---- strings ---- */

static int is_text(u8 c) { return c == '\t' || (c >= 32 && c < 255); }

static void one_string(Node *sec, Str s) {
    Node *n = node(sec, "String");
    const u8 *p = (const u8 *)s.p;
    u32 binary = 0, crlf = 0, lfcr = 0, cr = 0, lf = 0;
    for (u32 i = 0; i < s.len; i++) binary += !is_text(p[i]) && p[i] != '\r' && p[i] != '\n';
    if (s.len > 4 ? binary * 10 > s.len : binary > 0) bail("binary string");
    /* str.count and str.split do not overlap */
    for (u32 i = 0; i < s.len; i++) cr += p[i] == '\r', lf += p[i] == '\n';
    for (u32 i = 0; i + 1 < s.len; i++) if (p[i] == '\r' && p[i + 1] == '\n') crlf++, i++;
    for (u32 i = 0; i + 1 < s.len; i++) if (p[i] == '\n' && p[i + 1] == '\r') lfcr++, i++;
    if (lfcr > crlf || (lfcr && lfcr == crlf)) bail("string with LFCR");
    const char *end = crlf ? "\r\n" : lf > cr ? "\n" : cr ? "\r" : "\r\n";
    u32 size = (u32)strlen(end), from = 0, many = 0;
    for (u32 i = 0; i + size <= s.len && !many; i++) many = !memcmp(p + i, end, size);
    if (many) attr(n, "EOLN", str(size == 2 ? "CRLF" : *end == '\r' ? "CR" : "LF"));
    for (u32 i = 0; i + size <= s.len;)
        if (memcmp(p + i, end, size)) i++;
        else textnode(n, "Chunk", strn(p + from, i - from)), i += size, from = i;
    if (many) textnode(n, "Chunk", strn(p + from, s.len - from));
    else n->text = s;
}

/* ---- LVSR and BDPW ---- */

static void save_record(Node *sec, Rd *r, Str fbase) {
    if (r->len < 144) bail("LVSR of %u bytes", r->len);
    const u8 *p = rd(r, 144);
    u32 exec = be32(p + 4);
    version_attrs(node(sec, "Version"), be32(p));
    Node *n = node(sec, "Library");
    attri(n, "Protected", (exec & LIB_PROTECTED) != 0);
    attr(n, "PasswordHash", hexs(p + 96, 16, 0));
    attr(n, "HashType", str("MD5"));
    n = node(sec, "Execution");
    attri(n, "State", be32(p + 28));
    attri(n, "Priority", be16(p + 32));
    attri(n, "PrefExecSyst", (s32)be32(p + 36));
    bits(n, VI_EXEC_FLAGS, exec, LIB_PROTECTED);
    bits(node(sec, "Execution2"), VI_FLAGS2, be32(p + 8), 0);
    bits(node(sec, "ButtonsHidden"), VI_BTN_HIDE_FLAGS, be16(p + 20), 0);
    n = node(sec, "Instrument");
    attr(n, "Type", name_or_int(VI_TYPES, 64, be16(p + 34)));
    attr(n, "Signature", hexs(p + 52, 16, 0));
    bits(n, VI_IN_ST_FLAGS, be32(p + 24), 0);
    n = node(sec, "FrontPanel");
    attri(n, "CtrlIndStyle", be16(p + 78));
    bits(n, VI_FP_FLAGS, be16(p + 22), 0);
    bits(node(sec, "Flags0C"), VI_FLAGS0C, be32(p + 12), 0);
    bits(node(sec, "Flags12"), VI_FLAGS12, be16(p + 18), 0);
    n = node(sec, "Unknown");
    attri(n, "Flags10", be16(p + 16));
    attri(n, "Field28", be32(p + 40));
    attri(n, "Field2C", be32(p + 44));
    attri(n, "Field30", be32(p + 48));
    attri(n, "AlignGridFP", be32(p + 68));
    attri(n, "AlignGridBD", be32(p + 72));
    attri(n, "Field4C", be16(p + 76));
    attr(n, "Field50Hash", hexs(p + 80, 16, 0));
    attri(n, "Field70", be32(p + 112));
    attri(n, "Field74", (s32)be32(p + 116));
    attr(n, "Field78Hash", hexs(p + 120, 16, 0));
    attri(n, "InlineStg", p[136]);
    attri(n, "Field8C", be32(p + 140));
    u32 rest = r->len - r->pos;
    if (rest) sidecar(node(sec, "Field90"), fname(fbase, "_Field90.bin"), 0, "bin", rd(r, rest), rest);
}

typedef struct { u32 s[4]; u64 len; u8 buf[64]; } Md5;

static void md5_block(Md5 *m, const u8 *p) {
    static const u8 shift[16] = {7, 12, 17, 22, 5, 9, 14, 20, 4, 11, 16, 23, 6, 10, 15, 21};
    static const u32 k[64] = {
        0xd76aa478, 0xe8c7b756, 0x242070db, 0xc1bdceee, 0xf57c0faf, 0x4787c62a, 0xa8304613, 0xfd469501,
        0x698098d8, 0x8b44f7af, 0xffff5bb1, 0x895cd7be, 0x6b901122, 0xfd987193, 0xa679438e, 0x49b40821,
        0xf61e2562, 0xc040b340, 0x265e5a51, 0xe9b6c7aa, 0xd62f105d, 0x02441453, 0xd8a1e681, 0xe7d3fbc8,
        0x21e1cde6, 0xc33707d6, 0xf4d50d87, 0x455a14ed, 0xa9e3e905, 0xfcefa3f8, 0x676f02d9, 0x8d2a4c8a,
        0xfffa3942, 0x8771f681, 0x6d9d6122, 0xfde5380c, 0xa4beea44, 0x4bdecfa9, 0xf6bb4b60, 0xbebfbc70,
        0x289b7ec6, 0xeaa127fa, 0xd4ef3085, 0x04881d05, 0xd9d4d039, 0xe6db99e5, 0x1fa27cf8, 0xc4ac5665,
        0xf4292244, 0x432aff97, 0xab9423a7, 0xfc93a039, 0x655b59c3, 0x8f0ccc92, 0xffeff47d, 0x85845dd1,
        0x6fa87e4f, 0xfe2ce6e0, 0xa3014314, 0x4e0811a1, 0xf7537e82, 0xbd3af235, 0x2ad7d2bb, 0xeb86d391};
    u32 a = m->s[0], b = m->s[1], c = m->s[2], d = m->s[3], w[16];
    memcpy(w, p, 64);
    for (int i = 0; i < 64; i++) {
        u32 f = i < 16 ? (b & c) | (~b & d) : i < 32 ? (d & b) | (~d & c) : i < 48 ? b ^ c ^ d : c ^ (b | ~d);
        u32 x = a + f + k[i] + w[(i < 16 ? i : i < 32 ? 5 * i + 1 : i < 48 ? 3 * i + 5 : 7 * i) & 15];
        int by = shift[(i >> 4) * 4 + (i & 3)];
        a = d, d = c, c = b;
        b += x << by | x >> (32 - by);
    }
    m->s[0] += a, m->s[1] += b, m->s[2] += c, m->s[3] += d;
}
static void md5_add(Md5 *m, const void *data, size_t n) {
    for (const u8 *p = data; n; n--) {
        m->buf[m->len++ & 63] = *p++;
        if (!(m->len & 63)) md5_block(m, m->buf);
    }
}
/* `m` stays as it is, so that one prefix serves every salt. */
static int md5_is(Md5 m, const void *data, size_t n, const u8 *want) {
    md5_add(&m, data, n);
    u64 len = m.len * 8;
    md5_add(&m, "\x80", 1);
    while ((m.len & 63) != 56) md5_add(&m, "", 1);
    md5_add(&m, &len, 8);
    return !memcmp(m.s, want, 16);
}
static const Md5 MD5 = {{0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476}, 0, {0}};

static int salt_is(const Td *t, const Md5 *m, const u8 *want) {
    Terminals c = {0, 0, 0, 1 << 20};
    count_terminals(t, &c, 0);
    u32 salt[3] = {c.number, c.string, c.path};
    return md5_is(*m, salt, 12, want);
}
/* The terminals of the connector pane salt the hash of the password. pylabview looks further when they do not fit. */
static void password(Node *sec, Rd *r) {
    static const char *const words[] = {"", "qwerty", "password", "111111", "12345678", "abc123", "1234567", "password1", "12345", "123"};
    const u8 *p = rd(r, 48);
    Node *n = node(sec, "Password");
    u32 i = 0, count = sizeof words / sizeof *words;
    while (i < count && !md5_is(MD5, words[i], strlen(words[i]), p)) i++;
    if (i == count) bail("password");
    attr(n, "Text", str(words[i]));
    Md5 m = MD5;
    md5_add(&m, p, 16);
    Block *b = find_block("LIBN");
    if (b) {
        if (b->count != 1) bail("%u LIBN sections", b->count);
        Rd q = {b->sect[0].data, b->sect[0].size, 0};
        u32 names = r32(&q);
        for (u32 j = 0; j < names; j++) {
            Str s = rpstr(&q, 1);
            if (j) md5_add(&m, ":", 1);
            md5_add(&m, s.p, s.len);
        }
        if (q.pos != q.len) bail("bytes after LIBN");
    }
    b = find_block("LVSR");
    md5_add(&m, b->sect[0].data, b->sect[0].size);
    if (!have_types) bail("password without VCTP");
    b = find_block("CPC2");
    if (!b || b->count != 1 || b->sect[0].size != 2) bail("CPC2");
    const Td *t = top_type(be16(b->sect[0].data));
    if (!t || !salt_is(t, &m, p + 16)) bail("salt of the password");
    attr(n, "SaltSource", str("CPC2"));
    attri(n, "SaltFlatTypeID", t - types);
}

/* ---- the other blocks ---- */

static void font_table(Node *sec, Rd *r) {
    u32 prop1 = r32(r), prop3 = r16(r), count = r16(r);
    if (count > 127) bail("font table");
    attrf(sec, "Prop1", "0x%04x", prop1);
    attri(sec, "Prop3", prop3);
    u32 size = prop1 & 0x10000 ? 16 : 12;
    const u8 *p = rd(r, count * size);
    for (u32 i = 0; i < count; i++, p += size) {
        static const char *const props[] = {"Prop2", "Prop3", "Prop4", "Prop5", "Prop6", "Prop7", "Prop8"};
        Node *n = node(sec, "Font");
        for (int k = 0; k < 3; k++) attri(n, props[k], be16(p + 4 + 2 * k));
        if (size == 12) attri(n, props[3], be16(p + 10));
        else for (int k = 4; k < 7; k++) attri(n, props[k], be16(p + 2 + 2 * k));
        u32 at = be32(p);
        if (!at || at > r->len) bail("font name");
        r->pos = at;
        textnode(n, "Name", rpstr(r, 1));
    }
}
static void heap_types(Node *sec, Rd *r) {
    u32 count = ru2p2(r), shift = count ? ru2p2(r) : 0;
    if (count > 1 << 20) bail("%u heap types", count);
    for (u32 i = 0; i < count; i++) {
        const Td *t = have_types ? top_type(shift + i) : 0;
        if (!t) bail("heap type without a type");
        Str name = name_or_int(TD_TYPES, 256, t->type);
        comment(sec, strf(" Heap TypeID %2u = Consolidated TypeID %2u: %.*s ", i + 1, shift + i, (int)name.len, name.p));
    }
    Node *n = node(sec, "TypeDescSlice");
    attri(n, "IndexShift", shift);
    attri(n, "Count", count);
}
static void print_settings(Node *sec, Rd *r) {
    static const char *const first[] = {"Field00", "Field04", "Field08", "Field0C", "Field10", "Field14", "Field18", "Field1C",
        "Field20", "Flags", "Field28", "Orientation", "MarginUnit", "Field44", "Field48"};
    static const char *const margins[] = {"Top", "Left", "Bottom", "Right"};
    static const char *const second[] = {"Field5C", "Field60", "Field64", "Field68", "Field6C", "Field70", "HeaderContents",
        "Field78", "Field7C", "DriverPaperSize", "Field84", "Field88", "Field8C"};
    Node *n = node(sec, "Options1");
    for (int i = 0; i < 15; i++) attri(n, first[i], r32(r));
    n = node(sec, "Margins");
    for (int i = 0; i < 4; i++) {
        u32 v = r32(r);
        float f;
        memcpy(&f, &v, 4);
        if (f != f || f - f != 0) bail("margin");
        attrf(n, margins[i], "%g", (double)f);
    }
    n = node(sec, "Options2");
    for (int i = 0; i < 13; i++) attri(n, second[i], r32(r));
    if (r->pos == r->len) return;
    if (r->len - r->pos > 24) longjmp(raw_jmp, 1); /* LabVIEW on Linux writes 32 more, which pylabview does not read */
    if (r->len - r->pos != 24) bail("bytes after the print settings");
    textnode(sec, "Field90", hexs(rd(r, 24), 24, 0));
}
/* A PNG or MNG: the file up to its IEND, checksum included, and the bytes after it. */
static void picture(Node *sec, Rd *r, Str name) {
    if (memcmp(rd(r, 8), "\x89PNG\r\n\x1a\n", 8)) bail("picture that is not a PNG");
    for (;;) {
        u32 len = r32(r);
        if (len > r->len) bail("picture");
        const u8 *p = rd(r, 4 + len);
        if (r32(r) != crc32(0, p, 4 + len)) bail("picture with a bad checksum");
        if (!memcmp(p, "IEND", 4)) break;
    }
    u32 size = r->pos, rest = r->len - r->pos;
    if (rest > 12) bail("bytes after the picture");
    rd(r, rest);
    attri(sec, "PaddingLength", rest);
    sidecar(sec, name, 0, "png", r->p, size);
}

static void raw(Node *sec, Str fbase, const Section *s) {
    sidecar(sec, fname(fbase, ".bin"), 0, "bin", s->data, s->size);
}

/* B_ZBIN: a zlib coded block written raw, inflated, as pylabview writes a block it fails to parse. The compiled code
   that a VI keeps (TM80, DFDS, VICD, GCDI, and the plain coded blocks beside them) is only carried along, never read. */
enum { B_RAW, B_HEAP, B_TYPES, B_INT, B_TYPE, B_TITLE, B_TEXT, B_LIBN, B_RTSG, B_LINKS, B_FTAB, B_DTHP, B_LVSR, B_VERS,
       B_BDPW, B_PRT, B_ICON, B_ICL4, B_ICL8, B_PICTURE, B_VITS, B_STR, B_ZBIN };
static const struct { char ident[5]; u8 how; } HOW[] = {
    {"FPHb", B_HEAP}, {"BDHb", B_HEAP}, {"VCTP", B_TYPES}, {"MUID", B_INT}, {"FPSE", B_INT}, {"BDSE", B_INT}, {"CCST", B_INT},
    {"CONP", B_TYPE}, {"CPC2", B_TYPE}, {"CPD2", B_TYPE}, {"TITL", B_TITLE}, {"HLPT", B_TEXT}, {"STRG", B_TEXT},
    {"LIBN", B_LIBN}, {"RTSG", B_RTSG}, {"LIvi", B_LINKS}, {"LIfp", B_LINKS}, {"LIbd", B_LINKS}, {"LIds", B_LINKS},
    {"FTAB", B_FTAB}, {"DTHP", B_DTHP}, {"LVSR", B_LVSR}, {"vers", B_VERS}, {"BDPW", B_BDPW}, {"PRT", B_PRT},
    {"ICON", B_ICON}, {"icl4", B_ICL4}, {"icl8", B_ICL8}, {"PNGI", B_PICTURE}, {"MNGI", B_PICTURE}, {"VITS", B_VITS}, {"STR", B_STR},
    {"HIST", B_RAW}, {"CNST", B_RAW}, {"DSIM", B_RAW}, {"HLPW", B_RAW}, {"LPIN", B_RAW}, {"VINS", B_RAW}, {"VPDP", B_RAW},
    {"TM80", B_ZBIN}, {"DFDS", B_ZBIN}, {"VICD", B_ZBIN}, {"GCDI", B_ZBIN}, {"GCPR", B_RAW}, {"CPMp", B_RAW},
    {"BFAL", B_RAW}, {"SCSR", B_RAW}, {"DLDR", B_RAW}, {"FPTD", B_RAW}, {"NUID", B_RAW}, {"SUID", B_RAW}, {"BNID", B_RAW}};

/* What parseRSRCSectionData and exportXMLSectionData do; a jump to raw_jmp makes the section raw. */
static void parsed(int how, Node *sec, const Section *s, Str fbase) {
    Rd rest = {s->data, s->size, 0}, *r = &rest;
    Node *n;
    int format = 1;
    switch (how) {
    case B_INT: attri(sec, "Value", r32(r)); break;
    case B_TYPE: attri(node(sec, "TypeDesc"), "TypeID", r16(r)); break;
    case B_TITLE: one_string(sec, rpstr(r, 1)); break;
    case B_TEXT: one_string(sec, rlstr(r)); break;
    case B_LIBN: for (u32 count = rcount(r); count; count--) textnode(sec, "Library", rpstr(r, 1)); break;
    case B_RTSG: textnode(sec, "Guid", hexs(rd(r, 16), 16, 0)); break;
    case B_LINKS: links(sec, r, fbase); break;
    case B_FTAB: font_table(sec, r); break;
    case B_DTHP: heap_types(sec, r); break;
    case B_LVSR: save_record(sec, r, fbase); break;
    case B_STR: variant_export(node(sec, "LVVariant"), r, fbase, 1, 0); break;
    case B_PRT: print_settings(sec, r); break;
    case B_VERS:
        n = node(sec, "Version");
        version_attrs(n, r32(r));
        attri(n, "Language", r16(r));
        attr(n, "Info", rpstr(r, 1));
        attr(n, "Comment", rpstr(r, 1));
        break;
    case B_BDPW: password(sec, r); break;
    case B_ICON: case B_ICL4: case B_ICL8: {
        u32 bpp = how == B_ICON ? 1 : how == B_ICL4 ? 4 : 8;
        const u8 *from = rd(r, 128 * bpp);
        u8 icon[768 + 1024];
        memcpy(icon, how == B_ICON ? PALETTE_2 : how == B_ICL4 ? PALETTE_16 : PALETTE_256, 768);
        for (int i = 0, bit = 0; i < 1024; i++, bit += bpp)
            icon[768 + i] = from[bit / 8] >> (8 - bpp - bit % 8) & ((1 << bpp) - 1);
        sidecar(sec, fname(fbase, ".png"), 1, "png", icon, sizeof icon);
        format = 0;
        break;
    }
    case B_PICTURE: picture(sec, r, fname(fbase, ".png")); format = 0; break;
    }
    if (r->pos != r->len) bail("bytes after the section");
    if (format) inline_(sec);
}

static void block(Node *elem, Block *b) {
    const char *doc = GENERIC_DOC;
    int how = -1;
    for (u32 i = 0; i < sizeof BLOCKS / sizeof *BLOCKS; i++)
        if (!strcmp(BLOCKS[i].pretty, b->ident.p)) { doc = BLOCKS[i].doc; how = -2; }
    for (u32 i = 0; i < sizeof HOW / sizeof *HOW; i++)
        if (!strcmp(HOW[i].ident, b->ident.p)) how = HOW[i].how;
    if (how == -2) bail("%s block", b->ident.p);
    if (how == -1) how = B_RAW;
    if (*doc) comment(elem, strf(" %s ", doc));
    for (u32 i = 0; i < b->count; i++) {
        Section *s = &b->sect[i];
        Node *sec = node(elem, "Section");
        attri(sec, "Index", s->idx);
        if (s->name.p) attr(sec, "Name", s->name);
        Str fbase = fnamef(base, b->count == 1 ? "_%s" : s->idx < 0 ? "_%sm%lld" : "_%s%lld", b->ident.p,
                           s->idx < 0 ? -(long long)s->idx : (long long)s->idx);
        if (how == B_HEAP) { heap(b, s, sec, fbase); continue; }
        if (how == B_TYPES) {
            adopt(sec, types_node);
            inline_(sec);
            continue;
        }
        if (how == B_VITS) { /* pylabview cannot read the first variant when its version is below 1.0.0.1 */
            Rd r = {s->data, s->size, 0};
            if (!r32(&r)) bail("no tags");
            rlstr(&r);
            if (r32(&r) >= 0x01000000) bail("variant in VITS");
        }
        if (how == B_RAW || how == B_VITS) { raw(sec, fbase, s); continue; }
        if (how == B_ZBIN) {
            Rd z = inflate_section(s);
            sidecar(sec, fname(fbase, ".bin"), 0, "bin", z.p, z.len);
            continue;
        }
        size_t at = out.len;
        Node was = *sec;
        Attr last = *sec->last_attr;
        if (!setjmp(raw_jmp)) {
            parsed(how, sec, s, fbase);
        } else {
            out.len = at;
            *sec = was;
            *sec->last_attr = last;
            raw(sec, fbase, s);
        }
    }
}
