"""Where VIs are: in the project around a file, in LabVIEW's own libraries, in git. No LabVIEW here."""
import contextlib
import functools
import hashlib
import json
import marshal
import os
import re
import subprocess
import sys
import threading
import zlib
from collections.abc import Iterable, Iterator
from pathlib import Path

import lvfile
import lvkept
import lvskip
import lvtext
from lvfile import CACHE, SRC, Fail, beside, is_working_copy
from lvtext import Compact

LABVIEW = Path(r"C:\Program Files\National Instruments")
ADDONS = Path(r"C:\Program Files\NI\LVAddons")
# the folders of LabVIEW and of an add-on that VIs are called from. Not templates and examples: those are copied
LIBRARY = re.compile(rf"({re.escape(str(LABVIEW))}\\[^\\]+|{re.escape(str(ADDONS))}\\[^\\]+\\[^\\]+(\\win_\d+)?)"
                     r"\\(vi\.lib|user\.lib|instr\.lib|resource|project|applibs|targets|menus)\\", re.I)


def win(path: str) -> Path:
    """A Windows path from what a shell hands over, /mnt/c/... from WSL included."""
    m = re.match(r"/(?:mnt/)?([a-zA-Z])(/.*)?$", path)
    return Path(f"{m[1]}:{m[2] or '/'}" if m else path).absolute()


def root(folder: Path) -> Path:
    """The project that the folder belongs to: the nearest folder with a .lvproj, itself or above it, else itself."""
    return next((d for d in (folder, *folder.parents) if any(d.glob("*.lvproj"))), folder)


def repo(folder: Path) -> Path | None:
    """The top of the git worktree or clone that the folder is in. A submodule is part of the one around it."""
    for d in (folder, *folder.parents):
        git = d / ".git"
        if git.is_file():
            text = git.read_text(encoding="utf8", errors="replace")
            if text.rfind("/modules/") <= text.rfind("/worktrees/"):
                return d
        elif git.exists():
            return d
    return None


def _real(path: str | Path) -> Path:
    """The one path of what can be reached by several: a junction, a subst drive, the prefix for long paths."""
    return Path(os.path.realpath(re.sub(r"^\\\\\?\\(UNC\\)?", lambda m: "\\\\" if m[1] else "", str(path))))


def _first_commits(top: Path) -> set[str] | None:
    """What all clones and worktrees of a repository have in common. None when git cannot tell."""
    git = lambda *a: subprocess.run(["git", "-C", str(top), *a], capture_output=True, text=True).stdout.split()
    with contextlib.suppress(OSError):
        if git("rev-parse", "--is-shallow-repository") == ["false"]:
            return set(git("rev-list", "--max-parents=0", "HEAD")) or None
    return None


def stand_in(loaded: Iterable[tuple[str, str]], folder: Path) -> str | None:
    """Of the VIs in LabVIEW's memory, (qualified name, path), one that it can take for a VI of the tree around `folder`: the
    git worktree or clone, else the project. LabVIEW goes by the qualified name, so that is a VI from elsewhere
      - with the name of a file anywhere in this tree, in a library or class that is there too, or
      - from another worktree or clone of the same repository, also when this tree no longer has such a file.
    Without git the files beside the tree count too, at the place where the other copy has its own."""
    folder = _real(folder)
    git = repo(folder)
    home = git or root(folder)
    cache = os.path.normcase(CACHE) + os.sep
    its_repo, real = functools.cache(repo), functools.cache(_real)
    has = functools.cache(lambda at: at.is_relative_to(home) and its_repo(at) == git)  # is this folder in our tree?
    ours: dict[str, list[Path]] = {}  # file name -> the files of this tree

    @functools.cache
    def is_copy(top: Path) -> bool:
        here, there = _first_commits(home), _first_commits(top)
        return here is None or there is None or bool(here & there)

    for name, path in loaded:
        if LIBRARY.match(path) or os.path.normcase(path).startswith(cache):
            continue
        at, file = os.path.split(path)  # few folders, many files
        p = (_real(path) if os.path.islink(path) else real(at) / file) if path else None
        if p and has(p.parent):
            continue
        for f in files_in(home, ".vi", ".vim", ".vit", ".ctl", ".ctt", ".lvlib", ".lvclass", ".xctl", ".lvlibp", ".llb") if not ours else ():
            ours.setdefault(f.name.lower(), []).append(f)
            if f.suffix.lower() == ".llb":
                import resolve
                for member in resolve.llb_members(str(f)):
                    ours.setdefault(member.lower(), []).append(f / member)
        # what a packed library holds, and the data of a class, are no files. An instance of a .vim has a number at the end
        names = re.sub(r"(\.lvlibp|\.lvclass(?=:[^:]*\.ctl$)|:\d+$).*", lambda m: "" if m[1][0] == ":" else m[1], name.lower()).split(":")
        if all(n in ours for n in names) and (not p or any(f not in (p, *p.parents) for f in ours[names[-1]])):
            return path or name
        if not p:
            continue
        if git and (top := its_repo(p.parent)) and is_copy(top):
            return path
        beside_us = (d.joinpath(*p.parts[i:]) for d in home.parents for i in range(1, len(p.parts)))
        if not git and any(f.exists() and not f.samefile(p) for f in beside_us):
            return path
    return None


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
    name = vi.name.encode(lvfile.ANSI, "replace")
    name = bytes([len(name)]) + name
    return [f for f in files_in(root(vi.parent), ".vi") if f != vi and name in f.read_bytes()]


