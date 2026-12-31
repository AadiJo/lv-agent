/* Heap XML tree -> heap bytes, for lvpack.py. It writes what pylabview's LVheap.HeapNode writes.
 *
 * build.ps1 builds it, linked to the bundled python314.dll. The bundled Python has no headers, so the
 * few C API functions are declared here. They are all in the stable ABI. Objects are only touched
 * through them. lvpack.py calls encode() through ctypes.PyDLL, which keeps the GIL.
 *
 * What the code does not know raises ValueError, and lvpack.py gives the VI to pylabview. */
#include <stdarg.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

typedef struct _object PyObject;
typedef intptr_t Py_ssize_t;
#ifdef _WIN32
#define API __declspec(dllimport) extern
#define EXPORT __declspec(dllexport)
#else /* the running Python has them */
#define API extern
#define EXPORT __attribute__((visibility("default")))
#endif
API void Py_IncRef(PyObject *);
API void Py_DecRef(PyObject *);
API PyObject *PyObject_GetAttr(PyObject *, PyObject *);
API PyObject *PyUnicode_InternFromString(const char *);
API const char *PyUnicode_AsUTF8AndSize(PyObject *, Py_ssize_t *);
API PyObject *PySequence_GetItem(PyObject *, Py_ssize_t);
API Py_ssize_t PySequence_Size(PyObject *);
API Py_ssize_t PyDict_Size(PyObject *);
API int PyDict_Next(PyObject *, Py_ssize_t *, PyObject **, PyObject **);
API PyObject *PyDict_GetItemWithError(PyObject *, PyObject *);
API PyObject *PyTuple_GetItem(PyObject *, Py_ssize_t);
API long long PyLong_AsLongLong(PyObject *);
API PyObject *PyBytes_FromStringAndSize(const char *, Py_ssize_t);
API int PyBytes_AsStringAndSize(PyObject *, char **, Py_ssize_t *);
API PyObject *PyObject_CallFunction(PyObject *, const char *, ...);
API PyObject *PyErr_Occurred(void);
API void PyErr_Clear(void);
API char _Py_NoneStruct;
API PyObject *PyErr_Format(PyObject *, const char *, ...);
API PyObject *PyExc_ValueError;

/* A tag of lvpack_tables.py is id << 16 | parent flags << 8 | kind. */
enum { PLAIN, RECT, POINT, INT, STRING, TYPEID, BOOL, FILL, ELEMENT, BUF, PLOT, FILLLEAF, STRINGS };
enum { P_STRINGS = 1, P_INTS = 2, P_LISTBOX = 4, P_ELEMS = 8, P_SIZES = 16, P_DDO = 32, P_FILL = 64, P_TYPEDESC = 128 };
enum { OPEN, LEAF, CLOSE };
enum { A_CLASS = -2, A_ELEMENTS = -5, A_SCOPE = 1 << 30, A_FORMAT };
#define MULTILABEL 0x80

typedef struct {
    unsigned char *at;
    size_t size, room;
    PyObject *system, *field, *lists, *classes, *attribs; /* the tables */
    PyObject *text_bytes, *strings_bytes, *fill_bytes;    /* what stays in Python */
} Out;

typedef struct Node {
    const struct Node *parent;
    PyObject *elem;
    PyObject *list; /* the tag list of the nearest class, or NULL */
    int multilabel, flags, hex;
} Node;

static PyObject *s_tag, *s_text, *s_attrib;

static int unknown(const char *what, PyObject *about) {
    if (!PyErr_Occurred()) PyErr_Format(PyExc_ValueError, "heap %s %R", what, about);
    return -1;
}

static int room(Out *o, size_t more) {
    if (o->size + more <= o->room) return 0;
    size_t size = (o->size + more) * 2;
    unsigned char *at = realloc(o->at, size);
    if (!at) { PyErr_Format(PyExc_ValueError, "heap too large"); return -1; }
    o->at = at;
    o->room = size;
    return 0;
}

static void big(Out *o, int64_t value, int size) {
    for (int i = size - 1; i >= 0; i--) o->at[o->size++] = (unsigned char)(value >> (8 * i));
}

