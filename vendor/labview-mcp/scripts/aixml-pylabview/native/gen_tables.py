"""Write viread_tables.h: the names, enums and node kinds that viread.c needs, taken from pylabview itself.

build.ps1 runs it before gcc. Run it by hand with the bundled Python: python.exe gen_tables.py OUT.h
"""

import enum
import inspect
import os
import re
import struct
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "..", "tools", "pylabview", "runtime", "app"))

from pylabview import LVblock, LVdatatype, LVdatatyperef, LVheap, LVinstrument, LVlinkinfo, LVmisc, LVparts  # noqa: E402

out = []


def cstr(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def doc(cls):
    return (cls.__doc__ or "").split("\n")[0].strip()


def define(prefix, names):
    for i, n in enumerate(names):
        out.append(f"#define {prefix}{n} {i}")


# --- text encoding -------------------------------------------------------
out.append("static const u16 MAC_ROMAN[128] = {%s};" % ",".join(str(ord(bytes([b]).decode("mac_roman"))) for b in range(128, 256)))

# --- heap tags -------------------------------------------------------------
H = LVheap
KINDS = ["GENERIC", "RECT", "POINT", "STDINT", "STRING", "TYPEID", "BOOL", "DATAFILL"]
KIND_LISTS = [H.NODE_RECT_TAGS_LIST, H.NODE_POINT_TAGS_LIST, H.NODE_STDINT_AUTOLEN_TAGS_LIST, H.NODE_STRING_TAGS_LIST,
              H.NODE_TYPEID_TAGS_LIST, H.NODE_BOOL_TAGS_LIST, H.NODE_DATAFILL_TAGS_LIST]
define("K_", KINDS + ["PSTRLIST", "LEAF"])
# What createObjectNode asks about a tag or about its parent's tag.
F = H.OBJ_FIELD_TAGS
FLAGS = [
    ("F_ARRAY_ELEMENT", (H.SL_SYSTEM_TAGS.SL__arrayElement,)),
    ("F_STRING_ARRAY", H.NODE_STRING_ARRAY_TAGS_LIST),
    ("F_INT_ARRAY", H.NODE_STDINT_AUTOLEN_ARRAY_TAGS_LIST),
    ("F_LISTBOX_STRINGS", (F.OF__baseListboxItemStrings,)),
    ("F_DIM_ELEMS", (H.OBJ_MULTI_DIM_TAGS.OF__multiDimArrayElems,)),
    ("F_DIM_SIZES", (H.OBJ_MULTI_DIM_TAGS.OF__multiDimArraySizes,)),
    ("F_BUF", (F.OF__buf,)),
    ("F_ACTIVE_PLOT", (F.OF__activePlot,)),
    ("F_DDO", (F.OF__ddo,)),
    ("F_FILL_LEAF", H.NODE_DTFILLEAF_TAGS_LIST),
    ("F_DATAFILL", H.NODE_DATAFILL_TAGS_LIST),
    ("F_TYPEDESC", (F.OF__typeDesc,)),
    ("F_IMAGINARY", (H.OBJ_COMPLEX_SCALAR_TAGS.OF__imaginary,)),
]
for i, (name, _) in enumerate(FLAGS):
    out.append(f"#define {name} {1 << i}")
tag_entries = {}


def tag_entry(en):
    if en not in tag_entries:
        kind = next((i + 1 for i, l in enumerate(KIND_LISTS) if en in l), 0)
        flags = sum(1 << i for i, (_, l) in enumerate(FLAGS) if en in l)
        name = en.name if isinstance(en, H.SL_SYSTEM_TAGS) else en.name[4:]
        tag_entries[en] = (len(tag_entries) + 1, name, kind, flags)
    return tag_entries[en][0]


lists = [None] + sorted(set(H.CLASS_EN_TO_TAG_LIST_MAPPING.values()), key=lambda c: c.__name__)
RAW_TAGS = 1023  # ids -31..991, the ones that fit the two byte form
rows = []
for tags in lists:
    row = []
    for tid in range(-31, RAW_TAGS - 31):
        en = next((l(tid) for l in (H.SL_SYSTEM_TAGS, tags, F) if l and l.has_value(tid)), None)
        row.append(tag_entry(en) if en is not None else 0)
    rows.append(row)
for l in [H.SL_SYSTEM_TAGS, F] + lists[1:]:
    assert all(-31 <= t.value < RAW_TAGS - 31 for t in l), l
out.append("typedef struct { const char *name; u16 kind, flags; } TagInfo;")
out.append("static const TagInfo TAGS[] = {{0,0,0},")
out += [f"{{{cstr(n)},{k},{f}}}," for _, n, k, f in tag_entries.values()]
out.append("};")
out.append(f"static const u16 TAG_INDEX[{len(lists)}][{RAW_TAGS}] = {{")
out += ["{%s}," % ",".join(map(str, r)) for r in rows]
out.append("};")

C = H.SL_CLASS_TAGS
top = max(c.value for c in C)
assert min(c.value for c in C) >= 0
out.append("typedef struct { const char *name; u8 tags, multiLabel; } ClassInfo;")
out.append(f"#define CLASS_COUNT {top + 1}")
out.append(f"static const ClassInfo CLASSES[{top + 1}] = {{")
for v in range(top + 1):
    if C.has_value(v):
        c = C(v)
        tl = H.CLASS_EN_TO_TAG_LIST_MAPPING.get(c)
        out.append(f"[{v}]={{{cstr(c.name[4:])},{lists.index(tl) if tl else 0},{int(c is C.SL__multiLabel)}}},")
out.append("};")
multi = list(H.SL_MULTI_DIM_CLASS_TAGS)
assert [m.value for m in multi] == [0]
out.append(f"static const ClassInfo MULTI_DIM_CLASS = {{{cstr(multi[0].name)},{lists.index(H.CLASS_EN_TO_TAG_LIST_MAPPING[multi[0]])},0}};")
out.append(f"#define DEFAULT_CLASS {C.SL__oHExt.value}")
for a in H.SL_SYSTEM_ATTRIB_TAGS:
    out.append(f"#define ATTR_{a.name[4:]} ({a.value})")
attrs = {a.value: a.name[4:] for a in H.SL_SYSTEM_ATTRIB_TAGS}
assert all(-8 < v < 0 for v in attrs)
out.append("static const char *const ATTR_NAMES[8] = {%s};" % ",".join(cstr(attrs[-i]) if -i in attrs else "0" for i in range(8)))


# The text of the few 128-bit floats that LabVIEW writes as a limit. C has no such float here.
def quad(bits):
    v = LVdatatype.numericToStringUnequivocal
    from pylabview.LVmisc import readQuadFloat
    import io
    return v(readQuadFloat(io.BytesIO(bits.to_bytes(16, "big"))), LVdatatype.TD_FULL_TYPE.NumFloatExt)


out.append("static const struct { u64 hi; const char *text; } QUADS[] = {")
for hi in (0, 0xFFFF000000000000, 0x7FFF000000000000):
    out.append(f"{{0x{hi:016X}ull,{cstr(quad(hi << 64))}}},")
out.append("};")


# --- enums printed by name ---------------------------------------------------
def names(cname, en, size):
    d = {}
    for m in en:
        d.setdefault(m.value, m.name)
    out.append(f"static const char *const {cname}[{size}] = {{%s}};" % ",".join(f"[{v}]={cstr(n)}" for v, n in d.items() if 0 <= v < size))


def bitfields(cname, en):
    out.append(f"static const BitName {cname}[] = {{")
    for m in en:
        out.append(f"{{{cstr(m.name)},0x{m.value:X}u,{int(not re.match('(^[A-Za-z]{0,3}Bit[0-9]+$)', m.name))}}},")
    out.append("{0,0,0}};")


out.append("typedef struct { const char *name; u32 mask; int always; } BitName;")
bitfields("TYPEDESC_FLAGS", LVdatatype.TYPEDESC_FLAGS)
for n in ("VI_EXEC_FLAGS", "VI_FLAGS2", "VI_BTN_HIDE_FLAGS", "VI_IN_ST_FLAGS", "VI_FP_FLAGS", "VI_FLAGS0C", "VI_FLAGS12"):
    bitfields(n, getattr(LVinstrument, n))
out.append(f"#define LIB_PROTECTED 0x{LVinstrument.VI_EXEC_FLAGS.LibProtected.value:X}u")
names("VI_TYPES", LVinstrument.VI_TYPE, 64)
names("TD_TYPES", LVdatatype.TD_FULL_TYPE, 256)
names("FLAVORS", LVdatatype.MEASURE_DATA_FLAVOR, 64)
names("TAG_TYPES", LVdatatype.TAG_TYPE, 64)
names("REF_TYPES", LVdatatyperef.REFNUM_TYPE, 64)
T = LVdatatype.TD_FULL_TYPE
for m in T:
    out.append(f"#define T_{m.name} {int(m)}")

# --- type descriptors: which class reads each type, and its comment -----------
vi = SimpleNamespace(src_fname="", textEncoding="mac_roman")
po = SimpleNamespace(verbose=0)
td_objs = [LVdatatype.newTDObject(vi, ("VCTP", 0), -1, 0, t, po) for t in range(256)]
td_classes = sorted({type(o).__name__ for o in td_objs})
define("", [c.replace("TDObject", "TD_", 1) if c != "TDObject" else "TD_Base" for c in td_classes])
out.append("static const struct { u8 cls; const char *doc; } TD_CLASS[256] = {")
out += [f"{{{td_classes.index(type(o).__name__)},{cstr(o.full_name)}}}," for o in td_objs]
out.append("};")
td = SimpleNamespace(clients=[], items=[], objects=[], index=-1)
ref_objs = [LVdatatyperef.newTDObjectRef(vi, ("VCTP", 0), td, r, po) for r in range(64)]
ref_classes = [None] + sorted({type(o).__name__ for o in ref_objs if o is not None})
define("", ["REF_None"] + [c.replace("Refnum", "REF_", 1) for c in ref_classes[1:]])
out.append("static const u8 REF_CLASS[64] = {%s};" % ",".join(str(ref_classes.index(type(o).__name__) if o is not None else 0) for o in ref_objs))

# The types of the Front Panel DCO record, 255 for any.
dco = [LVdatatype.ctypeToFullTypeEnum(f[1]) for f in LVparts.DCO._fields_]
out.append("static const u8 DCO_TYPES[] = {%s};" % ",".join(str(int(t)) if t is not None else "255" for t in dco))

# --- blocks --------------------------------------------------------------------
out.append("static const struct { const char *pretty, *doc; } BLOCKS[] = {")
for n, c in inspect.getmembers(LVblock, inspect.isclass):
    if issubclass(c, LVblock.Block):
        out.append(f"{{{cstr(n)},{cstr(doc(c))}}},")
out.append("};")
out.append(f"#define GENERIC_DOC {cstr(doc(LVblock.Block))}")

# --- link objects ----------------------------------------------------------------
HANDLERS = {
    "AX": "AXDT AXVT", "BSVR": "BSVR", "HEAPAPI": "DDPI DyOM FPPI PNOM TCPI", "DNHEAP": "DNDA", "DNVI": "DNVA", "H2CC": "H2CC",
    "V2CC": "V2CC", "OFFGI": "HXCI XCXI XNXI", "IUVI": "IUVI", "NEXF": "NEXF DSEF", "NSCR": "NSCR", "HEAPVI": "PUPV SVVI TDCC",
    "RCFL": "RCFL", "TYPED": "VICC VIPV", "BASIC": "VILB", "VIAPI": "VIPI", "VIVI": "VIVI", "GI": "VIXC VIXN",
    "RAISES": "HpVL HpVr VIVl VIVr", "DSDS": "DSDS", "OFFSET": "DSSV",  # lv-agent patch: the links of LIds
}
define("L_", ["UNKNOWN"] + list(HANDLERS))


def link(lst, ident):
    try:
        return LVlinkinfo.newLinkObject(vi, ("LIvi", 0), lst, ident, po)
    except AttributeError:
        return None


cls_handler = {}
for i, (_, idents) in enumerate(HANDLERS.items()):
    for ident in idents.split():
        cls_handler[type(link(b"____", ident.encode()))] = i + 1
src = inspect.getsource(LVlinkinfo.newLinkObject)
idents = sorted({eval(m) for m in re.findall(r"b'[^']{4}'", src)})
list_idents = [b"LVIN", b"LVCC", b"FPHP", b"BDHP", b"VIDS"]  # lv-agent patch: VIDS, the list of LIds
out.append("static const struct { char list[5], ident[5]; u8 handler; const char *doc; } LINKS[] = {")
for lst in list_idents:
    for ident in idents:
        o = link(lst, ident)
        if o is not None:
            out.append(f"{{{cstr(lst.decode())},{cstr(ident.decode())},{cls_handler.get(type(o), 0)},{cstr(o.full_name)}}},")
out.append("};")

# --- icon palettes: 256 colours as r, g, b --------------------------------------
for n in (2, 16, 256):
    colours = getattr(LVmisc, f"LABVIEW_COLOR_PALETTE_{n}")
    out.append(f"static const u8 PALETTE_{n}[768] = {{{','.join(str(b) for c in colours for b in c.to_bytes(3, 'big'))}}};")

with open(sys.argv[1], "w", encoding="ascii", newline="\n") as f:
    f.write("/* Written by gen_tables.py from pylabview. Do not edit. */\n" + "\n".join(out) + "\n")
