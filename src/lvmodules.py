"""The compiled form of all modules that lv has used, kept in one file. Python otherwise searches for and opens 80 files
for a command, and Windows scans each one: that took longer than the work of most commands.

A module is taken from the pack only while its source file has the size and write time that were noted with it. Any other
module is loaded the usual way, and is in the pack from the next command on.

The file is a list of the modules, then their code one after the other. A command reads the list and the code of the
modules that it uses, and not the 8 MB of all the others."""
import marshal
import os
import sys
from _frozen_importlib_external import ExtensionFileLoader, SourceFileLoader, spec_from_file_location
from _thread import RLock, allocate_lock
from io import FileIO
from types import ModuleType

try:    # not os.stat: lvkept puts another in its place
    from nt import stat     # pyright: ignore
except ImportError:
    from posix import stat  # pyright: ignore

# These run at their first use and not where they are imported, most commands do without most of them. Not for a module
# that does something to others when it is loaded.
LATE = frozenset(("ast", "hashlib", "html", "inspect", "json", "lvdiagram", "lvheap", "lvlayout", "lvskip", "lvwire", "pickle", "shutil",
                  "subprocess", "tempfile", "traceback", "viread", "win32com.client.gencache", "winerror", "wire_route", "xml.etree.ElementTree"))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))     # with the engine in vendor/

type Entry = tuple[str, int, int, int, int, bool]   # source, size, write time, where its code is, how long (-1: a dll), is it a package
FORM = 2    # of the file


class _Late(ModuleType):
    """A module that runs when something in it is first asked for. importlib.util.LazyLoader does the same, but its
    modules run as soon as a second file imports them."""

    def __getattribute__(self, name):
        spec = object.__getattribute__(self, "__spec__")
        if name == "__spec__":  # each import asks for that
            return spec
        loader = spec.loader
        with loader.turn:
            if not loader.running and object.__getattribute__(self, "__class__") is _Late:
                loader.running = True
                held = object.__getattribute__(self, "__dict__")
                put = {k: v for k, v in held.items() if not k.startswith("__")}  # what others have set in it
                exec(loader.get_code(spec.name), held)
                held.update(put)
                object.__setattr__(self, "__class__", ModuleType)
        return object.__getattribute__(self, name)


class _Packed(SourceFileLoader):
    """Takes the code of a module from the pack."""

    def __init__(self, name: str, source: str, pack: "Pack", at: int, length: int) -> None:
        super().__init__(name, source)
        self.pack, self.at, self.length, self.turn, self.running = pack, at, length, RLock(), False

    def get_code(self, fullname):
        return marshal.loads(self.pack.code(self.at, self.length))

    def exec_module(self, module):
        if self.name in LATE:
            module.__class__ = _Late
        else:
            super().exec_module(module)


class Pack:
    """Put on sys.meta_path, it answers each import before Python searches for the module."""

    def __init__(self, file: str) -> None:
        self.file, self.new = file, False
        self.entries: dict[str, Entry] = {}
        self.codes: FileIO | bytes | None = None    # the open file or, see hold(), its bytes
        self.start, self.turn = 0, allocate_lock()  # where the code starts
        try:
            f = open(file, "rb", buffering=0)   # stays open: nobody can put another in its place while this one is read
        except OSError:
            return  # there is none yet
        try:
            length = int.from_bytes(f.read(4), "little")
            made_by, entries = marshal.loads(f.read(length) if length < 1 << 24 else b"")
            if made_by == (sys.version, ROOT, FORM):
                self.entries, self.codes, self.start = entries, f, 4 + length
        except (OSError, ValueError, EOFError, TypeError):
            pass    # it is broken, or of an older form
        if not self.codes:
            f.close()

    def code(self, at: int, length: int) -> bytes:
        """The code of one module. Two threads may import at the same time."""
        with self.turn:
            if isinstance(self.codes, bytes):
                return self.codes[self.start + at:self.start + at + length]
            assert self.codes is not None   # a pack has entries only while its file is open
            self.codes.seek(self.start + at)
            return self.codes.read(length)

    def hold(self) -> None:
        """Read all of the file and close it. For a process that lives on: while the file is open, no other process can
        write it again."""
        with self.turn:
            if self.codes and not isinstance(self.codes, bytes):
                self.codes.seek(0)
                data = self.codes.read()
                self.codes.close()
                self.codes = data

    def find_spec(self, name, path=None, target=None):
        if entry := self.entries.get(name):
            source, size, written, at, length, package = entry
            try:
                s = stat(source)
            except OSError:
                s = None
            if s and (s.st_size, s.st_mtime_ns) == (size, written):
                if length < 0:
                    return spec_from_file_location(name, source, loader=ExtensionFileLoader(name, source))
                return spec_from_file_location(name, source, loader=_Packed(name, source, self, at, length),
                                               submodule_search_locations=[os.path.dirname(source)] if package else None)
        self.new = True
        return None

    def keep(self) -> None:
        """Write the pack again when this command used a module that was not in it."""
        if not self.new:
            return
        new: dict[str, tuple[str, int, int, bytes | None, bool]] = {}   # as an Entry, but with the code itself
        for name, module in list(sys.modules.items()):
            spec = getattr(module, "__spec__", None)
            loader = getattr(spec, "loader", None)
            if not spec or spec.name != name or isinstance(loader, _Packed) or not os.path.normcase(spec.origin or "").startswith(os.path.normcase(ROOT)):
                continue
            try:
                s = stat(spec.origin)
                if type(loader) is SourceFileLoader:
                    code = marshal.dumps(loader.get_code(name))
                elif type(loader) is ExtensionFileLoader:
                    code = None
                else:
                    continue
            except (OSError, ImportError, ValueError):
                continue
            new[name] = (spec.origin, s.st_size, s.st_mtime_ns, code, spec.submodule_search_locations is not None)
        if new:
            for name, (source, size, written, at, length, package) in self.entries.items():
                if name not in new:
                    new[name] = (source, size, written, None if length < 0 else self.code(at, length), package)
            entries: dict[str, Entry] = {}
            at = 0
            for name, (source, size, written, code, package) in new.items():
                entries[name] = (source, size, written, at, -1 if code is None else len(code), package)
                at += len(code or b"")
            index = marshal.dumps(((sys.version, ROOT, FORM), entries))
            part = f"{self.file}.{os.getpid()}"
            self.hold()     # it is replaced, and what it holds may still be imported
            try:
                os.makedirs(os.path.dirname(self.file), exist_ok=True)
                with open(part, "wb") as f:
                    f.write(len(index).to_bytes(4, "little") + index + b"".join(e[3] or b"" for e in new.values()))
                os.replace(part, self.file)
                self.new = False
            except OSError:     # another command is reading it: the next one tries again
                try:
                    os.unlink(part)
                except OSError:
                    pass
