/* Type descriptors: LVdatatype.py, LVdatatyperef.py, the LVVariant of LVclasses.py and the VCTP block. Part of viread.c. */

typedef struct Td Td;
typedef struct { s32 idx; u32 flags; Td *nested; } Client; /* idx -1: the type is `nested`, else it is types[idx] */
struct Td {
    u8 type, flags;
    const u8 *raw; /* with its header */
    u32 len, head;
    Client *cli;
    u32 ncli, repeats;
    Node *node;
    const char *purpose;
};

static Td *types;
static u32 type_count, *top, top_count;
static int have_types;

static void td_export(Td *t, Node *n, Str fbase, s32 index, int depth);

static Td *client_type(const Client *c) {
    if (c->idx == -1) return c->nested;
    if (c->idx < 0 || (u32)c->idx >= type_count) bail("type %d of %u", c->idx, type_count);
    return &types[c->idx];
}
static Client *add_clients(Td *t, u32 n) {
    t->cli = zalloc((n + 1) * sizeof(Client));
    t->ncli = n;
    return t->cli;
}
static void read_clients(Td *t, Rd *r, u32 n) {
    if (n > r->len) bail("short read");
    add_clients(t, n);
    for (u32 i = 0; i < n; i++) t->cli[i].idx = ru2p2(r);
}
static Node *client_node(Node *n, const Client *c) {
    Node *e = node(n, "TypeDesc");
    attri(e, "TypeID", c->idx);
    return e;
}
static void client_nodes(Node *n, const Td *t) {
    for (u32 i = 0; i < t->ncli; i++) client_node(n, &t->cli[i]);
}

/* The header of a type at the read position, which moves behind the type. */
static Td *td_read(Td *t, Rd *r) {
    u32 at = r->pos;
    t->len = ru2p2(r);
    t->flags = r8(r);
    t->type = r8(r);
    t->head = r->pos - at;
    if (t->len < t->head) bail("type of %u bytes", t->len);
    r->pos = at;
    t->raw = rd(r, t->len);
    return t;
}
static void td_type(Node *n, const Td *t) { attr(n, "Type", name_or_int(TD_TYPES, 256, t->type)); }

/* A variant with its own types. `filled`: the value of one of them follows; without, only the attributes have values. */
static void variant_export(Node *n, Rd *r, Str fbase, int filled, int depth) {
    n->tag = "LVVariant";
    if (depth > MAX_DEPTH) bail("variants too deep");
    u32 ver = r32(r), pick = 0;
    u32 count = r32(r);
    if (count > LIST_LIMIT) bail("variant with %u types", count);
    Td *t = zalloc((count + 1) * sizeof(Td));
    for (u32 i = 0; i < count; i++) td_read(&t[i], r);
    u32 has = ru2p2(r);
    attri(n, "HasVarItem2", has);
    if (has) attri(n, "VarType2", pick = ru2p2(r));
    Node *value = 0;
    if (filled) {
        if (!has || pick >= count) bail("variant without a type");
        value = zalloc(sizeof(Node));
        if (t[pick].type == T_Void) node(value, "Void");
        else if (t[pick].type == T_String) textnode(value, "String", rlstr(r));
        else if (t[pick].type == T_NumUInt32) textnode(value, "U32", ints(r32(r)));
        else bail("variant value of type %u", t[pick].type);
    }
    Node *attrs = zalloc(sizeof(Node));
    for (u32 i = rcount(r); i; i--) {
        Node *e = node(attrs, "LVVariant");
        attr(e, "Name", rlstr(r));
        variant_export(e, r, fbase, 1, depth + 1);
    }
    if (ver != version) bail("variant of version %08X", ver);
    attr(n, "Version", str("auto"));
    for (u32 i = 0; i < count; i++) {
        Node *e = node(n, "DataType");
        attri(e, "Index", i);
        td_type(e, &t[i]);
        td_export(&t[i], e, fnamef(fbase, "_%04d", i), i, depth + 1);
    }
    if (attrs->first) adopt(node(n, "Attributes"), attrs);
    if (value) adopt(node(n, "DataFill"), value);
}

