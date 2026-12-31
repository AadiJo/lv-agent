# -*- coding: utf-8 -*-
"""Bundle -> VI file bytes, without pylabview. `pack` gives exactly the bytes `pylabview -c` writes.

native/heapenc.dll encodes the two heaps, which hold nearly all of a VI. This module encodes the
rest: types, links, settings, icons and the resource file around them. It knows what LabVIEW 2020
and later files hold in practice. Anything else raises Unknown, and lvheap.rebuild gives the whole
bundle to pylabview, which also words every error message. Never guess here: raise.

lvpack_tables.py holds pylabview's tag, class, flag and type numbers. Write it again after a
pylabview update, with pylabview on the path:  python.exe lvpack.py --tables
"""
import ctypes
import functools
import hashlib
import os
from _md5 import md5  # lv-agent patch: Python's own, hashlib.md5 loads OpenSSL first, 1.3 ms of each edit
import re
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))

u16 = struct.Struct(">H").pack
u32 = struct.Struct(">I").pack
s32 = struct.Struct(">i").pack
u64 = struct.Struct(">Q").pack


class Unknown(Exception):
    """Something this module does not encode. pylabview has to write the VI."""


def u2p2(value):
    return u16(value) if value <= 0x7FFF else u32(value | 0x80000000)


def pstr(data, pad=1):
    """Pascal string, padded to a multiple of `pad` bytes."""
    data = bytes((len(data),)) + data
    return data + bytes(-len(data) % pad)


def names(items):
    return u32(len(items)) + b"".join(map(pstr, items))


def zipped(data):
    return u32(len(data)) + zlib.compress(data)


def only(elem, *tags):
    """Raises unless every child of `elem` has one of `tags`."""
    for child in elem:
        if child.tag not in tags:
            raise Unknown("%s in %s" % (child.tag, elem.tag))


def bitfields(elem, table):
    value = 0
    for name, text in elem.attrib.items():
        if name in table:
            shift, mask = table[name]
            value |= (int(text, 0) << shift) & mask
    return value


def enum_value(table, text):
    found = table.get(text.lower())
    return int(text, 0) if found is None else found


@functools.lru_cache(maxsize=None)
def ident_of(tag):
    """The 4 bytes of a block or link tag (pylabview's getRsrcTypeFromPrettyStr)."""
    if len(tag) > 4:
        tag = tag.replace("sh", "#")
    if len(tag) > 4:
        for digit, word in enumerate(("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")):
            if tag.startswith(word):
                tag = str(digit) + tag[len(word):]
                break
    if len(tag) > 4:
        tag = tag.replace("spec", "?")
    return tag.encode("ascii").ljust(4)[:4]


PRINTING = {
    "Options1": ("Field00", "Field04", "Field08", "Field0C", "Field10", "Field14", "Field18", "Field1C", "Field20", "Flags",
                 "Field28", "Orientation", "MarginUnit", "Field44", "Field48"),
    "Options2": ("Field5C", "Field60", "Field64", "Field68", "Field6C", "Field70", "HeaderContents", "Field78", "Field7C",
                 "DriverPaperSize", "Field84", "Field88", "Field8C"),
}
_LINE_ENDS = {"CR": b"\r", "LF": b"\n", "CRLF": b"\r\n"}
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")  # what no XML file holds


def unescape(text):
    """Control characters as pylabview stores them in text, `&#x0D;`."""
    if "&#x" in text:
        for code in range(32):
            if code not in (9, 10):
                text = text.replace("&#x%02X;" % code, chr(code))
    return text


