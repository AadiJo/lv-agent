"""The native reader of VIs, native/viread.dll: the bytes of a VI -> the files that `pylabview -x` writes for it, in memory.

read() is all that lvheap needs. The DLL answers with the same bytes as pylabview or not at all: it gives up on a VI that
has anything it does not know, and then pylabview has to read that VI.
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
    """The DLL, or None where Windows refuses to load it."""
    try:
        dll = ctypes.PyDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), "native", "viread.dll"))
    except OSError:
        return None
    dll.viread.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.POINTER(ctypes.c_size_t)]
    dll.viread.restype = ctypes.c_void_p
    dll.viread_free.argtypes = [ctypes.c_void_p]
    dll.viread_free.restype = None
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


def why():
    """Why the last read() gave None."""
    dll = _dll()
    return dll.viread_reason().decode("latin-1") if dll else "Windows does not load viread.dll"
