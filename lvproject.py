"""Where VIs are: in the project around a file, in LabVIEW's own libraries, in git. No LabVIEW here."""
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import zlib
from collections.abc import Iterable, Iterator
from pathlib import Path

import lvfile
import lvtext
from lvfile import CACHE, HERE, Fail, beside, is_working_copy
from lvtext import Compact

LABVIEW = Path(r"C:\Program Files\National Instruments")
ADDONS = Path(r"C:\Program Files\NI\LVAddons")


def win(path: str) -> Path:
    """A Windows path from what a shell hands over, /mnt/c/... from WSL included."""
    m = re.match(r"/(?:mnt/)?([a-zA-Z])(/.*)?$", path)
    return Path(f"{m[1]}:{m[2] or '/'}" if m else path).absolute()


def root(folder: Path) -> Path:
    """The project that the folder belongs to: the nearest folder with a .lvproj, itself or above it, else itself."""
    return next((d for d in (folder, *folder.parents) if any(d.glob("*.lvproj"))), folder)


def files_in(folder: Path, *kinds: str) -> list[Path]:
    """The user's files with one of these endings, in this folder and below it."""
    found = []
    for at, folders, names in os.walk(folder):
        if ".git" in folders:
            folders.remove(".git")
        found += [f for n in names if n.lower().endswith(kinds) and not is_working_copy(f := Path(at, n))]
    return sorted(found)


def callers(vi: Path) -> list[Path]:
    """VIs of the project that name this one in their link table. A name has its length before it there: without that,
    Next.vi would be a caller of t.vi."""
    name = vi.name.encode("mbcs", "replace")
    name = bytes([len(name)]) + name
    return [f for f in files_in(root(vi.parent), ".vi") if f != vi and name in f.read_bytes()]


def _type_text(ctl: Path) -> Compact:
    """A type definition as text: the type that its users get."""
    kind = lvfile.read_type(ctl)
    return Compact(f'<Typedef _name="{lvtext.attr(ctl.name)}" type="{lvtext.attr(kind)}"/>\n')


def text(p: Path) -> Compact:
    """What an agent reads of a file: a VI as compact AIXML, a .ctl as the type it defines."""
    return _type_text(p) if p.suffix.lower() == ".ctl" else lvtext.to_compact(lvfile.read(p), p)