class Types:
    """The VCTP block: `bytes`, and for each flat type its kind and its children."""

    def __init__(self, vi, section):
        self.vi = vi
        self.kinds, self.children, data, top = [], [], [], {}
        for elem in section:
            if elem.tag == "TypeDesc":
                kind, children, body = self.encode(elem, 4)
                self.kinds.append(kind)
                self.children.append(children)
                data.append(body)
            elif elem.tag == "TopLevel":
                for entry in elem:
                    if entry.tag != "TypeDesc" or top.setdefault(int(entry.get("Index"), 0), entry) is not entry:
                        raise Unknown("top level type")
            else:
                raise Unknown("%s in VCTP" % elem.tag)
        # The flat type of each top level index, which counts from 1
        self.top = [int(top[index].get("FlatTypeID"), 0) for index in range(1, len(top) + 1)]
        for children in (self.top, *self.children):
            for child in children:
                if not isinstance(child, tuple) and not 0 <= child < len(data):
                    raise Unknown("type index")
        self.bytes = u32(len(data)) + b"".join(data) + u16(len(self.top)) + b"".join(map(u16, self.top))

    def encode(self, elem, head):
        """(kind, children, bytes) of one TypeDesc. A child is a flat index, or such a tuple when nested."""
        kind = enum_value(TYPES, elem.get("Type"))
        if not 0 <= kind <= 0xFF:
            raise Unknown("type kind")
        flags = bitfields(elem, TYPEDESC_FLAGS)
        label = elem.get("Label")
        fmt = elem.get("Format")
        if fmt == "bin":
            if label is not None or len(elem):
                raise Unknown("binary type with parts")
            body, children = self.vi.file(elem), ()
            if kind != 0x70:
                if len(body) & 1:
                    raise Unknown("binary type 0x%02X" % kind)
                children = self.collection(kind, body)
        elif fmt == "inline":
            encoder = TYPE_ENCODERS.get(kind)
            if encoder is None:
                raise Unknown("type 0x%02X" % kind)
            children, body = encoder(self, elem)
            if label is None:
                flags &= ~0x40
            else:
                flags |= 0x40
                body += pstr(self.vi.encode(label)[:255], 2)
        else:
            raise Unknown("type format %s" % fmt)
        size = len(body) + head
        return kind, children, (u16(size) if size <= 0x7FFF else u32(size + 2 | 0x80000000)) + bytes((flags, kind)) + body

    @staticmethod
    def collection(kind, body):
        """The flat indexes in a set (0x73) or a map (0x74)."""
        if kind == 0x73:
            return struct.unpack_from(">H", body)
        if kind == 0x74:
            return struct.unpack_from(">%dH" % struct.unpack_from(">H", body)[0], body, 2)
        raise Unknown("binary type 0x%02X" % kind)

    @staticmethod
    def indexes(elem):
        """The children of a type that refers to all of them by index."""
        found = []
        for child in elem:
            if child.tag != "TypeDesc" or len(child):
                raise Unknown("%s in a type" % child.tag)
            found.append(int(child.attrib["TypeID"], 0))
        return found

    @staticmethod
    def unit(elem):
        """The byte at the end of a number type, absent in old ones."""
        prop = elem.get("Prop1")
        return b"" if prop is None else bytes((int(prop, 0),))

    def plain(self, elem):
        only(elem)
        return (), b""

    def numeric(self, elem):
        only(elem)
        return (), self.unit(elem)

    def enumeration(self, elem):
        only(elem, "EnumLabel")
        body = u16(len(elem)) + b"".join([pstr(self.vi.text(label)) for label in elem])
        return (), body + bytes(len(body) & 1) + self.unit(elem)

    def physical(self, elem):
        only(elem, "PhysUnit")
        units = [u16(int(unit.get(name), 0)) for unit in elem for name in ("Val1", "Val2")]
        return (), u16(len(elem)) + b"".join(units) + self.unit(elem)

    def blob(self, elem):
        only(elem)
        return (), u32(int(elem.get("Prop1"), 0))

    def array(self, elem):
        dimensions, children = [], []
        for child in elem:
            if child.tag == "Dimension":
                dimensions.append(u32(int(child.attrib["Flags"], 0) << 24 | int(child.attrib["FixedSize"], 0)))
            elif child.tag == "TypeDesc":
                children.append(int(child.attrib["TypeID"], 0))
            else:
                raise Unknown("%s in an array type" % child.tag)
        return children, u16(len(dimensions)) + b"".join(dimensions) + b"".join(map(u2p2, children))

    def cluster(self, elem):
        children = self.indexes(elem)
        return children, u16(len(children)) + b"".join(map(u2p2, children))

    def pointer(self, elem):
        child, = self.indexes(elem)
        return [child], u2p2(child)

    def sized(self, elem):
        """A block of memory: its size, or how often its one child repeats."""
        children = self.indexes(elem)
        if len(children) > 1:
            raise Unknown("block type")
        return children, u32(int(elem.get("NumRepeats") or elem.get("BlockSize"), 0)) + b"".join(map(u2p2, children))

    def measure(self, elem):
        only(elem)
        return (), u16(enum_value(FLAVORS, elem.get("Flavor")))

    def typedef(self, elem):
        labels, nested = [], []
        for child in elem:
            if child.tag == "Label":
                labels.append(self.vi.encode(child.get("Text")))
            elif child.tag == "TypeDesc" and child.get("TypeID") is None:
                nested.append(self.encode(child, 8))
            else:
                raise Unknown("%s in a type definition" % child.tag)
        nested_one, = nested
        return nested, u32(int(elem.get("Flag1"), 0)) + names(labels) + nested_one[2]

    def function(self, elem):
        flags, thrall = int(elem.get("FuncFlags"), 0), int(elem.get("HasThrall"), 0)
        children, child_flags, sources = [], [], []
        for child in elem:
            if child.tag != "TypeDesc":
                raise Unknown("%s in a function type" % child.tag)
            only(child, "ThrallSources")
            children.append(int(child.attrib["TypeID"], 0))
            child_flags.append(int(child.get("Flags", "0"), 0))
            sources.append([int(text, 0) + 1 for one in child for text in one.text.split()])
        kept, last = len(children), b""
        if flags & 0x8000:
            kept -= 1
            last = u2p2(children[kept])
        body = [u2p2(kept), *map(u2p2, children[:kept]), u16(flags), u16(int(elem.get("Pattern"), 0)),
                *map(u32, child_flags[:kept]), u16(thrall)]
        if thrall:
            body.extend([bytes(one) + b"\0" for one in sources[:kept]])
        if flags & 0x0800:
            body += [u32(int(elem.get("Field6", "0"), 0)), u32(int(elem.get("Field7", "0"), 0))]
        return children, b"".join(body) + last

    def refnum(self, elem):
        which = enum_value(REFNUMS, elem.get("RefType"))
        items, clients = [], []
        for child in elem:
            if len(child) or child.tag not in ("Item", "TypeDesc"):
                raise Unknown("%s in a refnum type" % child.tag)
            (items if child.tag == "Item" else clients).append(child)
        children = [int(child.attrib["TypeID"], 0) for child in clients]
        listed = u16(len(children)) + b"".join(map(u16, children))
        get, encode = elem.get, self.vi.encode
        if which == 8:  # a control
            has_item = int(get("HasItem"), 0)
            body = listed + u16(int(get("CtlFlags"), 0)) + u16(has_item)
            if has_item:
                body += ident_of(elem.attrib["ItmIdent"]) + names([encode(item.get("Text")) for item in items])
        elif which == 30:  # an object of a class
            texts = [encode(item.get("Text")) for item in items]
            body = u16(int(get("Field0"), 0))
            if int(get("MultiItem"), 0) or len(texts) > 1:
                total = sum(1 + len(text) for text in texts) + 1
                body += bytes((total,)) + b"".join(map(pstr, texts)) + b"\0"
            else:
                total = len(texts[0]) if texts else 0
                body += pstr(texts[0] if texts else b"")
            body += bytes((total + 1) % 2)
        elif items:
            raise Unknown("Item in refnum type %d" % which)
        elif which in (1, 17, 18, 25, 33):  # data log, notifier, queue, user event, FIFO
            body = listed
        elif which == 23:  # event registration
            body = u16(int(get("Field0"), 0)) + u16(len(children)) + b"".join(
                [u16(int(child.get(name), 0)) for child in clients for name in ("CField0", "CField2", "CField4", "TypeID")])
        elif which in (14, 20, 21):  # VISA, user defined
            first = int(get("FirstClient"), 0)
            body = pstr(get("Ident").encode("ascii"), 2) + u16(first)
            if first:
                body += u16(children[0] if children else 0)
            if which != 14:
                body += pstr(get("TypeName").encode("ascii"), 2)
        elif which in (0, 2, 3, 4, 5, 9, 13, 16, 19, 31, 34):  # nothing but the kind
            body = b""
        else:
            raise Unknown("refnum type %d" % which)
        return children, u16(which) + body

    def terminals(self, index):
        """The numbers, strings and paths below a flat type. LabVIEW salts the password hash with them."""
        counts = [0, 0, 0]

        def walk(children):
            for child in children:
                kind, below, _ = child if isinstance(child, tuple) else (self.kinds[child], self.children[child], None)
                if kind in (0x5E, 0x5F):
                    raise Unknown("fixed point in the password salt")
                if 0 < kind < 0x20:
                    counts[0] += 1
                elif kind == 0x30:
                    counts[1] += 1
                elif kind == 0x32:
                    counts[2] += 1
                walk(below)
        walk(self.children[index])
        return counts


