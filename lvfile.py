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


def _engine(module: str, argv: list[str]) -> tuple[int, str, str]:
    """Run the vendored script's main(argv). Returns (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = __import__(module).main(argv)
        except SystemExit as e:
            code = worker._exit_code(e)
        except Exception as e:  # a construct the engine trips over, worth one line and not a traceback
            import traceback  # slow to load, seldom needed
            at = traceback.extract_tb(e.__traceback__)[-1]
            print(f"{type(e).__name__}: {e} ({Path(at.filename).name}:{at.lineno})", file=err)
            code = 1
    return code or 0, out.getvalue(), err.getvalue()


def read(vi: Path) -> Full:
    """The text of the VI."""
    if not vi.is_file():
        raise Fail(f"no such file: {vi}")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "o.xml"
        code, so, se = _engine("vi2aixml", [str(vi), str(out)])
        if code or not (out.exists() or so):
            raise Fail(f"cannot read {vi.name}: {(se or so).strip()[-600:]}")
        return Full(out.read_text(encoding="utf8") if out.exists() else so)


def read_type(ctl: Path) -> str:
    """The type that a type definition gives its users, as AIXML writes it."""
    import vi2aixml
    if not ctl.is_file():
        raise Fail(f"no such file: {ctl}")
    tree, _, why = vi2aixml._ctl_typedef(str(ctl))
    if tree is None or not (kind := vi2aixml.aixml_type(tree)):
        raise Fail(f"cannot read {ctl.name}: {why or 'it is a custom control and no type definition, it gives its users no type'}")
    return kind


def compose(text: Full, vi: Path, keep=None) -> tuple[str, list[str]]:
    """Build the VI from its text. `keep` is the lvkeep.Keep that puts an old layout back, see lvkeep.compose.
    Returns (how it was laid out, what the composer had to leave out)."""
    import aixml2vi
    aixml2vi.Composer.keep = keep
    aixml2vi.Composer.reserved = {int(u) for u in re.findall(r'\buid="(\d+)"', text)}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.xml"
            src.write_text(text, encoding="utf8")
            code, so, se = _engine("aixml2vi", [str(src), str(vi)])
    finally:
        aixml2vi.Composer.keep = None
    if code or not vi.exists():
        lines = [l for l in se.splitlines() if l.strip()]
        why = [l for l in lines if "UNSUPPORTED" in l] or lines[-4:] or ["unknown reason"]
        raise Fail("cannot compose: " + "\n".join(why))
    new_size(vi)
    kept = [l.split(": ", 1)[1] for l in so.splitlines() if l.startswith("layout: ")]
    return ", ".join(kept) or "auto layout", [l for l in so.splitlines() if re.search(r"not composed|skipped comment|left off|no free spot", l)]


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
        self._vi, self._main = vi, main
        self._trees: dict[str, ET.ElementTree] = {}

    def _root(self, part: str) -> ET.Element:
        if part not in self._trees:
            self._trees[part] = ET.parse(self._main[:-4] + part)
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
        """Where the sections lie that are files of their own."""
        return Path(self._main).parent

    def reader(self):
        """The engine's reader of this VI, a vi2aixml.Reader. Its trees are its own and are for reading only: it rewrites
        the types, and pylabview cannot write those back."""
        import vi2aixml
        return vi2aixml.Reader(self._main, vi_path=str(self._vi))

    def last_uid(self) -> int:
        """The highest uid on the diagram and the panel. New objects count on from there."""
        return max(int(u) for part in ("_BDHb.xml", "_FPHb.xml")
                   for u in re.findall(r'\buid="(\d+)"', Path(self._main[:-4] + part).read_text(encoding="utf8", errors="replace")))

    def save(self, to: Path | None = None) -> None:
        """Put the VI together again, with the trees as they are now, in its own place or as another file. When pylabview
        cannot do that it raises CannotRepack and leaves the file there as it was."""
        to = to or self._vi
        for part, tree in self._trees.items():
            tree.write(self._main[:-4] + part, encoding="utf-8", xml_declaration=True)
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
            main = lvheap.extract(str(vi), tmp)
        except RuntimeError as e:
            raise Fail(f"cannot read {vi.name}: {str(e)[-600:]}") from None
        yield Parts(vi, main)