static void ref_export(Td *t, Node *n, Rd *r, Str fbase, s32 index, int depth) {
    u32 ref = r16(r);
    int cls = REF_CLASS[ref];
    attr(n, "RefType", name_or_int(REF_TYPES, 64, ref));
    switch (cls) {
    case REF_DataLog: case REF_NotifierRef: case REF_Queue: case REF_UserEvent: case REF_FIFORef:
        read_clients(t, r, r16(r));
        client_nodes(n, t);
        break;
    case REF_Imaq: case REF_VisaRef: case REF_UsrDefined: case REF_UsrDefndTag: case REF_UsrDefTagFlt:
    case REF_Callback: {
        Str ident = rpstr(r, 2);
        for (u32 i = 0; i < ident.len; i++) if (ident.p[i] & 0x80) bail("refnum identifier");
        attr(n, "Ident", ident);
        u32 first = r16(r);
        add_clients(t, 1)->idx = first ? ru2p2(r) : 0;
        t->ncli = first != 0;
        attri(n, "FirstClient", first);
        if (cls == REF_UsrDefined || cls == REF_UsrDefndTag || cls == REF_UsrDefTagFlt) attr(n, "TypeName", rpstr(r, 2));
        client_nodes(n, t);
        if (cls != REF_Callback) {
            Node *e = node(n, "LVObject");
            attri(e, "Index", 0);
            variant_export(e, r, index < 0 ? fname(fbase, "_lvo00") : fnamef(fbase, "_%04d_lvo00", index), 0, depth);
        }
        break;
    }
    case REF_AutoRef: {
        u32 flags = r8(r), count = r8(r);
        attrf(n, "RefFlags", "0x%02X", flags);
        Node *e = 0, *items = zalloc(sizeof(Node));
        for (u32 i = 0; i < count; i++) {
            e = node(items, "Item");
            attrf(e, "UID", "0x%02X", r32(r));
            u32 a = r32(r), b = r16(r), c = r16(r);
            attrf(e, "ClassID", "%08X-%04X-%04X-%016llX", a, b, c, (unsigned long long)r64(r));
        }
        s32 f20 = 0, f24 = 0;
        if (flags) f20 = (s32)r32(r), f24 = (s32)r32(r);
        attri(n, "Field20", f20);
        attri(n, "Field24", f24);
        adopt(n, items);
        break;
    }
    case REF_LVObjCtl: {
        read_clients(t, r, r16(r));
        attrf(n, "CtlFlags", "0x%04X", r16(r));
        u32 has = r16(r);
        attri(n, "HasItem", has);
        client_nodes(n, t);
        if (has) {
            attr(n, "ItmIdent", pretty_ident(rd(r, 4)));
            for (u32 count = rcount(r); count; count--) attr(node(n, "Item"), "Text", rpstr(r, 1));
        }
        break;
    }
    case REF_EventReg: {
        attrf(n, "Field0", "0x%04X", r16(r));
        u32 count = r16(r);
        add_clients(t, count);
        for (u32 i = 0; i < count; i++) {
            u32 c0 = r16(r), c2 = r16(r), c4 = r16(r);
            t->cli[i].idx = r16(r);
            Node *e = client_node(n, &t->cli[i]);
            attrf(e, "CField0", "0x%04X", c0);
            attrf(e, "CField2", "0x%04X", c2);
            attrf(e, "CField4", "0x%04X", c4);
        }
        break;
    }
    case REF_IVIRef: bail("IVI refnum");
    case REF_DotNet: {
        u32 flags = r32(r);
        attrf(n, "dNetFlags", "0x%02X", flags & ~1u);
        if (flags & 1) {
            u32 len = r32(r);
            attr(n, "dNetTypeName", strn(rd(r, len), len));
        }
        break;
    }
    case REF_UDClassInst: {
        attrf(n, "Field0", "0x%04X", r16(r));
        Str all = rpstr(r, 2);
        int many = all.len && !all.p[all.len - 1];
        attri(n, "MultiItem", many);
        if (!many) attr(node(n, "Item"), "Text", all);
        else {
            Rd q = {(const u8 *)all.p, all.len, 0};
            while (q.pos < q.len && q.p[q.pos]) attr(node(n, "Item"), "Text", rpstr(&q, 1));
        }
        break;
    }
    default: break; /* no data of their own */
    }
}

static void number_export(Td *t, Node *n, Rd *r) {
    Node *e, *values = zalloc(sizeof(Node));
    if (t->type >= T_UnitUInt8 && t->type <= T_UnitUInt32) {
        u32 count = r16(r), from = r->pos;
        for (u32 i = 0; i < count; i++) textnode(values, "EnumLabel", rpstr(r, 1));
        if ((r->pos - from) & 1) rd(r, 1);
    } else if (t->type >= T_UnitFloat32 && t->type <= T_UnitComplexExt) {
        for (u32 count = r16(r); count; count--) {
            e = node(values, "PhysUnit");
            attri(e, "Val1", r16(r));
            attri(e, "Val2", r16(r));
        }
    }
    attri(n, "Prop1", r8(r));
    n->first = values->first;
    n->last = values->last;
}