TYPE_ENCODERS = {
    **dict.fromkeys((0x00, 0x20, 0x21, 0x34, 0x35, 0x53, 0x80), Types.plain),
    **dict.fromkeys(range(0x01, 0x0F), Types.numeric),
    **dict.fromkeys((0x15, 0x16, 0x17), Types.enumeration),
    **dict.fromkeys(range(0x19, 0x1F), Types.physical),
    **dict.fromkeys((0x30, 0x32, 0x33, 0x3F, 0xF2), Types.blob),
    **dict.fromkeys((0x40, 0x4F), Types.array),
    **dict.fromkeys((0x60, 0x63, 0x64), Types.sized),
    **dict.fromkeys((0x61, 0x62, 0x65, 0x83), Types.pointer),
    0x50: Types.cluster, 0x54: Types.measure, 0x70: Types.refnum,
    0xF0: Types.function, 0xF1: Types.typedef,
}


class Links:
    """A link block (LIvi, LIfp, LIbd, LIds): the files the VI refers to, for LabVIEW's loader.
    Each encoder appends to `out`, which starts at the block, because links pad by their place in it."""

    def __init__(self, vi):
        self.vi = vi

    def block(self, section, default):
        if len(section) > 1:
            raise Unknown("links")
        clients = section[0] if len(section) else ()
        out = bytearray(u16(1) + (ident_of(section[0].tag) if len(section) else default) + u32(len(clients)))
        for elem in clients:
            encoder = LINK_ENCODERS.get(elem.tag)
            if encoder is None:
                raise Unknown("link %s" % elem.tag)
            out += u16(2) + ident_of(elem.tag)
            encoder(self, elem, out)
        return bytes(out + u16(3))

    def path(self, elem):
        only(elem, "String")
        if elem.get("Ident") != "PTH0":
            raise Unknown("path %s" % elem.get("Ident"))
        texts, kind = [self.vi.text(child) for child in elem], int(elem.get("TpVal"), 0)
        size = 4 + sum(1 + len(text) for text in texts)
        if elem.get("ZeroFill") == "True" and not kind and not texts:
            size = 0
        return b"PTH0" + u32(size) + u16(kind) + u16(len(texts)) + b"".join(map(pstr, texts))

    def basic(self, elem, out, *tags):
        """What every link starts with. `tags`: the other children this kind of link may have."""
        only(elem, "LinkSaveQualName", "LinkSavePathRef", *tags)
        if len({child.tag for child in elem}) != len(elem):
            raise Unknown("link with a part twice")
        saved = elem.find("LinkSaveQualName")
        if saved is None:
            saved = ()
        else:
            only(saved, "String")
        out += bytes(-len(out) % 4) + names([self.vi.text(child) for child in saved])
        out += bytes(-len(out) % 2) + self.path(elem.find("LinkSavePathRef")) + u32(int(elem.get("LinkSaveFlag", "0"), 0))

    def typed(self, elem, out, *tags):
        self.basic(elem, out, "TypeDesc", *tags)
        out += u2p2(int(elem.find("TypeDesc").get("TypeID"), 0))
        get = elem.get
        version, a, four = int(get("VILinkLibVersion"), 0), int(get("VILinkFieldA"), 0), int(get("VILinkField4", "0"), 0)
        short = a | version << 1 | four << 6 if a <= 1 and version <= 0x1F and four <= 3 else 0xFF
        out.append(short)
        if short == 0xFF:
            out += (u32(four) + u64(version) + bytes.fromhex(get("VILinkFieldB"))[:4] + bytes.fromhex(get("VILinkFieldC"))[:4]
                    + s32(int(get("VILinkFieldD"), 0)))
        out += u32(int(get("TypedLinkFlags", "0"), 0))

    @staticmethod
    def offsets(elem, tag="LinkOffsetList"):
        """The places in the heap that use the link."""
        found = elem.find(tag)
        if found is None:
            return u32(0)
        only(found, "Offset")
        return u32(len(found)) + b"".join([u32(int(child.text, 0)) for child in found])

    @staticmethod
    def properties(elem):
        return b"".join([u16(int(elem.get("GILinkProp%d" % one), 0)) for one in (1, 2, 3, 4)]) + u32(int(elem.get("GILinkProp5"), 0))

    def vi_to_vi(self, elem, out):
        self.typed(elem, out, "StdViGUID")
        guid = elem.find("StdViGUID")
        guid = b"" if guid is None else bytes.fromhex(guid.text or "")
        if len(guid) not in (0, 36):
            raise Unknown("GUID of a link")
        out += (b"\1" if guid else b"\0") + guid

    def heap_to_vi(self, elem, out, *tags):
        self.typed(elem, out, "LinkOffsetList", "VILSPathRef", *tags)
        out += self.offsets(elem) + self.path(elem.find("VILSPathRef"))

    def subvi(self, elem, out):
        self.heap_to_vi(elem, out, "IUseStr")
        out += pstr(self.vi.text(elem.find("IUseStr")), 2)

    def static_vi(self, elem, out):
        self.typed(elem, out, "TypedLinkOffsetList")
        out += u32(int(elem.get("VILinkProp2"), 0))

    def data_space(self, elem, out, *tags):
        """lv-agent patch: a link of the data space (LIds): a typed link and the places that use it."""
        self.typed(elem, out, "LinkOffsetList", *tags)
        out += self.offsets(elem)

    def data_space_to_data_space(self, elem, out):
        self.data_space(elem, out, "DSOffsetList")
        out += self.offsets(elem, "DSOffsetList")

    def control(self, elem, out):
        self.typed(elem, out, "LinkOffsetList")
        out += self.offsets(elem) + self.properties(elem)

    def vi_to_control(self, elem, out):
        self.basic(elem, out)
        out += self.properties(elem)

    def entry(self, elem, *tags):
        """A class in the tail of a method link: its name and its path."""
        only(elem, "QualifiedName", "PathRef", *tags)
        name, path = elem.findall("QualifiedName"), elem.findall("PathRef")
        if len(name) != 1 or len(path) != 1:
            raise Unknown("class in a link")
        only(name[0], "String")
        return names([self.vi.text(child) for child in name[0]]) + self.path(path[0])

    def method(self, elem, out, *tags):
        self.basic(elem, out, "APILinkContent", "APILinkAncestors", "APILinkHierarchy", *tags)
        get = elem.get
        if get("APILinkExtra") is not None:
            raise Unknown("method link of an earlier version")
        content, ancestors, classes = [elem.find("APILink" + name) for name in ("Content", "Ancestors", "Hierarchy")]
        text = b"" if content is None else self.vi.text(content)
        out += bytes(-len(out) % 4) + u64(int(get("APILinkLibVersion"), 0))
        out += bytes([int(get("APILink" + name), 0) for name in ("IsInternal", "Bool2", "CallParentNodes")])
        out += u32(len(text)) + text
        ancestors, classes = () if ancestors is None else ancestors, () if classes is None else classes
        out += u32(len(ancestors))
        for one in ancestors:
            out += self.entry(one)
            out.append(int(one.get("Flag", "1"), 0))
        out.append(int(get("APILinkTailByte", "0"), 0))
        out += u32(len(classes))
        for one in classes:
            parents = one.findall("Parent")
            out += self.entry(one, "Parent") + u32(len(parents)) + b"".join([self.entry(parent) for parent in parents])

    def heap_to_method(self, elem, out):
        self.method(elem, out, "APILinkCacheList")
        out += bytes(-len(out) % 4) + self.offsets(elem, "APILinkCacheList")

    def library_function(self, elem, out):
        self.basic(elem, out, "LinkOffsetList", "ExtFuncLinkStr")
        out += self.offsets(elem) + pstr(self.vi.text(elem.find("ExtFuncLinkStr")), 2)
        out += bytes([int(elem.get("ExtFuncProp%d" % one), 0) for one in (3, 4, 6)])


