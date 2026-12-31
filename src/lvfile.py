"""One VI file: read it as text, compose it from text, or take it apart and put it back together. No LabVIEW here.

This is the only door to the vendored labview-mcp engine and pylabview. What has to be right about every file that lv
writes is done here: no half-written file is ever seen, the compiled code of before the edit goes out, and the size
changes so that LabVIEW does not run the old code from its cache.

    with opened(vi) as f:
        f.diagram.find(...).text = ...
        f.save()
"""
import contextlib
import io
import os
import re
import shutil
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path

SRC = Path(__file__).resolve().parent          # lv's modules
ROOT = SRC.parent                               # the repository
VENDOR = ROOT / "vendor" / "labview-mcp"
ENGINE = VENDOR / "scripts" / "aixml-pylabview"
CACHE = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "lv-agent"

ANSI = "mbcs" if sys.platform == "win32" else "cp1252"     # how LabVIEW writes text; elsewhere the engine writes what it would on Windows

sys.path[:0] = [str(ENGINE), str(VENDOR / "scripts")]
os.environ.setdefault("LABVIEWMCP_TARGET_BITNESS", "64")
os.environ.setdefault("LABVIEWMCP_CACHE_DIR", str(CACHE))
import lvheap  # noqa: E402
import worker  # noqa: E402

from lvtext import Full  # noqa: E402

lvheap.run_pylabview = worker._inproc_pylabview  # no second python per VI, whoever extracts one


class Fail(Exception):
    """A message for the agent, printed without a traceback."""


class NoAnswer(Exception):
    """LabVIEW waits for the user, so the command ends. No Fail: what goes on after one would only wait again."""


class CannotRepack(Fail):
    """pylabview cannot put together every VI that it can take apart."""


class Unsupported(Fail):
    """The text asks for something that the composer cannot make, however it is laid out."""


def _tripped(e: Exception) -> str:
    """One line and not a traceback about a construct that the engine trips over."""
    import traceback  # slow to load, seldom needed
    at = traceback.extract_tb(e.__traceback__)[-1]
    return f"{type(e).__name__}: {str(e)[:600]} ({Path(at.filename).name}:{at.lineno})"


def read(vi: Path, data: bytes | None = None) -> Full:
    """The text of the VI. `data` is what the file holds, or what it is going to hold: the file is not read then."""
    if data is None and not vi.is_file():
        raise Fail(f"no such file: {vi}")
    text, said = "", io.StringIO()
    with lvheap.in_memory(), contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        try:
            import vi2aixml
            text, _ = vi2aixml.text_of([str(vi)], None if data is None else lvheap.taken(data, vi.name))
        except SystemExit as e:
            print(e.code if isinstance(e.code, str) else "", file=said)
        except Exception as e:
            print(_tripped(e), file=said)
    if not text:
        raise Fail(f"cannot read {vi.name}: {said.getvalue().strip()[-600:]}")
    return Full(text + "\n")


def read_type(ctl: Path) -> str:
    """The type that a type definition gives its users, as AIXML writes it."""
    import vi2aixml
    if not ctl.is_file():
        raise Fail(f"no such file: {ctl}")
    with lvheap.in_memory():
        tree, _, why = vi2aixml._ctl_typedef(str(ctl))
    if tree is None or not (kind := vi2aixml.aixml_type(tree)):
        raise Fail(f"cannot read {ctl.name}: {why or 'it is a custom control and no type definition, it gives its users no type'}")
    return kind


def compose(text: Full, vi: Path, keep=None, icon: Path | None = None) -> tuple[str, list[str]]:
    """Build the VI from its text. `keep` is the lvkeep.Keep that puts an old layout back, see lvkeep.compose.
    `icon` is a 32x32 picture for a VI that is new.
    Returns (how it was laid out, what the composer had to leave out). Raises Unsupported when the text is at fault."""
    import aixml2vi
    try:
        with lvheap.in_memory(), contextlib.redirect_stderr(io.StringIO()):
            report = aixml2vi.build(text.encode("utf8"), str(vi), keep=keep, icon=icon and str(icon), reserved=frozenset(int(u) for u in re.findall(r'\buid="(\d+)"', text)))
    except aixml2vi.Unsupported as e:
        raise Unsupported(f"cannot compose: UNSUPPORTED: {e}") from None
    except Exception as e:
        raise Fail(f"cannot compose: {_tripped(e)}") from e
    new_size(vi)
    kept = [l.removeprefix("layout: ") for l in report if l.startswith("layout: ")]
    return ", ".join(kept) or "auto layout", [l for l in report if re.search(r"not composed|skipped comment|left off|no free spot", l)]


def new_size(vi: Path) -> None:
    """Pad the file so that its size differs from every version written in the last 100 s. LabVIEW's compiled object
    cache knows a VI by path, size and date, and takes dates within about 10 s as equal: without this an edited VI
    of the same size runs its old code. LabVIEW ignores the bytes after the resource file's end.
    What this module writes has it. A file that LabVIEW saved or that was copied needs it before LabVIEW loads it."""
    with vi.open("ab") as f:
        f.write(_padding(f.tell()))