static void function_export(Td *t, Node *n, Rd *r) {
    u32 count = ru2p2(r);
    if (count > r->len) bail("short read");
    add_clients(t, count + 1);
    t->ncli = count;
    for (u32 i = 0; i < count; i++) t->cli[i].idx = ru2p2(r);
    u32 flags = r16(r), pattern = r16(r);
    for (u32 i = 0; i < count; i++) t->cli[i].flags = r32(r);
    u32 thrall = r16(r);
    Str *sources = zalloc((count + 1) * sizeof(Str));
    if (thrall)
        for (u32 i = 0; i < count; i++) {
            char *p = alloc(4 * 256 + 1);
            u32 k, len = 0;
            for (int j = 0; (k = r8(r)); j++) {
                if (j > 255) bail("thrall sources");
                len += __mingw_sprintf(p + len, " %3d", k - 1);
            }
            sources[i] = strn(p, len);
        }
    if (flags & 0x8800) bail("function type with flags %X", flags);
    attrf(n, "FuncFlags", "0x%X", flags);
    attrf(n, "Pattern", "0x%X", pattern);
    attri(n, "HasThrall", thrall);
    for (u32 i = 0; i < t->ncli; i++) {
        Node *e = client_node(n, &t->cli[i]);
        attrf(e, "Flags", "0x%04X", t->cli[i].flags);
        if (sources[i].len) textnode(e, "ThrallSources", sources[i]);
    }
}

static void fixedpoint_export(Node *n, Rd *r) {
    u32 f = r16(r), field1e = r16(r), field20 = r32(r), data_version = f & 15, format = f >> 4 & 3;
    attri(n, "DataVersion", data_version);
    attri(n, "RangeFormat", format);
    attri(n, "DataEncoding", f >> 6 & 1);
    attri(n, "DataEndianness", f >> 7 & 1);
    attri(n, "DataUnit", f >> 8 & 7);
    attri(n, "AllocOv", f >> 11 & 1);
    attri(n, "LeftovFlags", f >> 8 & 0xF6);
    attri(n, "Field1E", field1e);
    attri(n, "Field20", field20);
    if (format > 1) bail("fixed point range format %u", format);
    for (int i = 0; i < 3; i++) {
        Node *e = node(n, "Range");
        if (format && (field1e > 64 || data_version > 0)) {
            attri(e, "Prop1", r16(r));
            attri(e, "Prop2", r16(r));
            attri(e, "Prop3", (s32)r32(r));
        }
        e->text = float64(rd(r, 8));
    }
}

/* The label is the string that ends the type, up to one zero of padding aside (TDObject.parseRSRCDataFinish). */
static Str td_label(const u8 *p, u32 len) {
    u32 end = len && !p[len - 1] ? len - 1 : len;
    for (u32 i = len > 256 ? len - 256 : 0; i < end; i++) {
        u32 n = p[i], j = i + 1;
        if (!n || end - i != n + 1) continue;
        while (j < end && (p[j] >= 32 || p[j] == '\r' || p[j] == '\n' || p[j] == '\t')) j++;
        if (j == end) return strn(p + i + 1, n);
    }
    return str("");
}