def texts(files: Iterable[Path]) -> dict[Path, str]:
    """path -> its text, "" for a file that cannot be read. Texts are kept per project until the file changes; a first
    pass over a large project reads in several processes."""
    files = list(files)
    if not files:
        return {}
    at = root(Path(os.path.commonpath([f.parent for f in files])))
    # a VI's text holds the types of the typedefs it uses, and its form is the engine's
    stamp = hashlib.sha1(repr(sorted((str(f), f.stat().st_size, f.stat().st_mtime_ns)
                                     for f in [*files_in(at, ".ctl"), HERE / "lvtext.py", lvfile.ENGINE / "vi2aixml.py"])).encode()).hexdigest()
    store = CACHE / "texts" / (hashlib.sha1(os.path.normcase(str(at)).encode()).hexdigest()[:16] + ".z")
    kept = {}
    with contextlib.suppress(Exception):
        kept = json.loads(zlib.decompress(store.read_bytes()))
        kept = kept["texts"] if kept["stamp"] == stamp else {}
    key = lambda f: f"{f.stat().st_size} {f.stat().st_mtime_ns}"
    todo = [f for f in files if kept.get(str(f), [None])[0] != key(f)]
    if todo:
        got = {}
        if len(todo) < 24:
            for f in todo:
                with contextlib.suppress(Fail):
                    got[str(f)] = text(f)
        else:
            with tempfile.TemporaryDirectory() as tmp:
                n = min(16, max(1, (os.cpu_count() or 4) - 2), len(todo) // 8)
                jobs = []
                for i in range(n):
                    lst, out = Path(tmp) / f"{i}.txt", Path(tmp) / f"{i}.json"
                    lst.write_text("\n".join(map(str, todo[i::n])), encoding="utf8")
                    jobs.append((out, subprocess.Popen([sys.executable, str(HERE / "lv.py"), "_texts", str(lst), str(out)],
                                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)))
                for out, job in jobs:
                    job.wait()
                    with contextlib.suppress(Exception):
                        got |= json.loads(out.read_text(encoding="utf8"))
        for f in todo:
            kept[str(f)] = [key(f), got.get(str(f), "")]
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_bytes(zlib.compress(json.dumps({"stamp": stamp, "texts": kept}).encode(), 1))
    return {f: kept[str(f)][1] for f in files}


def read_list(names: Path, out: Path) -> None:
    """What one process of texts() does: read the files that `names` lists into `out`."""
    got = {}
    for f in names.read_text(encoding="utf8").splitlines():
        with contextlib.suppress(Exception):
            got[f] = text(Path(f))
    out.write_text(json.dumps(got), encoding="utf8")


def library() -> list[str]:
    """The path of every .vi that a block diagram can call by name: vi.lib, instr.lib and the add-ons, .llb members included."""
    roots = [d for lv in LABVIEW.glob("LabVIEW 20*") for d in (lv / "vi.lib", lv / "instr.lib")] + list(ADDONS.glob("*/*/vi.lib"))
    stamp = str([(str(r), r.stat().st_mtime) for r in roots if r.exists()])
    index = CACHE / "vis.json"
    if index.exists():
        d = json.loads(index.read_text(encoding="utf8"))
        if d["stamp"] == stamp:
            return d["vis"]
    import resolve
    vis = []
    for r in roots:
        for dp, _, files in os.walk(r):
            for f in files:
                full = os.path.join(dp, f)
                if f.lower().endswith((".vi", ".vim")):
                    vis.append(full)
                elif f.lower().endswith(".llb"):
                    with contextlib.suppress(Exception):
                        vis += [os.path.join(full, m) for m in resolve.llb_members(full) if m.lower().endswith(".vi")]
    CACHE.mkdir(parents=True, exist_ok=True)
    index.write_text(json.dumps({"stamp": stamp, "vis": vis}), encoding="utf8")
    return vis


def pane(path: str) -> str:
    """A subVI's terminals as the Call element that uses it."""
    import resolve
    if (real := path if os.path.exists(path) else resolve.materialize(path)) is None:
        raise Fail(f"{path} does not exist")
    real = Path(real)
    doc = lvtext.parse(lvfile.read(real))
    on = lambda tag: [e for e in doc.iter(tag) if e.get("conIdx")]
    one = lambda e: f"{e.get('_name')} ({(e.get('type') or '')[:70]}{', required' if e.get('connection') == 'required' else ''})"
    return f"    in:  {'; '.join(map(one, on('Control'))) or '-'}\n    out: {'; '.join(map(one, on('Indicator'))) or '-'}"


def revision(name: str) -> tuple[str | None, str]:
    """REV:X.vi in its two parts, REV is None for a plain path (C:/X.vi too)."""
    m = re.fullmatch(r"(?:(.{2,}?):)?((?:[A-Za-z]:)?[^:]+)", name)
    if not m:
        raise Fail(f"{name} is not a file")
    return m[1], m[2]


@contextlib.contextmanager
def versions(*names: str) -> Iterator[list[Path]]:
    """The files behind X.vi or REV:X.vi (a commit, a branch, or :1: :2: :3: in a merge conflict). A git version is
    put next to the real file, so that its relative paths hold, and removed again."""
    made, out = [], []
    try:
        for n in names:
            rev, path = revision(n)
            if rev is None:
                v = win(path)
                if not v.exists():
                    raise Fail(f"{v} does not exist")
                out.append(v)
                continue
            path = win(path)
            home = next(d for d in path.parents if d.exists())
            got = subprocess.run(["git", "-C", str(home), "cat-file", "--filters", f"{rev}:./{path.relative_to(home).as_posix()}"], capture_output=True)
            if got.returncode:
                raise Fail(f"{n}: {got.stderr.decode(errors='replace').strip()}")
            made.append(beside(home / path.name, f"git{len(made)}").with_suffix(path.suffix))
            made[-1].write_bytes(got.stdout)
            out.append(made[-1])
        yield out
    finally:
        for f in made:
            f.unlink(missing_ok=True)