LINK_ENCODERS = {
    "VIVI": Links.vi_to_vi, "VIPV": Links.typed, "VICC": Links.typed, "TDCC": Links.heap_to_vi, "PUPV": Links.heap_to_vi, "SVVI": Links.heap_to_vi,
    "IUVI": Links.subvi, "XCXI": Links.control, "XNXI": Links.control, "HXCI": Links.control, "VIXC": Links.vi_to_control, "VIXN": Links.vi_to_control, "NEXF": Links.library_function,
    "VILB": Links.basic, "VIPI": Links.method, "BSVR": Links.static_vi, "DSSV": Links.data_space, "DSDS": Links.data_space_to_data_space,
    **dict.fromkeys(("DyOM", "PNOM", "FPPI", "DDPI", "VRPI", "TCPI"), Links.heap_to_method),
}

_FLOAT_HEX = re.compile(r"^.*\((0x[0-9A-Fa-f]+)\)$")
_FLOAT = re.compile(r"[\+-]?[0-9.]+(?:[Ee][\+-]?[0-9]+)?|[\+-]?inf")
_STRINGS = re.compile(r"[(]([0-9A-Fx]+)[)]")
_ONE_STRING = re.compile(r'"([^"]*)"')
# Type kind: bytes, signed
_INTS = {1: (1, True), 2: (2, True), 3: (4, True), 4: (8, True), 5: (1, False), 6: (2, False), 7: (4, False),
         8: (8, False), 0x15: (1, False), 0x16: (2, False), 0x17: (4, False)}
_FLOATS = {9: ">f", 0x19: ">f", 0x0A: ">d", 0x1A: ">d"}
_COMPLEX = {0x0C: ">f", 0x1C: ">f", 0x0D: ">d", 0x1D: ">d"}