def _type_text(ctl: Path) -> Compact:
    """A type definition as text: the type that its users get."""
    kind = lvfile.read_type(ctl)
    return Compact(f'<Typedef _name="{lvtext.attr(ctl.name)}" type="{lvtext.attr(kind)}"/>\n')


def text(p: Path) -> Compact:
    """What an agent reads of a file: a VI as compact AIXML, a .ctl as the type it defines."""
    return _type_text(p) if p.suffix.lower() == ".ctl" else lvtext.to_compact(lvfile.read(p), p)


type State = tuple[int, int]        # of a file: size and write time


def _state(file: str | Path) -> State:
    s = os.stat(file)
    return s.st_size, s.st_mtime_ns


def _load(store: Path, stamp: tuple) -> dict:
    """What _save kept there, nothing when that was under another stamp."""
    with contextlib.suppress(OSError, ValueError, EOFError, TypeError, zlib.error):
        made_by, kept = marshal.loads(zlib.decompress(store.read_bytes()))
        if made_by == stamp:
            return kept
    return {}


def _save(store: Path, stamp: tuple, kept: dict) -> None:
    store.parent.mkdir(parents=True, exist_ok=True)
    part = store.with_suffix(f".{os.getpid()}")
    part.write_bytes(zlib.compress(marshal.dumps((stamp, kept)), 1))
    try:
        part.replace(store)
    except OSError:                 # another grep has it open
        part.unlink()


def texts(files: Iterable[Path], pattern: re.Pattern[str]) -> dict[Path, str]:
    """path -> its text, for each file whose text can hold a match, "" for one that cannot be read. Texts are kept per
    project until the file changes, and so is what lvskip saw in the files."""
    states = {f: _state(f) for f in files}
    if not states:
        return {}
    at = root(Path(os.path.commonpath([f.parent for f in states])))
    store = CACHE / "texts" / (hashlib.sha1(os.path.normcase(str(at)).encode()).hexdigest()[:16] + ".z")
    # a VI's text holds the types of the typedefs it uses, and its form is the engine's
    own = lvkept.own(),
    stamp = *own, [(str(f), _state(f)) for f in files_in(at, ".ctl")]
    kept: dict[str, tuple[State, str]] = _load(store, stamp)
    todo = [f for f, state in states.items() if kept.get(str(f), (None,))[0] != state]
    if todo:
        import resolve
        with _Helpers() as helpers:
            seen_store = store.with_suffix(".seen")
            seen: dict[str, tuple[State, tuple]] = _load(seen_store, own)     # marshal knows no Seen, only its fields
            new, unread = False, tuple(lvskip.Seen(False))

            def looks(files: Iterable[str], panel_only: bool) -> dict[str, lvskip.Seen]:
                nonlocal new
                now = {f: _state(f) for f in files}
                left = [f for f, state in now.items() if f not in seen or seen[f][0] != state or seen[f][1][2] is None and not panel_only]
                new |= bool(left)
                parts = [(panel_only, left[i:i + 64]) for i in range(0, len(left), 64)]
                for (_, part), found in zip(parts, helpers.do("look", parts, 3), strict=True):
                    seen.update((f, (now[f], s)) for f, s in zip(part, found or [unread] * len(part), strict=True))
                return {f: lvskip.Seen(*seen[f][1]) for f in now}

            possible = lvskip.possible(map(str, todo), pattern, resolve.Resolver().roots, looks)
            todo = sorted((f for f in todo if str(f) in possible), key=lambda f: states[f], reverse=True)    # large ones first
            if new:
                _save(seen_store, own, seen)
            got = helpers.do("text", [str(f) for f in todo], 2)
        if todo:
            kept |= {str(f): (states[f], t or "") for f, t in zip(todo, got, strict=True)}
            _save(store, stamp, kept)
    return {f: kept[str(f)][1] for f, state in states.items() if kept.get(str(f), (None,))[0] == state}


