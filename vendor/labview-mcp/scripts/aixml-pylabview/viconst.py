"""New values for constants of a VI, put straight into its bytes.

The slow way to change a constant decodes the whole VI to XML, edits the tree and encodes it all again. A constant's
value is one item of the diagram heap (BDHb), and an item there holds no sizes of what is around it, so it can be
swapped for another. set_values() does that: the DLL finds the item (viread.consts), this module writes the new bytes,
the heap's length, the coded section, the password hash that covers the diagram (BDPW) and the list of sections. Every
other section keeps its bytes. Like lvheap.pack, it drops the compiled code (VICD), which no longer matches.
"""
import struct
import zlib
from _md5 import md5

import viread


def _blocks(data):
    """The resource file as (type, header fields, [(ident, [[index, name at, int3, int5, body], ...])], names), or None
    when it is not the plain layout that lvpack writes."""
    if len(data) < 32 or data[:8] != b"RSRC\r\n\0\3" or data[12:16] != b"LBVW":
        return None
    at, info_size, data_at, data_size = struct.unpack_from(">IIII", data, 16)
    if data_at != 32 or at != 32 + data_size or at + info_size > len(data) or data[at:at + 32] != data[:32]:
        return None
    if data[at + 32:at + 48] != struct.pack(">IIII", 0, 0, 32, 52):
        return None
    listing, names_at = at + 52, at + struct.unpack_from(">I", data, at + 48)[0]
    count, = struct.unpack_from(">I", data, listing)
    blocks, starts = [], listing + 4 + 12 * (count + 1)
    for i in range(count + 1):
        ident, n, _ = struct.unpack_from(">4sII", data, listing + 4 + 12 * i)
        sections = []
        for _ in range(n + 1):
            index, name_at, int3, offset, int5 = struct.unpack_from(">iIIII", data, starts)
            starts += 20
            size, = struct.unpack_from(">I", data, 32 + offset)
            if offset + 4 + size > data_size:
                return None
            sections.append([index, name_at, int3, int5, data[36 + offset:36 + offset + size]])
        blocks.append((ident, sections))
    return data[8:12], blocks, data[names_at:at + info_size]


def _container(kind, blocks, names):
    """The bytes of a resource file, laid out as lvpack.Vi.container lays them out."""
    body, starts = bytearray(), bytearray()
    listing, offset = bytearray(struct.pack(">I", len(blocks) - 1)), 4 + 12 * len(blocks)
    for ident, sections in blocks:
        listing += ident + struct.pack(">II", len(sections) - 1, offset + len(starts))
        for index, name_at, int3, int5, data in sections:
            starts += struct.pack(">iIIII", index, name_at, int3, len(body), int5)
            body += struct.pack(">I", len(data)) + data + bytes(-len(data) % 4)
    listing += starts
    head = b"RSRC\r\n\0\3" + kind + b"LBVW" + struct.pack(">IIII", 32 + len(body), 52 + len(listing) + len(names), 32,
                                                          len(body))
    return b"".join((head, body, head, struct.pack(">IIIII", 0, 0, 32, 52, 52 + len(listing)), listing, names))


def _item(cmd, attrs, value):
    """A heap item with the command bits and attributes of an old one and new content, as heapenc writes plain bytes."""
    n = len(value)
    if n <= 4:
        return bytes((n << 5 | cmd[0] & 0x1F, cmd[1])) + attrs + value
    size = bytes((n,)) if n < 0xFE else b"\xff" + struct.pack(">H", n) if n < 0xFFFF else b"\xfe" + struct.pack(">I", n)
    return bytes((6 << 5 | cmd[0] & 0x1F, cmd[1])) + attrs + size + value


def _content(heap, c):
    """The bytes that a constant's ConstValue item holds."""
    size = heap[c.item] >> 5
    if size in (0, 7):
        return b""
    if size <= 4:
        return heap[c.head:c.end]
    first = heap[c.head]
    return heap[c.head + (1 if first < 254 else 3 if first == 255 else 5):c.end]


def set_values(data, values):
    """(the bytes of the VI `data` with new ConstValue bytes, the bytes they replace), both {uid: bytes}, where a uid is
    that of the bDConstDCO or of its ddo, as lvtext shows a constant. No padding after the resource file. None when any
    uid does not name exactly one constant with a value, or the file is not laid out as expected: then the caller takes
    the slow way."""
    file = _blocks(data)
    if file is None:
        return None
    kind, blocks, names = file
    by_ident = {ident: sections for ident, sections in blocks}
    diagram, password = by_ident.get(b"BDHb"), by_ident.get(b"BDPW")
    if diagram is None or len(diagram) != 1 or (password is not None and (len(password) != 1 or len(password[0][4]) != 48)):
        return None
    coded = diagram[0][4]
    try:
        heap = zlib.decompress(coded[4:])
    except zlib.error:
        return None
    if len(heap) != struct.unpack_from(">I", coded)[0]:
        return None
    if password is not None:
        second, third = password[0][4][16:32], password[0][4][32:]
        if md5(second + md5(heap[4:]).digest()).digest() != third:
            return None
    found = viread.consts(heap)
    if found is None:
        return None
    by_uid = {}
    for c in found:
        for uid in {c.dco_uid, c.ddo_uid} - {-1}:
            by_uid.setdefault(uid, []).append(c)
    edits = []
    for uid, value in values.items():
        hit = by_uid.get(uid, [])
        if len(hit) != 1 or hit[0].twice or hit[0].item is None:
            return None
        edits.append((hit[0], value))
    if len({c.item for c, _ in edits}) != len(edits):
        return None
    old = {uid: _content(heap, c) for uid, (c, _) in zip(values, edits)}
    parts, pos = [], 0
    for c, value in sorted(edits, key=lambda e: e[0].item):
        parts += (heap[pos:c.item], _item(heap[c.item:c.item + 2], heap[c.item + 2:c.head], value))
        pos = c.end
    parts.append(heap[pos:])
    rest = b"".join(parts)[4:]
    heap = struct.pack(">I", len(rest)) + rest
    diagram[0][4] = struct.pack(">I", len(heap)) + zlib.compress(heap)
    if password is not None:
        hashes = password[0][4]
        password[0][4] = hashes[:32] + md5(hashes[16:32] + md5(heap[4:]).digest()).digest()
    return _container(kind, [b for b in blocks if b[0] != b"VICD"], names), old