static void u124(Out *o, int64_t v) {
    if (v >= 0xFFFF) { big(o, 0xFE, 1); big(o, v, 4); }
    else if (v >= 0xFE) { big(o, 0xFF, 1); big(o, v, 2); }
    else big(o, v, 1);
}

static void s124(Out *o, int64_t v) {
    if (v > 0x7FFF || v < -0x8000) { big(o, 0x80, 1); big(o, v, 4); }
    else if (v > 127 || v <= -127) { big(o, 0x81, 1); big(o, v, 2); }
    else big(o, v, 1);
}

static void s24(Out *o, int64_t v) {
    if (v >= 0x7FFF || v < -0x8000) { big(o, 0x8000, 2); big(o, v, 4); }
    else big(o, v, 2);
}

/* int(text, 0) for what pylabview writes: decimal without a leading zero, or 0x. Moves *p. */
static int integer(const char **p, const char *end, int64_t *out) {
    const char *s = *p, *first;
    int minus = s < end && *s == '-', digits = 0;
    uint64_t v = 0;
    if (minus) s++;
    first = s;
    if (end - s > 2 && s[0] == '0' && s[1] == 'x') {
        for (s += 2; s < end; s++, digits++) {
            int c = *s;
            if (c >= '0' && c <= '9') c -= '0';
            else if (c >= 'A' && c <= 'F') c -= 'A' - 10;
            else break;
            v = v << 4 | (unsigned)c;
        }
        if (digits > 15) return -1;
    } else {
        for (; s < end && *s >= '0' && *s <= '9'; s++, digits++) v = v * 10 + (unsigned)(*s - '0');
        if (digits > 18 || (digits > 1 && *first == '0')) return -1;
    }
    if (!digits) return -1;
    *out = minus ? -(int64_t)v : (int64_t)v;
    *p = s;
    return 0;
}

static int whole(const char *s, Py_ssize_t n, int64_t *out) {
    const char *p = s;
    return integer(&p, s + n, out) || p != s + n ? -1 : 0;
}

/* "(a, b, ...)" with `count` 16-bit numbers. */
static int numbers(const char *s, Py_ssize_t n, int count, int64_t *out) {
    const char *end = s + n;
    if (n < 2 || *s++ != '(') return -1;
    for (int i = 0; i < count; i++) {
        while (s < end && *s == ' ') s++;
        if (integer(&s, end, &out[i]) || out[i] < -0x8000 || out[i] > 0x7FFF) return -1;
        if (i < count - 1 && (s >= end || *s++ != ',')) return -1;
    }
    while (s < end && *s == ' ') s++;
    return s == end - 1 && *s == ')' ? 0 : -1;
}

static int long_of(PyObject *number, int64_t *out) {
    *out = PyLong_AsLongLong(number);
    return *out == -1 && PyErr_Occurred() ? -1 : 0;
}

/* The number in a name without an entry in the tables, such as Tag027D: `prefix` and 4 to 8 hex digits. */
static int numbered(PyObject *name, const char *prefix, int64_t *out) {
    Py_ssize_t n;
    size_t head = strlen(prefix);
    const char *s = PyErr_Occurred() ? NULL : PyUnicode_AsUTF8AndSize(name, &n);
    if (!s || n < (Py_ssize_t)head + 4 || n > (Py_ssize_t)head + 8 || memcmp(s, prefix, head)) return -1;
    *out = 0;
    for (s += head; *s; s++) {
        int c = *s;
        if (c >= '0' && c <= '9') c -= '0';
        else if (c >= 'A' && c <= 'F') c -= 'A' - 10;
        else return -1;
        *out = *out << 4 | c;
    }
    return *out > INT32_MAX ? -1 : 0;
}

/* The table entry of a tag below `up`. */
static int tag_of(Out *o, const Node *up, PyObject *tag, int64_t *out) {
    PyObject *found = PyDict_GetItemWithError(o->system, tag);
    if (!found && up && up->list) found = PyDict_GetItemWithError(up->list, tag);
    if (!found) found = PyDict_GetItemWithError(o->field, tag);
    if (found) return long_of(found, out);
    if (numbered(tag, "Tag", out)) return unknown("tag", tag);
    *out <<= 16;
    return 0;
}