@functools.lru_cache(maxsize=None)
def native():
    """The encoder of native/heapenc.c. PyDLL, because the C code works on Python objects."""
    try:
        encode = ctypes.PyDLL(os.path.join(HERE, "native", "heapenc.dll" if os.name == "nt" else "heapenc.so")).encode
    except OSError as e:    # not built on this computer, see native/build.sh
        raise Unknown(str(e)) from None
    encode.restype = ctypes.py_object
    encode.argtypes = [ctypes.py_object] * 3
    return encode


class Heaps:
    """The two heaps, through native/heapenc.dll. The C code calls back for text outside ASCII,
    for string lists, and for values whose size depends on their type."""

    def __init__(self, vi, types, count, shift):
        self.vi, self.types, self.count, self.shift = vi, types, count, shift

    def encode(self, root):
        return native()(root, (SYSTEM, FIELD, LISTS, CLASSES, ATTRIBS), (self.vi.content, self.strings, self.value))

    def strings(self, text):
        head = _STRINGS.match(text)
        at, out = head.end(), []
        for _ in range(int(head[1], 0)):
            one = _ONE_STRING.match(text, at)
            at = one.end()
            out.append(pstr(self.vi.content(one[1]).replace(b"&#x22;", b'"')))
        if at != len(text):
            raise Unknown("string list")
        return b"".join(out)

    def value(self, heap_type, text, leaf):
        """A value in the size of its type. Integers lose the leading bytes that only repeat the sign."""
        if not 1 <= heap_type <= self.count:
            raise Unknown("value without a type")
        kind = self.types.kinds[self.types.top[self.shift + heap_type - 2]]
        if not leaf and kind in _COMPLEX:
            return b""
        if not leaf and kind in _INTS:
            size, signed = _INTS[kind]
            data = int(text, 0).to_bytes(size, "big", signed=signed)
            at = 0
            while at < size - 1 and (data[at], data[at + 1] >> 7) in ((0, 0), (0xFF, 1)):
                at += 1
            return data[at:]
        form = (_COMPLEX if leaf else _FLOATS).get(kind)
        if form is None:
            raise Unknown("value of type 0x%02X" % kind)
        found = _FLOAT_HEX.match(text)
        if not found:
            return struct.pack(form, float(_FLOAT.search(text)[0]))
        data = int(found[1], 16).to_bytes(4 if form == ">f" else 8, "big")
        if struct.pack(form, struct.unpack(form, data)[0]) != data:
            raise Unknown("not a number")
        return data