def _do(task: str, job):
    """One job of _Helpers: the text of a file, "" when it cannot be read, or what lvskip sees in some files."""
    if task == "look":
        panel_only, files = job
        return [tuple(lvskip.look(f, panel_only)) for f in files]
    try:
        return str(text(Path(job)))
    except Exception:
        return ""


class _Helpers:
    """Processes that do jobs for texts(). They start when there is enough to do, and end with the `with` block."""

    def __init__(self):
        self._idle: list[subprocess.Popen[bytes]] = []

    def __enter__(self) -> "_Helpers":
        return self

    def __exit__(self, *_) -> None:
        for p in self._idle:
            p.kill()                                # it waits for a job. To let each one end by itself takes 0.5 s
        for p in self._idle:
            p.communicate()

    def do(self, task: str, jobs: list, few: int) -> list:
        """The answer to each job, None when it ended its process. A `few` jobs are done right here when no process is
        there yet."""
        if not jobs or len(jobs) <= few and not self._idle:
            return [_do(task, job) for job in jobs]
        answers: list = [None] * len(jobs)
        left = list(reversed([*enumerate(jobs)]))

        def feed() -> None:
            worker = None
            while True:
                try:
                    i, job = left.pop()
                except IndexError:
                    break
                if not worker:
                    try:
                        worker = self._idle.pop()
                    except IndexError:
                        worker = subprocess.Popen([sys.executable, str(SRC / "lv.py"), "_help"], stdin=subprocess.PIPE,
                                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                assert worker.stdin and worker.stdout
                marshal.dump((task, job), worker.stdin)
                worker.stdin.flush()
                try:
                    answers[i] = marshal.load(worker.stdout)
                except EOFError:                    # the next job gets another process
                    worker.communicate()
                    worker = None
            if worker:
                self._idle.append(worker)

        threads = [threading.Thread(target=feed) for _ in range(min(16, max(1, (os.cpu_count() or 4) - 2), len(jobs)))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return answers


def serve() -> None:
    """What a process of _Helpers does: a job from stdin, its answer to stdout, until there are no more."""
    out = sys.stdout.buffer
    with open(os.devnull, "w") as sys.stdout, contextlib.suppress(EOFError):
        while True:
            marshal.dump(_do(*marshal.load(sys.stdin.buffer)), out)
            out.flush()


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


def on_disk(path: str) -> Path:
    """A file that holds the VI: itself, or a copy of it out of its .llb."""
    import resolve
    if (real := path if os.path.exists(path) else resolve.materialize(path)) is None:
        raise Fail(f"{path} does not exist")
    return Path(real)


def named(name: str, near: Path) -> Path:
    """The VI that somebody means by a path, seen from the folder `near`, or by a name alone: one of the project around
    that folder, else one of LabVIEW's libraries."""
    if (at := near / name).is_file():
        return at
    same = lambda f: os.path.basename(f).lower() == name.lower()
    if hit := next(filter(same, files_in(root(near), ".vi", ".vim")), None) or next(filter(same, library()), None):
        return on_disk(str(hit))
    raise Fail(f"no VI {name} in the project or in LabVIEW's libraries. lv find NAME looks for one.")


def pane(path: str) -> str:
    """A subVI's terminals as the Call element that uses it."""
    doc = lvtext.parse(lvfile.read(on_disk(path)))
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
