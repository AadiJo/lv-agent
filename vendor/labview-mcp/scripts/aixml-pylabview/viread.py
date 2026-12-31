"""The native reader of VIs, native/viread.dll: the bytes of a VI -> the files that `pylabview -x` writes for it, in memory.

read() is all that lvheap needs. The DLL answers with the same bytes as pylabview or not at all: it gives up on a VI that
has anything it does not know, and then pylabview has to read that VI. One exception: the compiled code that a VI keeps
(TM80, DFDS, VICD, GCDI and the plain coded blocks beside them, viread_blocks.h) comes out as a raw section of the
decoded bytes, where pylabview parses some of it. Nothing reads it, and lvpack writes it back as it was.
"""
import ctypes
import functools
import io
import os
import struct


class Icon(bytes):
    """A 32x32 icon as the DLL gives it: 256 colours as r, g, b, then a byte for each pixel."""

    def png(self):
        """The PNG file that pylabview makes of it, with the same library. Only made when somebody wants the file."""
        from PIL import Image
        image = Image.frombytes("P", (32, 32), self[768:])
        image.putpalette(self[:768], "RGB")
        out = io.BytesIO()
        image.save(out, "PNG")
        return out.getvalue()


@functools.lru_cache(None)
def _dll():
    """The DLL, or None where the system refuses to load it. On Linux it is there once native/build.sh has built it."""
    try:
        dll = ctypes.PyDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), "native", "viread.dll" if os.name == "nt" else "viread.so"))
    except OSError:
        return None
    dll.viread.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.POINTER(ctypes.c_size_t)]
    dll.viread.restype = ctypes.c_void_p
    dll.viread_free.argtypes = [ctypes.c_void_p]
    dll.viread_free.restype = None
    dll.viread_consts.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_size_t)]
    dll.viread_consts.restype = ctypes.c_void_p
    dll.viread_reason.argtypes = []
    dll.viread_reason.restype = ctypes.c_char_p
    return dll


def read(data, base):
    """{file name: its bytes or an Icon} for a VI with these bytes and this name without extension, the main XML last.
    None when pylabview has to read it, why() then says the reason."""
    dll = _dll()
    if dll is None or len(data) >= 1 << 31:
        return None
    size = ctypes.c_size_t()
    try:
        at = dll.viread(data, len(data), base.encode(), ctypes.byref(size))
    except UnicodeEncodeError:
        return None
    if not at:
        return None
    try:
        records = ctypes.string_at(at, size.value)
    finally:
        dll.viread_free(at)
    files, pos = {}, 0
    while pos < len(records):
        kind, name_size, data_size = struct.unpack_from("<3I", records, pos)
        start = pos + 12 + name_size
        pos = start + data_size
        files[records[start - name_size:start].decode()] = Icon(records[start:pos]) if kind else records[start:pos]
    return files


class Const:
    """A bDConstDCO of a diagram heap: its uid and its ddo's (-1: none), and where its ConstValue item starts (None:
    it has none), where that item's size and content start, and where it ends. twice: it has two such items."""
    __slots__ = ("dco_uid", "ddo_uid", "item", "head", "end", "twice")

    def __init__(self, dco_uid, ddo_uid, item, head, end, twice):
        self.dco_uid, self.ddo_uid, self.head, self.end, self.twice = dco_uid, ddo_uid, head, end, twice
        self.item = None if item == 0xFFFFFFFF else item


def consts(heap):
    """The constants of the bytes of a BDHb heap as the section holds them inflated, or None when the DLL cannot walk
    them, why() then says the reason."""
    dll = _dll()
    if dll is None or len(heap) >= 1 << 31:
        return None
    size = ctypes.c_size_t()
    at = dll.viread_consts(heap, len(heap), ctypes.byref(size))
    if not at:
        return None
    try:
        records = ctypes.string_at(at, size.value)
    finally:
        dll.viread_free(at)
    return [Const(*one) for one in struct.iter_unpack("<iiIIII", records)]


def why():
    """Why the last read() gave None."""
    dll = _dll()
    return dll.viread_reason().decode("latin-1") if dll else "the system does not load native/viread"