/* The stripped text of an element, as UTF-8. *keep is the object the bytes belong to. */
static int text_of(PyObject *elem, PyObject **keep, const char **s, Py_ssize_t *n) {
    PyObject *text = PyObject_GetAttr(elem, s_text);
    if (!text) return -1;
    *keep = text;
    *s = PyUnicode_AsUTF8AndSize(text, n);
    if (!*s) { /* None, or a lone surrogate */
        PyErr_Clear();
        *s = "";
        *n = 0;
        return (char *)text == &_Py_NoneStruct ? 0 : unknown("text of", elem);
    }
    const char *a = *s, *b = a + *n;
#define SPACE(c) ((c) == ' ' || ((c) >= 9 && (c) <= 13) || ((c) >= 0x1C && (c) <= 0x1F))
    while (a < b && SPACE(*a)) a++;
    while (a < b && SPACE(b[-1])) b--;
    /* str.strip() also takes spaces outside ASCII */
    if (a < b && (*a & 0x80 || b[-1] & 0x80)) return unknown("text of", elem);
    *s = a;
    *n = b - a;
    return 0;
}

/* The bytes a Python helper makes of the text. */
static int put_object(Out *o, PyObject *made, int count) {
    char *at;
    Py_ssize_t n;
    if (!made) return -1;
    if (PyBytes_AsStringAndSize(made, &at, &n) || room(o, (size_t)n + 64)) { Py_DecRef(made); return -1; }
    if (count && n > 4) u124(o, n);
    memcpy(o->at + o->size, at, (size_t)n);
    o->size += (size_t)n;
    Py_DecRef(made);
    return n <= 4 ? (int)n : 6;
}

/* The TypeID of the first typeDesc child of `up`, 0 without one. */
static int type_of(Out *o, const Node *up, int64_t *out) {
    Py_ssize_t count = PySequence_Size(up->elem);
    *out = 0;
    for (Py_ssize_t i = 0; i < count; i++) {
        PyObject *child = PySequence_GetItem(up->elem, i), *tag, *keep = NULL;
        int64_t entry = 0;
        const char *s;
        Py_ssize_t n;
        int bad = !child || !(tag = PyObject_GetAttr(child, s_tag));
        if (bad) { if (child) Py_DecRef(child); return -1; }
        bad = tag_of(o, up, tag, &entry);
        Py_DecRef(tag);
        if (!bad && entry >> 8 & P_TYPEDESC) {
            bad = text_of(child, &keep, &s, &n);
            if (!bad && (n < 9 || memcmp(s, "TypeID(", 7) || s[n - 1] != ')' || whole(s + 7, n - 8, out)))
                bad = unknown("type of", child);
            if (keep) Py_DecRef(keep);
            Py_DecRef(child);
            return bad ? -1 : 0;
        }
        Py_DecRef(child);
        if (bad) return -1;
    }
    return 0;
}

