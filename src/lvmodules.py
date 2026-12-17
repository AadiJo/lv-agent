"""The compiled form of all modules that lv has used, kept in one file. Python otherwise searches for and opens 80 files
for a command, and Windows scans each one: that took longer than the work of most commands.

A module is taken from the pack only while its source file has the size and write time that were noted with it. Any other
module is loaded the usual way, and is in the pack from the next command on."""
import marshal
import os
import sys
from _frozen_importlib_external import ExtensionFileLoader, SourceFileLoader, spec_from_file_location
from _thread import RLock
from nt import stat  # not os.stat: lvkept puts another in its place
from types import ModuleType

# These run at their first use and not where they are imported, most commands do without most of them. Not for a module
# that does something to others when it is loaded.
LATE = frozenset(("ast", "hashlib", "html", "inspect", "json", "lvdiagram", "lvheap", "lvlayout", "lvskip", "lvwire", "pickle", "shutil",
                  "subprocess", "tempfile", "traceback", "viread", "win32com.client.gencache", "winerror", "wire_route", "xml.etree.ElementTree"))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))     # with the engine in vendor/

type Entry = tuple[str, int, int, bytes | None, bool]   # source, size, write time, code (None: a dll), is it a package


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

    def __init__(self, name: str, source: str, code: bytes) -> None:
        super().__init__(name, source)
        self.code, self.turn, self.running = code, RLock(), False

    def get_code(self, fullname):
        return marshal.loads(self.code)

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
        try:
            with open(file, "rb") as f:
                made_by, entries = marshal.loads(f.read())
            if made_by == (sys.version, ROOT):
                self.entries = entries
        except (OSError, ValueError, EOFError, TypeError):
            pass    # there is none yet, or it is broken

    def find_spec(self, name, path=None, target=None):
        if entry := self.entries.get(name):
            source, size, written, code, package = entry
            try:
                s = stat(source)
            except OSError:
                s = None
            if s and (s.st_size, s.st_mtime_ns) == (size, written):
                if code is None:
                    return spec_from_file_location(name, source, loader=ExtensionFileLoader(name, source))
                return spec_from_file_location(name, source, loader=_Packed(name, source, code),
                                               submodule_search_locations=[os.path.dirname(source)] if package else None)
        self.new = True
        return None

    def keep(self) -> None:
        """Write the pack again when this command used a module that was not in it."""
        if not self.new:
            return
        new = {}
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
            entry = (spec.origin, s.st_size, s.st_mtime_ns, code, spec.submodule_search_locations is not None)
            if self.entries.get(name) != entry:
                new[name] = entry
        if new:
            part = f"{self.file}.{os.getpid()}"
            try:
                os.makedirs(os.path.dirname(self.file), exist_ok=True)
                with open(part, "wb") as f:
                    f.write(marshal.dumps(((sys.version, ROOT), self.entries | new)))
                os.replace(part, self.file)
            except OSError:     # another command is reading it: the next one tries again
                pass