def pixels(png):
    """The palette indexes of a 32 x 32 icon PNG, one byte each. A viread.Icon holds them as they are."""
    if hasattr(png, "png"):
        return bytes(png[768:])
    if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR" or struct.unpack(">IIBBBBB", png[16:29]) != (32, 32, 8, 3, 0, 0, 0):
        raise Unknown("icon")
    at, packed = 33, b""
    while at < len(png):
        size = int.from_bytes(png[at:at + 4], "big")
        if png[at + 4:at + 8] == b"IDAT":
            packed += png[at + 8:at + 8 + size]
        at += size + 12
    raw = zlib.decompress(packed)
    if len(raw) != 32 * 33:
        raise Unknown("icon")
    out, above = [], bytes(32)
    for row in range(0, len(raw), 33):
        how, line = raw[row], bytearray(raw[row + 1:row + 33])
        if how > 4:
            raise Unknown("icon")
        if how:
            for x in range(32):
                left, corner = (line[x - 1], above[x - 1]) if x else (0, 0)
                over = above[x]
                guess = left + over - corner
                nearest = min((left, over, corner), key=lambda one: abs(guess - one))  # noqa: B023 - used at once
                line[x] = (line[x] + (left, over, (left + over) // 2, nearest)[how - 1]) & 255
        out.append(line)
        above = line
    return b"".join(out)


def icon(png, bits):
    flat = pixels(png)
    if bits == 8:
        return flat
    if max(flat) >= 1 << bits:
        raise Unknown("icon colour")
    per = 8 // bits
    return bytes([functools.reduce(lambda value, one: value << bits | one, flat[at:at + per]) for at in range(0, len(flat), per)])


def version(elem):
    get = elem.get
    major, build = int(get("Major"), 0), int(get("Build"), 0)
    if major > 99 or build > 1999:
        raise Unknown("version")
    return (major // 10 << 28 | major % 10 << 24 | (int(get("Minor"), 0) & 15) << 20 | (int(get("Bugfix"), 0) & 15) << 16
            | enum_value(STAGES, get("Stage")) << 13 | build // 1000 << 12 | build // 100 % 10 << 8 | build // 10 % 10 << 4 | build % 10)


class Vi:
    """One bundle on its way to a file."""

    def __init__(self, root, files, heaps, parsed):
        self.root, self.files, self.heaps, self.parsed = root, files, heaps, parsed
        if root.get("Encoding") != "mac_roman" or root.get("FormatVersion") != "3":
            raise Unknown("file header")
        self.done = {}  # the bytes of the blocks that another block needs

    def encode(self, text):
        """The bytes of an attribute."""
        if not self.parsed and _CONTROL.search(text):
            raise Unknown("control character")
        return text.encode("mac_roman")

    def content(self, text):
        """The bytes of the text in an element, where an XML file holds every line end as a line feed."""
        if "\r" in text and not self.parsed:
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        if not self.parsed and _CONTROL.search(text):
            raise Unknown("control character")
        return unescape(text).encode("mac_roman")

    def text(self, elem):
        return b"" if elem.text is None else self.content(elem.text)

    def file(self, elem):
        return self.files(elem.attrib["File"])

    @staticmethod
    def single(block, fmt="inline"):
        section, = block
        if section.get("Format") != fmt:
            raise Unknown("%s in format %s" % (block.tag, section.get("Format")))
        return section

    def bytes(self):
        blocks = {}
        for elem in self.root:
            if elem.tag == "SpecialOrder":
                continue
            ident = ident_of(elem.tag)
            if ident in blocks or not len(elem):
                raise Unknown("block %s" % elem.tag)
            blocks[ident] = elem
            for section in elem:
                if section.tag != "Section" or section.find("NameObject") is not None:
                    raise Unknown("section of %s" % elem.tag)
            if len({int(section.get("Index")) for section in elem}) != len(elem):
                raise Unknown("section of %s twice" % elem.tag)
        settings = self.single(blocks[b"LVSR"])
        if int(settings.find("Version").get("Major"), 0) < 20:
            raise Unknown("LabVIEW version")
        self.types = Types(self, self.single(blocks[b"VCTP"]))
        self.done[b"VCTP"] = zipped(self.types.bytes)
        self.done[b"LVSR"] = self.settings(settings)
        count = shift = 0
        if b"DTHP" in blocks:
            part, = self.single(blocks[b"DTHP"])
            count = int(part.get("Count"), 0)
            self.done[b"DTHP"] = u2p2(count)
            if count:
                shift = int(part.get("IndexShift"), 0)
                self.done[b"DTHP"] += u2p2(shift)
        heaps, diagram = Heaps(self, self.types, count, shift), b""
        for ident in (b"FPHb", b"BDHb"):
            if ident in blocks:
                data = heaps.encode(self.heaps(self.single(blocks[ident], "xml").get("File")))
                self.done[ident] = zipped(data)
                if ident == b"BDHb":
                    diagram = data[4:]
        if b"BDPW" in blocks:
            self.done[b"BDPW"] = self.password(self.single(blocks[b"BDPW"]), blocks, diagram)
        return self.container(blocks)

    def container(self, blocks):
        """The resource file: a header, the data of every section, the header again and the list of sections."""
        kind = self.root.get("Type").encode("ascii")
        if len(kind) != 4:
            raise Unknown("file type")
        names_at, section_names = {}, bytearray()
        for section in self.by_name(blocks):
            names_at[section] = len(section_names)
            section_names += pstr(self.encode(section.get("Name")))
        data, starts = bytearray(), bytearray()
        listing, offset = bytearray(u32(len(blocks) - 1)), 4 + 12 * len(blocks)
        for ident, block in blocks.items():
            listing += ident + u32(len(block) - 1) + u32(offset + len(starts))
            for section in block:
                body = self.done.get(ident)
                if body is None:
                    body = self.section(ident, section)
                starts += struct.pack(">iIIII", int(section.get("Index")), names_at.get(section, 0xFFFFFFFF), 0, len(data),
                                      int(section.get("Int5", "0"), 0))
                data += u32(len(body)) + body + bytes(-len(body) % 4)
        listing += starts
        head = b"RSRC\r\n" + u16(3) + kind + b"LBVW" + struct.pack(
            ">IIII", 32 + len(data), 52 + len(listing) + len(section_names), 32, len(data))
        return b"".join((head, data, head, struct.pack(">IIIII", 0, 0, 32, 52, 52 + len(listing)), listing, section_names))

    def by_name(self, blocks):
        """The named sections in the order in which the file keeps their names."""
        named = [(ident, section) for ident, block in blocks.items() for section in block if section.get("Name") is not None]
        special = self.root.find("SpecialOrder")
        if special is not None and len(named) > 1:
            raise Unknown("order of names")
        return [section for _, section in named]

    def section(self, ident, section):
        fmt = section.get("Format")
        if fmt == "png":
            if ident in ICON_BITS:
                return icon(self.file(section), ICON_BITS[ident])
            if ident in (b"MNGI", b"PNGI"):
                return self.file(section) + bytes(int(section.get("PaddingLength", "0"), 0))
        elif fmt == "bin" and ident in BINARY:
            return self.file(section)
        elif fmt == "bin" and ident in ZIPPED:
            return zipped(self.file(section))
        elif fmt == "inline" and ident in BLOCK_ENCODERS:
            return BLOCK_ENCODERS[ident](self, section)
        raise Unknown("%s in format %s" % (ident.decode(), fmt))

    def value(self, section):
        only(section)
        return u32(int(section.get("Value"), 0))

    def type_id(self, section):
        only(section, "TypeDesc")
        elem, = section
        return u16(int(elem.get("TypeID"), 0))

    def guids(self, section):
        only(section, "Guid")
        return b"".join([bytes.fromhex(child.text)[:16] for child in section])

    def release(self, section):
        only(section, "Version")
        elem, = section
        return (u32(version(elem)) + u16(int(elem.get("Language"), 0)) + pstr(self.encode(elem.get("Info")))
                + pstr(self.encode(elem.get("Comment"))))

    def strings(self, section):
        only(section, "String")
        return [self.string(child) for child in section]

    def string(self, elem):
        """The text of a String, which may come in lines and in hex."""
        if not elem.attrib and not len(elem):
            return self.text(elem)
        only(elem, "Chunk")
        out = []
        for part in elem if len(elem) else (elem,):
            storage, text = part.get("Storage", "text"), part.text or ""
            if storage not in ("text", "hex") or len(part) and part is not elem or storage == "text" and "&#x" in text:
                raise Unknown("string storage")
            out.append(bytes.fromhex(text) if storage == "hex" else self.content(text))
        ends = elem.get("EOLN", "")
        if len(elem) and ends not in _LINE_ENDS:
            raise Unknown("line end")
        return _LINE_ENDS.get(ends, b"").join(out)

    def long_strings(self, section):
        return b"".join([u32(len(text)) + text for text in self.strings(section)])

    def long_string(self, section):
        text, = self.strings(section)
        return u32(len(text)) + text

    def short_string(self, section):
        text, = self.strings(section)
        return pstr(text)

    def libraries(self, section):
        only(section, "Library")
        return names([self.text(child) for child in section])

    def fonts(self, section):
        only(section, "Font")
        first = int(section.get("Prop1"), 0)
        fields = ("Prop2", "Prop3", "Prop4", "Prop6", "Prop7", "Prop8") if first & 0x10000 else ("Prop2", "Prop3", "Prop4", "Prop5")
        out, texts = u32(first) + u16(int(section.get("Prop3"), 0)) + u16(len(section)), b""
        start = len(out) + len(section) * (4 + 2 * len(fields))
        for elem in section:
            only(elem, "Name")
            at = 0
            for name in elem:
                at = start + len(texts)
                texts += pstr(self.text(name))
            out += u32(at) + b"".join([u16(int(elem.get(name), 0)) for name in fields])
        return out + texts

    def printing(self, section):
        only(section, *PRINTING, "Margins", "Field90")
        part = {child.tag: child for child in section}
        if len(part) != len(section):
            raise Unknown("print settings with a part twice")
        first, second = [b"".join([u32(int(part[tag].get(name), 0)) for name in fields]) for tag, fields in PRINTING.items()]
        margins = [float(part["Margins"].get(side)) for side in ("Top", "Left", "Bottom", "Right")]
        rest = part["Field90"].text if "Field90" in part else None
        return first + struct.pack(">4f", *margins) + second + bytes.fromhex(rest or "")

    def links(self, section, default):
        return Links(self).block(section, default)

    def settings(self, section):
        """LVSR: the settings of the VI, as LabVIEW 15 and later keep them."""
        at = {child.tag: child for child in section}
        if len(at) != len(section):
            raise Unknown("LVSR with a part twice")
        only(section, "Version", "Library", "Execution", "Execution2", "ButtonsHidden", "Instrument", "FrontPanel",
             "Flags0C", "Flags12", "Unknown", "Field90")
        library, run, state, panel, rest = at["Library"], at["Execution"], at["Instrument"], at["FrontPanel"], at["Unknown"].attrib
        flags = bitfields(run, VI_EXEC_FLAGS) & ~0x2000 | (0x2000 if int(library.get("Protected"), 0) else 0)

        def num(name, default=None):
            return int(rest.get(name, default), 0)
        parts = (
            struct.pack(">IIIIHHHHIIHHiIII", version(at["Version"]), flags, bitfields(at["Execution2"], VI_FLAGS2),
                        bitfields(at["Flags0C"], VI_FLAGS0C), num("Flags10"), bitfields(at["Flags12"], VI_FLAGS12),
                        bitfields(at["ButtonsHidden"], VI_BTN_HIDE_FLAGS), bitfields(panel, VI_FP_FLAGS),
                        bitfields(state, VI_IN_ST_FLAGS), int(run.get("State"), 0), int(run.get("Priority"), 0),
                        enum_value(VI_TYPES, state.get("Type")), int(run.get("PrefExecSyst"), 0),
                        num("Field28"), num("Field2C"), num("Field30")),
            bytes.fromhex(state.get("Signature")),
            struct.pack(">IIHH", num("AlignGridFP"), num("AlignGridBD"), num("Field4C"), int(panel.get("CtrlIndStyle"), 0)),
            bytes.fromhex(rest["Field50Hash"]), bytes.fromhex(library.attrib["PasswordHash"]),
            u32(num("Field70")), s32(num("Field74")), bytes.fromhex(rest["Field78Hash"]),
            bytes((num("InlineStg", "0"), 0, 0, 0)), u32(num("Field8C", "0")),
            self.file(at["Field90"]) if "Field90" in at else b"")
        if any(len(parts[one]) != 16 for one in (1, 3, 4, 7)) or library.get("Password") is not None:
            raise Unknown("LVSR hash")
        return b"".join(parts)

    def password(self, section, blocks, diagram):
        """BDPW: the password hash, and two hashes that bind it to the settings and to the diagram."""
        only(section, "Password")
        elem, = section
        text = elem.get("Text")
        first = bytes.fromhex(elem.attrib["Hash"]) if text is None else md5(self.encode(text)).digest()
        salt = elem.get("SaltFlatTypeID")
        salt = bytes.fromhex(elem.attrib["SaltData"]) if salt is None else struct.pack("<III", *self.types.terminals(int(salt, 0)))
        owners = b":".join([self.text(child) for child in self.single(blocks[b"LIBN"])]) if b"LIBN" in blocks else b""
        second = md5(first + owners + self.done[b"LVSR"] + salt).digest()
        return first + second + md5(second + md5(diagram).digest()).digest()


STAGES = {"unknown": 0, "development": 1, "alpha": 2, "beta": 3, "release": 4}
ICON_BITS = {b"ICON": 1, b"icl4": 4, b"icl8": 8}
BINARY = {b"FPEx", b"BDEx", b"HIST", b"VPDP", b"VITS", b"PICC", b"DSIM", b"HLPW", b"HLPU", b"HBIN", b"HBUF", b"BKMK", b"VINS",
          # lv-agent patch: the compiled code that a VI keeps, carried along as viread gives it. Plain coded blocks here,
          # zlib coded ones in ZIPPED: the coding of LabVIEW 2026, the only version that lv writes.
          b"GCPR", b"CPMp", b"BFAL", b"SCSR", b"DLDR", b"FPTD", b"NUID", b"SUID", b"BNID", b"CNST", b"LPIN"}
ZIPPED = {b"TM80", b"DFDS", b"VICD", b"GCDI"}
BLOCK_ENCODERS = {
    **dict.fromkeys((b"MUID", b"FPSE", b"BDSE", b"CCST"), Vi.value),
    **dict.fromkeys((b"CONP", b"CPC2"), Vi.type_id),
    b"LIvi": functools.partial(Vi.links, default=b"LVIN"), b"LIfp": functools.partial(Vi.links, default=b"FPHP"),
    b"LIbd": functools.partial(Vi.links, default=b"BDHP"), b"LIds": functools.partial(Vi.links, default=b"VIDS"),
    b"RTSG": Vi.guids, b"vers": Vi.release, b"STRG": Vi.long_strings, b"HLPT": Vi.long_string,
    b"TITL": Vi.short_string, b"LIBN": Vi.libraries, b"FTAB": Vi.fonts, b"PRT ": Vi.printing,
}


def pack(root, files, heaps, parsed=True):
    """The bytes of the VI with the main XML `root`. `files(name)` gives the bytes of a sidecar file,
    `heaps(name)` the root element of a heap XML. `parsed`: the trees come from files, not from memory."""
    try:
        return Vi(root, files, heaps, parsed).bytes()
    except (LookupError, TypeError, ValueError, AttributeError, OverflowError, struct.error, zlib.error, OSError) as problem:
        raise Unknown(repr(problem)) from problem


def write_tables(path):
    """Writes lvpack_tables.py from the enums and lists of pylabview."""
    from pylabview import LVdatatype, LVdatatyperef, LVheap, LVinstrument
    heap, field, multi = LVheap, LVheap.OBJ_FIELD_TAGS, LVheap.OBJ_MULTI_DIM_TAGS
    # The numbers of heapenc.c, in the order in which LVheap.createObjectNode asks
    kinds = ((1, heap.NODE_RECT_TAGS_LIST), (2, heap.NODE_POINT_TAGS_LIST), (3, heap.NODE_STDINT_AUTOLEN_TAGS_LIST),
             (4, heap.NODE_STRING_TAGS_LIST), (5, heap.NODE_TYPEID_TAGS_LIST), (6, heap.NODE_BOOL_TAGS_LIST),
             (7, heap.NODE_DATAFILL_TAGS_LIST), (8, (heap.SL_SYSTEM_TAGS.SL__arrayElement,)), (9, (field.OF__buf,)),
             (10, (field.OF__activePlot,)), (11, heap.NODE_DTFILLEAF_TAGS_LIST))
    parents = ((1, heap.NODE_STRING_ARRAY_TAGS_LIST), (2, heap.NODE_STDINT_AUTOLEN_ARRAY_TAGS_LIST),
               (4, (field.OF__baseListboxItemStrings,)), (8, (multi.OF__multiDimArrayElems,)),
               (16, (multi.OF__multiDimArraySizes,)), (32, (field.OF__ddo,)), (64, heap.NODE_DATAFILL_TAGS_LIST),
               (128, (field.OF__typeDesc,)))

    def tags(members, cut):
        return {name[cut:]: tag.value << 16 | sum(bit for bit, tagged in parents if tag in tagged) << 8
                | next((kind for kind, tagged in kinds if tag in tagged), 0) for name, tag in members.__members__.items()}

    def flags(members):
        return {name: ((one.value & -one.value).bit_length() - 1, one.value) for name, one in members.__members__.items()}

    def values(members):
        return {name.lower(): one.value for name, one in members.__members__.items()}
    lists = list(dict.fromkeys(heap.CLASS_EN_TO_TAG_LIST_MAPPING.values()))
    classes = {}
    for members, cut in ((heap.SL_MULTI_DIM_CLASS_TAGS, 0), (heap.SL_CLASS_TAGS, len("SL__"))):
        for name, one in members.__members__.items():
            own = heap.CLASS_EN_TO_TAG_LIST_MAPPING.get(one)
            classes[name[cut:]] = (one.value << 8 | (0x80 if one is heap.SL_CLASS_TAGS.SL__multiLabel else 0)
                                   | (lists.index(own) + 1 if own else 0))
    attribs = {name[4:]: one.value for name, one in heap.SL_SYSTEM_ATTRIB_TAGS.__members__.items()}
    tables = {
        "SYSTEM": tags(heap.SL_SYSTEM_TAGS, 0), "FIELD": tags(field, 4), "LISTS": tuple(tags(one, 4) for one in lists),
        "CLASSES": classes, "ATTRIBS": attribs | {"ScopeInfo": 1 << 30, "Format": (1 << 30) + 1},
        **{name: flags(getattr(LVinstrument, name)) for name in (
            "VI_EXEC_FLAGS", "VI_FLAGS2", "VI_BTN_HIDE_FLAGS", "VI_IN_ST_FLAGS", "VI_FP_FLAGS", "VI_FLAGS0C", "VI_FLAGS12")},
        "VI_TYPES": values(LVinstrument.VI_TYPE), "TYPEDESC_FLAGS": flags(LVdatatype.TYPEDESC_FLAGS),
        "TYPES": values(LVdatatype.TD_FULL_TYPE), "FLAVORS": values(LVdatatype.MEASURE_DATA_FLAVOR),
        "REFNUMS": values(LVdatatyperef.REFNUM_TYPE),
    }
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Written by lvpack.py --tables from pylabview. Do not edit.\n")
        for name, value in tables.items():
            f.write("%s = %r\n" % (name, value))


if __name__ == "__main__" and sys.argv[1:] == ["--tables"]:
    write_tables(os.path.join(HERE, "lvpack_tables.py"))
    sys.exit()

from lvpack_tables import (  # noqa: E402 - the lines above write it
    ATTRIBS,
    CLASSES,
    FIELD,
    FLAVORS,
    LISTS,
    REFNUMS,
    SYSTEM,
    TYPEDESC_FLAGS,
    TYPES,
    VI_BTN_HIDE_FLAGS,
    VI_EXEC_FLAGS,
    VI_FLAGS0C,
    VI_FLAGS2,
    VI_FLAGS12,
    VI_FP_FLAGS,
    VI_IN_ST_FLAGS,
    VI_TYPES,
)