/* Writes the content and gives its size code, or -1. */
static int content(Out *o, int kind, int hex, const Node *up, PyObject *elem, const char *s, Py_ssize_t n) {
    int64_t v[4];
    if (room(o, (size_t)n + 64)) return -1;
    switch (hex ? PLAIN : kind) {
    case PLAIN:
        if (!n) return 0;
        if (n == 4 && !memcmp(s, "True", 4)) return 7;
        if (n == 5 && !memcmp(s, "False", 5)) return 0;
        if (n & 1) break;
        if (n > 8) u124(o, n / 2);
        for (Py_ssize_t i = 0; i < n; i++) {
            int c = s[i];
            if (c >= '0' && c <= '9') c -= '0';
            else if (c >= 'A' && c <= 'F') c -= 'A' - 10;
            else if (c >= 'a' && c <= 'f') c -= 'a' - 10;
            else return unknown("text of", elem);
            if (i & 1) o->at[o->size++] |= (unsigned char)c;
            else o->at[o->size] = (unsigned char)(c << 4);
        }
        return n > 8 ? 6 : (int)(n / 2);
    case RECT:
        if (numbers(s, n, 4, v)) break;
        big(o, 8, 1);
        for (int i = 0; i < 4; i++) big(o, v[i], 2);
        return 6;
    case POINT: /* "(y, x)", stored x first */
        if (numbers(s, n, 2, v)) break;
        big(o, v[1], 2);
        big(o, v[0], 2);
        return 4;
    case TYPEID:
        if (n < 9 || memcmp(s, "TypeID(", 7) || s[n - 1] != ')') break;
        s += 7;
        n -= 8;
        /* fall through */
    case INT: {
        int size = 1;
        if (!n) return 0;
        if (whole(s, n, v)) break;
        while (size < 8 && (v[0] < -(1LL << (size * 8 - 1)) || v[0] > (1LL << (size * 8 - 1)) - 1)) size++;
        if (size > 4) u124(o, size);
        big(o, v[0], size);
        return size > 4 ? 6 : size;
    }
    case BOOL:
        if (n == 4 && !memcmp(s, "True", 4)) return 7;
        if (n == 5 && !memcmp(s, "False", 5)) return 0;
        break;
    case STRING: {
        if (n == 6 && !memcmp(s, "[NULL]", 6)) return 0;
        if (n < 2 || *s != '"' || s[n - 1] != '"') break;
        s++;
        n -= 2;
        int plain = 1;
        for (Py_ssize_t i = 0; i < n && plain; i++) plain = !(s[i] & 0x80) && s[i] != '\r' && (s[i] != '&' || s[i + 1] != '#');
        if (!plain) return put_object(o, PyObject_CallFunction(o->text_bytes, "s#", s, n), 1);
        if (n > 4) u124(o, n);
        memcpy(o->at + o->size, s, (size_t)n);
        o->size += (size_t)n;
        return n > 4 ? 6 : (int)n;
    }
    case STRINGS:
        return put_object(o, PyObject_CallFunction(o->strings_bytes, "s#", s, n), 1);
    case FILL:
    case FILLLEAF: {
        if (kind == FILLLEAF && (up->hex || !up->parent)) break;
        if (!up || type_of(o, kind == FILLLEAF ? up->parent : up, v)) return -1;
        return put_object(o, PyObject_CallFunction(o->fill_bytes, "Ls#i", (long long)v[0], s, n, kind == FILLLEAF), 1);
    }
    }
    return unknown("text of", elem);
}