/* One type into its element: what its class writes, then TDObject.exportXMLFinish. `index` is -1 for a nested type. */
static void td_export(Td *t, Node *n, Str fbase, s32 index, int depth) {
    if (depth > MAX_DEPTH) bail("types too deep");
    Rd rest = {t->raw, t->len, t->head}, *r = &rest;
    t->node = n;
    int plain = 1;
    switch (TD_CLASS[t->type].cls) {
    case TD_Void: case TD_Bool: case TD_LVVariant: case TD_CString: case TD_PasString: case TD_NumberPtr: break;
    case TD_Number: number_export(t, n, r); break;
    case TD_String: case TD_Path: case TD_Picture: case TD_SubString: case TD_PolyVI:
        attrf(n, "Prop1", "0x%X", r32(r));
        break;
    case TD_Tag: {
        attrf(n, "Prop1", "0x%X", r32(r));
        u32 tag = r16(r);
        if (tag == 5) bail("user defined tag");
        attr(n, "TagType", name_or_int(TAG_TYPES, 64, tag));
        Node *e = zalloc(sizeof(Node));
        attri(e, "Index", 0);
        variant_export(e, r, index < 0 ? fname(fbase, "_lvo00") : fnamef(fbase, "_%04d_lvo00", index), 0, depth);
        if (n->last) n->last->next = e; else n->first = e;
        n->last = e;
        break;
    }
    case TD_Ref:
        if (t->type != T_Refnum) bail("type %u", t->type);
        if (t->len >= t->head + 2 && (be16(t->raw + t->head) >= 64 || REF_CLASS[be16(t->raw + t->head)] == REF_None)) goto raw;
        ref_export(t, n, r, fbase, index, depth);
        break;
    case TD_Array: {
        u32 dims = r16(r);
        for (u32 i = 0; i < dims; i++) {
            u32 d = r32(r);
            Node *e = node(n, "Dimension");
            attrf(e, "Flags", "0x%04X", d >> 24);
            attrf(e, "FixedSize", "0x%04X", d & 0xFFFFFF);
        }
        read_clients(t, r, 1);
        client_nodes(n, t);
        break;
    }
    case TD_Cluster:
        read_clients(t, r, ru2p2(r));
        client_nodes(n, t);
        break;
    case TD_MeasureData: attr(n, "Flavor", name_or_int(FLAVORS, 64, r16(r))); break;
    case TD_FixedPoint: fixedpoint_export(n, r); break;
    case TD_Block: attrf(n, "BlockSize", "0x%X", r32(r)); break;
    case TD_AlignedBlock:
        attrf(n, "BlockSize", "0x%X", r32(r));
        read_clients(t, r, 1);
        client_nodes(n, t);
        break;
    case TD_RepeatedBlock:
        t->repeats = r32(r);
        attri(n, "NumRepeats", t->repeats);
        read_clients(t, r, 1);
        client_nodes(n, t);
        break;
    case TD_SingleContainer:
        read_clients(t, r, 1);
        client_nodes(n, t);
        break;
    case TD_Function: function_export(t, n, r); break;
    case TD_TypeDef: {
        attrf(n, "Flag1", "0x%X", r32(r));
        u32 labels = rcount(r);
        Node *names = zalloc(sizeof(Node));
        for (u32 i = 0; i < labels; i++) attr(node(names, "Label"), "Text", rpstr(r, 1));
        /* pylabview gives the nested type 4 bytes less than its length, and goes on from there */
        u32 at = r->pos;
        Td *c = zalloc(sizeof(Td));
        c->len = ru2p2(r);
        c->flags = r8(r);
        c->type = r8(r);
        c->head = r->pos - at;
        if (c->len < c->head + 4) bail("type of %u bytes", c->len);
        c->len -= 4;
        r->pos = at;
        c->raw = rd(r, c->len);
        add_clients(t, 1)[0] = (Client){-1, 0, c};
        Node *e = node(n, "TypeDesc");
        td_type(e, c);
        attr(e, "Nested", str("True"));
        td_export(c, e, fname(fbase, "_cli00"), -1, depth + 1);
        if (names->first) n->last->next = names->first, n->last = names->last;
        break;
    }
    default:
    raw:
        plain = t->len <= 4;
        if (!plain)
            sidecar(n, index < 0 ? fname(fbase, ".bin") : fnamef(fbase, "_%04d.bin", index), 0, "bin", t->raw + 4, t->len - 4);
    }
    if (plain) inline_(n);
    bits(n, TYPEDESC_FLAGS, t->flags, plain ? 0x40 : 0);
    if (plain && t->flags & 0x40) attr(n, "Label", td_label(r->p + r->pos, r->len - r->pos));
}

static Td *top_type(u32 idx) {
    return idx >= 1 && idx <= top_count && top[idx - 1] < type_count ? &types[top[idx - 1]] : 0;
}

