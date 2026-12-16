/* Object heaps FPHb and BDHb: LVheap.py and HeapVerb.exportXMLSection. Part of viread.c. */

typedef struct Heap Heap;
struct Heap {
    Heap *parent, *first, *last, *next; /* children as the file lists them, closing tags among them */
    const TagInfo *tag;
    const ClassInfo *cls;               /* of the `class` attribute, 0 without one */
    const Td *td;                       /* of a data fill */
    s64 value;                          /* of a whole number */
};

static u32 heap_shift, heap_count; /* DTHP: heap type i is top type heap_shift + i - 1 */
static int have_heap_types;

static void read_heap_types(void) {
    const Block *b = find_block("DTHP");
    have_heap_types = b != 0;
    if (!b) return;
    if (b->count != 1) bail("%u DTHP sections", b->count);
    Rd r = {b->sect[0].data, b->sect[0].size, 0};
    heap_count = ru2p2(&r);
    heap_shift = heap_count ? ru2p2(&r) : 0;
}
static const Td *heap_type(s64 id) {
    if (!have_heap_types || !have_types || id < 1 || id > heap_count) return 0;
    return top_type(heap_shift + (u32)id - 1);
}
static const ClassInfo *top_class(const Heap *h) {
    for (int i = 0; h; h = h->parent, i++) {
        if (i >= 128) bail("heap too deep");
        if (h->cls) return h->cls;
    }
    return &CLASSES[DEFAULT_CLASS];
}

static const char *hex4(const char *prefix, u32 v) { return strf("%s%04X", prefix, v).p; }

static Str quoted(const u8 *p, u32 n) {
    char *t = alloc(n + 2);
    t[0] = '"';
    memcpy(t + 1, p, n);
    t[n + 1] = '"';
    return strn(t, n + 2);
}
/* `(count)"a""b"`, a quote inside a string written as a reference */
static Str string_list(const u8 *p, u32 n) {
    Rd r = {p, n, 0};
    char *t = alloc(6 * (size_t)n + 16), *q = t;
    u32 count = 0;
    while (r.pos < n) rpstr(&r, 1), count++;
    q += __mingw_sprintf(q, "(%u)", count);
    for (r.pos = 0; r.pos < n;) {
        Str s = rpstr(&r, 1);
        *q++ = '"';
        for (u32 i = 0; i < s.len; i++)
            if (s.p[i] == '"') memcpy(q, "&#x22;", 6), q += 6; else *q++ = s.p[i];
        *q++ = '"';
    }
    return strn(t, q - t);
}

static s64 whole(const u8 *p, u32 n, int is_signed) {
    if (n > 8) bail("number of %u bytes", n);
    u64 v = is_signed && n && p[0] & 0x80 ? ~0ull : 0;
    for (u32 i = 0; i < n; i++) v = v << 8 | p[i];
    return (s64)v;
}
/* The value of a data fill as its type has it, p = 0 when pylabview keeps the bytes. A whole number can be stored in
 * fewer bytes than its type has. */
static Str fill_text(u8 type, const u8 *p, u32 n) {
    u32 size;
    switch (type) {
    case T_NumInt8: case T_NumUInt8: case T_UnitUInt8: size = 1; break;
    case T_NumInt16: case T_NumUInt16: case T_UnitUInt16: size = 2; break;
    case T_NumInt32: case T_NumUInt32: case T_UnitUInt32: case T_NumFloat32: case T_UnitFloat32: size = 4; break;
    case T_NumInt64: case T_NumUInt64: case T_NumFloat64: case T_UnitFloat64: size = 8; break;
    case T_NumFloatExt: case T_UnitFloatExt: size = 16; break;
    case T_Cluster: return (Str){0};
    default: bail("data fill of type %u", type);
    }
    if (n > size) bail("data fill of %u bytes", n);
    switch (type) {
    case T_NumInt8: case T_NumInt16: case T_NumInt32: case T_NumInt64: return ints(whole(p, n, 1));
    case T_NumUInt8: case T_UnitUInt8: return ints(whole(p, n, 1) & 0xFF);
    case T_NumUInt16: case T_UnitUInt16: return ints(whole(p, n, 1) & 0xFFFF);
    case T_NumUInt32: case T_UnitUInt32: return ints(whole(p, n, 1) & 0xFFFFFFFF);
    case T_NumUInt64: return strf("%llu", (unsigned long long)whole(p, n, 1));
    }
    if (n < size) bail("data fill of %u bytes", n);
    return size == 4 ? float32(p) : size == 8 ? float64(p) : quad(p);
}
static int is_complex(u8 t) {
    return (t >= T_NumComplex64 && t <= T_NumComplexExt) || (t >= T_UnitComplex64 && t <= T_UnitComplexExt);
}