def padded(data: bytes) -> bytes:
    """The bytes of a VI with what new_size() puts after them."""
    return data + _padding(len(data))


def _padding(size: int) -> bytes:
    """What new_size() puts after a file of this size."""
    return bytes((int(time.time() * 10) - size) % 1024)


def beside(vi: Path, what: str) -> Path:
    """The name of a working copy of the VI. It lies next to the VI, so that LabVIEW finds its subVIs the same way."""
    return vi.with_name(f"{vi.stem}.lv-{what}.vi")


def unused(vi: Path, what: str) -> Path:
    """A name as beside() gives, that no file has: whatever lies there is not ours to replace or delete. Nor has one a
    name that starts with it, as the working copies of that copy will."""
    there = [f.name.lower() for f in vi.parent.iterdir()] if vi.parent.is_dir() else []
    n, to = 1, beside(vi, what)
    while any(f.startswith(f"{to.stem}.".lower()) for f in there):
        n += 1
        to = beside(vi, f"{what}-{n}")
    return to


def is_working_copy(f: Path) -> bool:
    """Is this one of our own files, that a search through the user's code passes over?"""
    return ".lv-" in f.name


@contextlib.contextmanager
def working_copy(vi: Path, what: str) -> Iterator[Path]:
    """A copy of the VI to load in LabVIEW or to change, gone at the end. Session.release() first, if LabVIEW had it."""
    to = unused(vi, what)
    try:
        shutil.copyfile(vi, to)
        new_size(to)
        yield to
    finally:
        drop(to)


def drop(f: Path) -> None:
    """Delete a working copy. A LabVIEW that just died holds on to it for a moment; that must not hide why it died."""
    for _ in range(25):
        try:
            return f.unlink(missing_ok=True)
        except PermissionError:
            time.sleep(0.2)


class Parts:
    """A VI taken apart, see opened(). Change the trees in place, then save()."""

    def __init__(self, vi: Path, main: lvheap.Taken):
        self._vi, self._main, self._name = vi, main, Path(main).name[:-4]
        self._trees: dict[str, ET.Element] = {}               # file name -> the tree that somebody may have changed

    def _file(self, part: str) -> bytes:
        return self._main.files[self._name + part]

    def _root(self, part: str) -> ET.Element:
        name = self._name + part
        if name not in self._trees:
            self._trees[name] = ET.fromstring(self._main.files[name])
        return self._trees[name]

    @property
    def diagram(self) -> ET.Element:
        """The heap of the block diagram."""
        return self._root("_BDHb.xml")

    @property
    def panel(self) -> ET.Element:
        """The heap of the front panel."""
        return self._root("_FPHb.xml")

    @property
    def main(self) -> ET.Element:
        """Every other section: link tables, settings, types."""
        return self._root(".xml")

    def section(self, name: str) -> bytes | None:
        """A section that is a file of its own, by the name that the main tree gives it in File=. An icon comes as the
        engine's reader made it, which the engine's writer takes too."""
        return self._main.files.get(name)

    def reader(self):
        """The engine's reader of this VI, a vi2aixml.Reader. Its trees are its own and are for reading only: it rewrites
        the types, and pylabview cannot write those back."""
        import vi2aixml
        with lvheap.in_memory():
            return vi2aixml.Reader(self._main, vi_path=str(self._vi))

    def last_uid(self) -> int:
        """The highest uid on the diagram and the panel. New objects count on from there."""
        return max(int(u) for part in ("_BDHb.xml", "_FPHb.xml")
                   for u in re.findall(rb'\buid="(\d+)"', self._file(part)))

    def packed(self) -> bytes:
        """The bytes of the VI with the trees as they are now, see save(). Raises CannotRepack."""
        try:
            data = lvheap.pack(self._main, self._trees)
        except RuntimeError as e:
            raise CannotRepack(f"cannot write {self._vi.name}: {str(e)[-600:]}") from None
        return padded(data)

    def save(self, to: Path | None = None) -> None:
        """Put the VI together again, with the trees as they are now, in its own place or as another file. When pylabview
        cannot do that it raises CannotRepack and leaves the file there as it was."""
        to = to or self._vi
        data = self.packed()
        new = to.with_name(to.name + ".part~")
        try:
            new.write_bytes(data)
            os.replace(new, to)
        finally:
            new.unlink(missing_ok=True)


def taken(vi: Path, data: bytes | None = None) -> Parts:
    """A VI or a .ctl taken apart, from its file or from the bytes that a file of this name would hold."""
    try:
        return Parts(vi, lvheap.extract(str(vi)) if data is None else lvheap.taken(data, vi.name))
    except (RuntimeError, OSError) as e:
        raise Fail(f"cannot read {vi.name}: {str(e)[-600:]}") from None


@contextlib.contextmanager
def opened(vi: Path) -> Iterator[Parts]:
    """Take a VI or a .ctl apart for as long as the `with` lasts."""
    yield taken(vi)