/* TypeDescListBase.commentSpecialTypes, for files without a type map */
static void find_purposes(void) {
    for (u32 i = 0; i < top_count; i++) {
        Td *t = top_type(i + 1), *hit = 0;
        if (!t) continue;
        if (t->type == T_RepeatedBlock && t->repeats == 51) hit = t;
        else if (t->type == T_Cluster)
            for (u32 j = 0; j < t->ncli && !hit; j++) {
                Td *c = client_type(&t->cli[j]);
                if (c->type == T_RepeatedBlock && c->repeats == 51) hit = c;
            }
        if (hit) { hit->purpose = "DSInit settings array"; break; }
    }
    for (u32 i = 0; i < top_count; i++) {
        Td *t = top_type(i + 1);
        if (!t || t->type != T_RepeatedBlock || !t->ncli) continue;
        Td *c = client_type(&t->cli[t->ncli - 1]);
        if (c->type != T_Cluster || c->ncli > sizeof DCO_TYPES) continue;
        u32 j = 0;
        while (j < c->ncli && (DCO_TYPES[j] == 255 || DCO_TYPES[j] == client_type(&c->cli[j])->type)) j++;
        if (j < c->ncli) continue;
        c->purpose = "Front Panel DCO definition";
        t->purpose = "Table of Front Panel DCOs";
        break;
    }
}

/* VCTP first: the heaps, DTHP and BDPW read it. Its nodes wait in types_node for the block. */
static Node *types_node;

static void read_types(void) {
    types = 0;
    type_count = top_count = 0;
    types_node = zalloc(sizeof(Node));
    Block *b = find_block("VCTP");
    have_types = b != 0;
    if (!b) return;
    if (b->count != 1) bail("%u VCTP sections", b->count);
    Rd r = inflate_section(&b->sect[0]);
    type_count = r32(&r);
    if (type_count > r.len) bail("%u types", type_count);
    types = zalloc((type_count + 1) * sizeof(Td));
    for (u32 i = 0; i < type_count; i++) td_read(&types[i], &r);
    top_count = ru2p2(&r);
    if (top_count > r.len) bail("%u top types", top_count);
    top = alloc((top_count + 1) * sizeof(u32));
    for (u32 i = 0; i < top_count; i++) top[i] = ru2p2(&r);
    if (r.pos != r.len) bail("bytes after VCTP");
    for (u32 i = 0; i < top_count; i++) if (top[i] >= type_count) bail("top type without a type");

    Str fbase = fname(base, "_VCTP");
    Node **comments = alloc((type_count + 1) * sizeof(Node *));
    for (u32 i = 0; i < type_count; i++) {
        comments[i] = comment(types_node, (Str){0});
        Node *n = node(types_node, "TypeDesc");
        td_type(n, &types[i]);
        td_export(&types[i], n, fnamef(fbase, "_td%04d", i), i, 0);
    }
    for (u32 i = 0; i < type_count; i++)
        for (u32 k = 0; k < types[i].ncli; k++) client_type(&types[i].cli[k]); /* bails when there is none */
    find_purposes();
    for (u32 i = 0; i < type_count; i++) {
        const char *doc = TD_CLASS[types[i].type].doc, *purpose = types[i].purpose;
        comments[i]->text = strf(" FlatTypeID %u: %s%s%s ", i, *doc ? doc : "Type Descriptor", purpose ? "; " : "", purpose ? purpose : "");
    }
    Node *t = node(types_node, "TopLevel");
    comment(t, str(" When Consolidated Type is referred to in other blocks, the TypeID is Index from this list "));
    for (u32 i = 0; i < top_count; i++) {
        Node *n = node(t, "TypeDesc");
        attri(n, "Index", i + 1);
        attri(n, "FlatTypeID", top[i]);
    }
}

/* TDObjectContainer.getClientTypeDescsByType: the terminals of an interface that go into the password salt. */
typedef struct { u32 number, string, path, budget; } Terminals;

static void count_terminals(const Td *t, Terminals *c, int depth);
static void count_terminal(const Td *t, Terminals *c, int depth) {
    if (!c->budget--) bail("too many terminals");
    if (t->type == T_Void) {}
    else if (t->type >> 4 <= 1 || t->type == T_FixedPoint) c->number++;
    else if (t->type == T_Path) c->path++;
    else if (t->type == T_String) c->string++;
    count_terminals(t, c, depth);
}
static void count_terminals(const Td *t, Terminals *c, int depth) {
    if (depth > MAX_DEPTH) bail("types too deep");
    for (u32 i = 0; i < t->ncli; i++) count_terminal(client_type(&t->cli[i]), c, depth + 1);
    if (!t->ncli && (t->type == 0x73 || t->type == 0x74) && depth) { /* a set or a map */
        Rd r = {t->raw, t->len, 4};
        for (u32 n = t->type == 0x73 ? 1 : r16(&r); n; n--) {
            Client e = {(s32)r16(&r), 0, 0};
            count_terminal(client_type(&e), c, depth + 1);
        }
    }
}