static int node(Out *o, const Node *up, PyObject *elem, int depth) {
    PyObject *tag = PyObject_GetAttr(elem, s_tag), *attrib, *name, *value, *keep = NULL;
    Node me = {up, elem, up ? up->list : NULL, up ? up->multilabel : 0, 0, 0};
    int64_t entry, ids[16], values[16], scope = -1;
    Py_ssize_t at = 0, n;
    int count = 0, elements = 0, bad, kind, size;
    const char *s;

    if (!tag) return -1;
    bad = depth > 120 ? unknown("depth at", tag) : tag_of(o, up, tag, &entry);
    Py_DecRef(tag);
    if (bad) return -1;
    me.flags = (int)(entry >> 8 & 0xFF);
    kind = (int)(entry & 0xFF);
    entry >>= 16;
    if (kind == ELEMENT) {
        const Node *over = up ? up->parent : NULL;
        kind = !up ? PLAIN : up->flags & P_STRINGS ? STRING : up->flags & P_INTS ? INT
            : !over || !(over->flags & P_LISTBOX) ? PLAIN : up->flags & P_ELEMS ? STRING : up->flags & P_SIZES ? INT : -1;
        if (kind < 0) return unknown("list item", elem);
    }
    else if (kind == BUF) kind = me.multilabel ? STRINGS : PLAIN;
    else if (kind == PLOT) kind = up && up->flags & P_DDO ? INT : PLAIN;
    else if (kind == FILLLEAF) kind = up && up->flags & P_FILL ? FILLLEAF : PLAIN;

    if (!(attrib = PyObject_GetAttr(elem, s_attrib))) return -1;
    while (!bad && PyDict_Next(attrib, &at, &name, &value)) {
        PyObject *known = PyDict_GetItemWithError(o->attribs, name);
        int64_t id, v;
        if ((known ? long_of(known, &id) : numbered(name, "Prop", &id)) || !(s = PyUnicode_AsUTF8AndSize(value, &n))) { bad = unknown("attribute", name); break; }
        if (id == A_FORMAT) { me.hex = n == 3 && !memcmp(s, "hex", 3); continue; }
        if (id == A_CLASS) {
            PyObject *found = PyDict_GetItemWithError(o->classes, value);
            if (found ? long_of(found, &v) : numbered(value, "Class", &v)) { bad = unknown("class", value); break; }
            if (!found) v <<= 8;
            me.multilabel = v & MULTILABEL;
            me.list = v & 0x7F ? PyTuple_GetItem(o->lists, (v & 0x7F) - 1) : NULL;
            v >>= 8;
        }
        else if (whole(s, n, &v) || v < INT32_MIN || v > INT32_MAX) { bad = unknown("number", value); break; }
        if (id == A_SCOPE) { scope = v; continue; }
        if (id == A_ELEMENTS) elements = 1;
        if (count == 16) { bad = unknown("attributes of", elem); break; }
        ids[count] = id;
        values[count++] = v;
    }
    Py_DecRef(attrib);
    if (bad) return -1;

    Py_ssize_t children = PySequence_Size(elem);
    if (scope < 0) scope = !children && !elements ? LEAF : OPEN;
    if (scope > CLOSE) return unknown("scope of", elem);
    if (room(o, 256)) return -1;
    size_t head = o->size;
    if (entry + 31 < 1023) big(o, entry + 31, 2);
    else { big(o, 1023, 2); big(o, entry, 4); }
    if (count) {
        u124(o, count);
        for (int i = 0; i < count; i++) { s124(o, ids[i]); s24(o, values[i]); }
    }
    if (!text_of(elem, &keep, &s, &n)) size = content(o, kind, me.hex, up, elem, s, n);
    else size = -1;
    if (keep) Py_DecRef(keep);
    if (size < 0) return -1;
    o->at[head] |= (unsigned char)(size << 5 | (count > 0) << 4 | (int)scope << 2);

    for (Py_ssize_t i = 0; i < children; i++) {
        PyObject *child = PySequence_GetItem(elem, i);
        if (!child) return -1;
        bad = node(o, &me, child, depth + 1);
        Py_DecRef(child);
        if (bad) return -1;
    }
    if (scope == OPEN) { /* the closing entry has the empty value of its kind */
        if (room(o, 64)) return -1;
        size = kind == RECT ? 6 : kind == POINT ? 4 : kind == INT || kind == TYPEID ? 1 : 0;
        head = o->size;
        if (entry + 31 < 1023) big(o, entry + 31, 2);
        else { big(o, 1023, 2); big(o, entry, 4); }
        o->at[head] |= (unsigned char)(size << 5 | CLOSE << 2);
        if (kind == RECT) { big(o, 8, 1); big(o, 0, 8); }
        else if (size) big(o, 0, size);
    }
    return 0;
}

/* tables = (system, field, lists, classes, attribs), helpers = (text, strings, fill).
 * The bytes start with their own 4-byte length, as a heap block does. */
EXPORT PyObject *encode(PyObject *root, PyObject *tables, PyObject *helpers) {
    Out o = {0};
    PyObject *made = NULL;
    if (!s_tag) {
        s_tag = PyUnicode_InternFromString("tag");
        s_text = PyUnicode_InternFromString("text");
        s_attrib = PyUnicode_InternFromString("attrib");
    }
    o.system = PyTuple_GetItem(tables, 0);
    o.field = PyTuple_GetItem(tables, 1);
    o.lists = PyTuple_GetItem(tables, 2);
    o.classes = PyTuple_GetItem(tables, 3);
    o.attribs = PyTuple_GetItem(tables, 4);
    o.text_bytes = PyTuple_GetItem(helpers, 0);
    o.strings_bytes = PyTuple_GetItem(helpers, 1);
    o.fill_bytes = PyTuple_GetItem(helpers, 2);
    if (PyErr_Occurred() || room(&o, 1 << 16)) return NULL;
    big(&o, 0, 4);
    if (!node(&o, NULL, root, 0)) {
        size_t size = o.size;
        o.size = 0;
        big(&o, (int64_t)size - 4, 4);
        made = PyBytes_FromStringAndSize((char *)o.at, (Py_ssize_t)size);
    }
    free(o.at);
    return made;
}
