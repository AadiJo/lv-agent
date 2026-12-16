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

HERE = Path(__file__).resolve().parent
VENDOR = HERE / "vendor" / "labview-mcp"
ENGINE = VENDOR / "scripts" / "aixml-pylabview"
CACHE = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "lv-agent"

sys.path[:0] = [str(ENGINE), str(VENDOR / "scripts")]
os.environ.setdefault("LABVIEWMCP_TARGET_BITNESS", "64")
os.environ.setdefault("LABVIEWMCP_CACHE_DIR", str(CACHE))
import lvheap  # noqa: E402
import worker  # noqa: E402

from lvtext import Full  # noqa: E402

lvheap.run_pylabview = worker._inproc_pylabview  # no second python per VI, whoever extracts one


class Fail(Exception):
    """A message for the agent, printed without a traceback."""


class CannotRepack(Fail):
    """pylabview cannot put together every VI that it can take apart."""


class Unsupported(Fail):
    """The text asks for something that the composer cannot make, however it is laid out."""


def _tripped(e: Exception) -> str:
    """One line and not a traceback about a construct that the engine trips over."""
    import traceback  # slow to load, seldom needed
    at = traceback.extract_tb(e.__traceback__)[-1]
    return f"{type(e).__name__}: {str(e)[:600]} ({Path(at.filename).name}:{at.lineno})"


def read(vi: Path) -> Full:
    """The text of the VI."""
    if not vi.is_file():
        raise Fail(f"no such file: {vi}")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "o.xml"
        so, se = io.StringIO(), io.StringIO()
        with lvheap.in_memory(), contextlib.redirect_stdout(so), contextlib.redirect_stderr(se):
            try:
                import vi2aixml
                code = vi2aixml.main([str(vi), str(out)])
            except SystemExit as e:
                code = worker._exit_code(e)
            except Exception as e:
                code = 1
                print(_tripped(e), file=se)
        if code or not (out.exists() or so.getvalue()):
            raise Fail(f"cannot read {vi.name}: {(se.getvalue() or so.getvalue()).strip()[-600:]}")
        return Full(out.read_text(encoding="utf8") if out.exists() else so.getvalue())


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


def compose(text: Full, vi: Path, keep=None) -> tuple[str, list[str]]:
    """Build the VI from its text. `keep` is the lvkeep.Keep that puts an old layout back, see lvkeep.compose.
    Returns (how it was laid out, what the composer had to leave out). Raises Unsupported when the text is at fault."""
    import aixml2vi
    try:
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(io.StringIO()):
            src = Path(tmp) / "in.xml"
            src.write_text(text, encoding="utf8")
            report = aixml2vi.build(str(src), str(vi), keep=keep, reserved=frozenset(int(u) for u in re.findall(r'\buid="(\d+)"', text)))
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
        f.write(bytes((int(time.time() * 10) - f.tell()) % 1024))


def beside(vi: Path, what: str) -> Path:
    """The name of a working copy of the VI. It lies next to the VI, so that LabVIEW finds its subVIs the same way."""
    return vi.with_name(f"{vi.stem}.lv-{what}.vi")


def is_working_copy(f: Path) -> bool:
    """Is this one of our own files, that a search through the user's code passes over?"""
    return ".lv-" in f.name


@contextlib.contextmanager
def working_copy(vi: Path, what: str) -> Iterator[Path]:
    """A copy of the VI to load in LabVIEW or to change, gone at the end. Session.release() first, if LabVIEW had it."""
    to = beside(vi, what)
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

    def __init__(self, vi: Path, main: str):
        self._vi, self._main, self._name = vi, main, Path(main).name[:-4]
        self._trees: dict[str, ET.ElementTree] = {}
        self._written = False

    def _file(self, part: str) -> bytes:
        return lvheap.bundle_file(self._main, self._name + part)

    def _root(self, part: str) -> ET.Element:
        if part not in self._trees:
            self._trees[part] = ET.ElementTree(ET.fromstring(self._file(part)))
        return self._trees[part].getroot()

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

    @property
    def folder(self) -> Path:
        """Where the sections lie that are files of their own. They go there at the first use."""
        if isinstance(self._main, lvheap.Taken) and not self._written:
            self._main.write()
            self._written = True
        return Path(self._main).parent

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

    def save(self, to: Path | None = None) -> None:
        """Put the VI together again, with the trees as they are now, in its own place or as another file. When pylabview
        cannot do that it raises CannotRepack and leaves the file there as it was."""
        to = to or self._vi
        folder = self.folder
        for part, tree in self._trees.items():
            tree.write(folder / (self._name + part), encoding="utf-8", xml_declaration=True)
        new = to.with_name(to.name + ".part~")
        try:
            lvheap.rebuild(self._main, str(new))
            new_size(new)
            os.replace(new, to)
        except RuntimeError as e:
            raise CannotRepack(f"cannot write {to.name}: {str(e)[-600:]}") from None
        finally:
            new.unlink(missing_ok=True)


@contextlib.contextmanager
def opened(vi: Path) -> Iterator[Parts]:
    """Take a VI or a .ctl apart for as long as the `with` lasts."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            with lvheap.in_memory():
                main = lvheap.extract(str(vi), tmp)
        except RuntimeError as e:
            raise Fail(f"cannot read {vi.name}: {str(e)[-600:]}") from None
        yield Parts(vi, main)