static void heap(Block *b, Section *s, Node *sec, Str fbase) {
    if (!strcmp(b->ident.p, "FPHc") || !strcmp(b->ident.p, "BDHc")) bail("heap version c");
    Rd r = inflate_section(s);
    u32 length = r32(&r), start = r.pos;
    Heap *at = 0;
    Node *root = 0, *stack[MAX_DEPTH];
    int depth = 0, closed = 0;
    while (r.pos - start < length) {
        const u8 *cmd = rd(&r, 2);
        u32 size = cmd[0] >> 5, has_attrs = cmd[0] >> 4 & 1, scope = cmd[0] >> 2 & 3, raw = cmd[1] | (cmd[0] & 3) << 8;
        s32 id = (s32)raw - 31;
        if (raw == 1023 || scope == 3) bail("heap tag %u, scope %u", raw, scope);
        if (scope == 2 && at) at = at->parent;

        const ClassInfo *owner = top_class(at);
        const TagInfo *tag = &TAGS[TAG_INDEX[owner->tags][raw]];
        Heap *h = zalloc(sizeof(Heap));
        h->parent = at;
        h->tag = tag;
        if (at) {
            if (at->last) at->last->next = h; else at->first = h;
            at->last = h;
        }
        if (!tag->name && id < 0) bail("heap tag %d", id);
        const char *name = tag->name ? tag->name : hex4("Tag", id);
        u32 flags = tag->flags, up = at ? at->tag->flags : 0;
        int kind = tag->kind;
        if (flags & F_ARRAY_ELEMENT) {
            u32 upper = at && at->parent ? at->parent->tag->flags : 0;
            if (up & F_STRING_ARRAY) kind = K_STRING;
            else if (up & F_INT_ARRAY) kind = K_STDINT;
            else if (upper & F_LISTBOX_STRINGS) {
                if (up & F_DIM_ELEMS) kind = K_STRING;
                else if (up & F_DIM_SIZES) kind = K_STDINT;
                else bail("listbox strings");
            }
        } else if (flags & F_BUF && owner->multiLabel) kind = K_PSTRLIST;
        else if (flags & F_ACTIVE_PLOT && up & F_DDO) kind = K_STDINT;
        else if (flags & F_FILL_LEAF && up & F_DATAFILL) kind = K_LEAF;
        if (scope == 0) at = h;

        /* the element: a closing tag writes itself over the one that opened */
        Node *n;
        if (!depth) {
            if (root || scope == 2) bail("heap with two roots");
            n = root = node(0, name);
            if (scope == 0) stack[depth++] = n; else closed = 1;
        } else if (scope == 2) n = stack[--depth];
        else {
            n = node(stack[depth - 1], name);
            if (scope == 0) {
                if (depth == MAX_DEPTH) bail("heap too deep");
                stack[depth++] = n;
            }
        }

        Attr *attrs = 0, *last = 0;
        if (has_attrs) {
            u32 count = r8(&r);
            if (count >= 254) bail("heap node with many attributes");
            for (; count; count--) {
                s32 aid = (int8_t)r8(&r), v;
                v = (int16_t)r16(&r);
                if (v == -0x8000) v = (s32)r32(&r);
                const char *an = aid < 0 && aid > -8 ? ATTR_NAMES[-aid] : 0;
                if (!an) bail("heap attribute %d", aid);
                Attr *a = attrs;
                while (a && strcmp(a->name, an)) a = a->next;
                if (!a) {
                    a = alloc(sizeof(Attr));
                    *a = (Attr){0, an, {0}};
                    if (last) last->next = a; else attrs = a;
                    last = a;
                }
                if (aid == ATTR_class) {
                    if (flags & F_LISTBOX_STRINGS && !v) h->cls = &MULTI_DIM_CLASS;
                    else if (v >= 0 && v < CLASS_COUNT) h->cls = &CLASSES[v];
                    else bail("heap class %d", v);
                    a->val = h->cls->name ? str(h->cls->name) : strf("Class%04X", v);
                } else a->val = ints(v);
            }
        }

        enum { NO, YES, BYTES } has = BYTES;
        u32 len = size;
        const u8 *p = 0;
        if (size == 0) has = NO;
        else if (size == 7) has = YES;
        else if (size == 5) bail("heap node with content None");
        else if (size == 6) {
            len = r8(&r);
            if (len == 255) len = r16(&r); else if (len == 254) len = r32(&r);
            if (!len) bail("heap node with content None");
        }
        if (has == BYTES) p = rd(&r, len);

        Str text = {0}, raw_text = has == BYTES ? hexs(p, len, 1) : has == YES ? str("True") : (Str){0};
        int hex = 0;
        switch (kind) {
        case K_GENERIC: text = raw_text; break;
        case K_STDINT:
            if (has != BYTES) bail("number without a value");
            text = ints(h->value = whole(p, len, 1));
            break;
        case K_TYPEID:
            if (has != BYTES) bail("type id without a value");
            text = strf("TypeID(%lld)", (long long)(h->value = whole(p, len, 1)));
            break;
        case K_RECT:
            if (has != BYTES || len != 8) bail("rectangle");
            text = strf("(%d, %d, %d, %d)", (int16_t)be16(p), (int16_t)be16(p + 2), (int16_t)be16(p + 4), (int16_t)be16(p + 6));
            break;
        case K_POINT:
            if (has != BYTES || len != 4) bail("point");
            text = strf("(%d, %d)", (int16_t)be16(p + 2), (int16_t)be16(p));
            break;
        case K_STRING: text = has == BYTES ? quoted(p, len) : str("[NULL]"); break;
        case K_BOOL: text = str(has == YES || has == BYTES ? "True" : "False"); break;
        case K_PSTRLIST:
            if (has != BYTES) bail("string list without a value");
            text = string_list(p, len);
            break;
        case K_DATAFILL:
        case K_LEAF: {
            if (scope == 2) { text = raw_text; break; }
            u8 type = 0;
            if (kind == K_LEAF) {
                h->td = h->parent ? h->parent->td : 0;
                if (h->td) {
                    type = h->td->type;
                    if (!is_complex(type)) bail("part of a number that is not complex");
                    type = type == T_NumComplex64 || type == T_UnitComplex64 ? T_NumFloat32
                         : type == T_NumComplex128 || type == T_UnitComplex128 ? T_NumFloat64 : T_NumFloatExt;
                }
            } else {
                s64 tid = 0;
                for (const Heap *c = h->parent ? h->parent->first : 0; c; c = c->next)
                    if (c->tag->flags & F_TYPEDESC) { tid = c->value; break; }
                h->td = heap_type(tid);
                if (h->td) type = h->td->type;
                if (h->td && is_complex(type)) { text = str(""); break; }
            }
            if (h->td && has != BYTES) bail("data fill without a value");
            if (h->td) text = fill_text(type, p, len);
            if (!text.p) hex = 1, text = raw_text;
            break;
        }
        }
        if (hex) attr(n, "Format", str("hex"));
        for (Attr *a = attrs; a; a = a->next) attr(n, a->name, a->val);
        n->text = text;
        if (scope == 2 && !n->first) {
            const Attr *a = n->attrs;
            while (a && strcmp(a->name, "elements")) a = a->next;
            if (!a) attr(n, "ScopeInfo", str("0"));
        }
        if (scope == 2 && !depth) closed = 1;
    }
    if (r.pos != r.len || r.pos - start != length) bail("bytes after the heap");
    if (!root || !closed) bail("heap without an end");
    Str name = fname(fbase, ".xml");
    size_t f = file_begin(0, name);
    put_document(root);
    file_end(f);
    attr(sec, "Format", str("xml"));
    attr(sec, "File", name);
}
