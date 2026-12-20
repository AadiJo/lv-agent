"""Answers of `lv read` and `lv find` that are kept until a file they came from changes. A repeat prints the kept answer
and loads neither the commands nor the engine.

Which files an answer came from is not listed by hand: while the command runs, each file and folder that it opens, lists
or asks about is noted with the state it had before. An answer is good while all of them, and lv's own files, are in
that state.

Only modules that cost nothing to load are imported at the top."""
import marshal
import os
import sys
import zlib

SRC = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SRC)
VENDOR = os.path.join(ROOT, "vendor", "labview-mcp")
ENGINE = os.path.join(VENDOR, "scripts", "aixml-pylabview")
# the code and the tables that an answer is made with
OWN = (ROOT, SRC, os.path.join(ROOT, "examples"), os.path.join(VENDOR, "docs"), ENGINE, os.path.join(ENGINE, "parts"),
       os.path.join(VENDOR, "tools", "pylabview", "runtime", "app", "pylabview"))
MOST = 400      # answers kept

type State = tuple[int, int] | bool     # (size, write time), or only whether it is there
_stat, _isdir = os.stat, os.path.isdir  # _watch puts others in their place


def _state(path: str) -> State:
    """A file that changes has another state. So has a folder, when a file in it is added, deleted or renamed."""
    try:
        s = _stat(path)
    except (OSError, ValueError):
        return False
    return s.st_size, s.st_mtime_ns


def _same(path: str, state: State) -> bool:
    return _isdir(path) if state is True else _state(path) == state


_own: int | None = None


def own() -> int:
    """A number that changes with lv's own code and tables. Worked out once in a process, which runs one command; lvwarm
    makes sure that it still holds when its command comes."""
    global _own
    if _own is None:
        _own = _files_of_own()
    return _own


def _files_of_own() -> int:
    files = []
    for folder in OWN:
        try:
            with os.scandir(folder) as entries:
                files += [(f.path, s.st_size, s.st_mtime_ns) for f in entries if f.is_file() for s in (f.stat(),)]
        except OSError:
            files.append(folder)
    return zlib.crc32(marshal.dumps(files, 2))


def _watch(cache: str) -> dict[str, State]:
    """Note from now on, for the rest of this process, each path that is used, with its state before that. Not noted: what
    own() covers, lv's cache, which only holds what was made from other files, and temporary folders made from now on."""
    seen: dict[str, State] = {}
    leave = [os.path.normcase(p) for p in (os.path.join(ROOT, "lv"), os.path.join(ROOT, "__pycache__"), *OWN[1:], VENDOR, cache)]

    def note(path: object, there: bool = False) -> None:
        """`there`: the question is only whether it is there, what is in a folder does not matter."""
        if isinstance(path, (str, bytes, os.PathLike)):
            p = os.path.abspath(os.fsdecode(path))
            if seen.get(p, True) is True and not os.path.normcase(p).startswith(tuple(leave)):
                seen[p] = there and _isdir(p) or _state(p)

    def used(event: str, args: tuple) -> None:
        if event in ("open", "os.listdir", "os.scandir") and args:
            note(args[0])
        elif event == "tempfile.mkdtemp":
            leave.append(os.path.normcase(os.path.abspath(args[0])))

    def noted(ask, there):
        def asked(path, *args, **named):
            note(path, there)
            return ask(path, *args, **named)
        return asked

    # Python reports each opened file and listed folder, but not a question about a path
    sys.addaudithook(used)
    for module, there, names in ((os, False, ("stat", "lstat")), (os.path, False, ("getsize", "getmtime")),
                                 (os.path, True, ("exists", "lexists", "isfile", "isdir", "islink"))):
        for name in names:
            setattr(module, name, noted(getattr(module, name), there))
    return seen


def _make_room(folder: str) -> None:
    """Delete the older half of the kept answers once there are too many."""
    with os.scandir(folder) as files:
        kept = sorted((f.stat().st_mtime_ns, f.path) for f in files)
    if len(kept) > MOST:
        for _, path in kept[:len(kept) // 2]:
            os.unlink(path)


def _say(text: str) -> None:
    sys.stdout.reconfigure(encoding="utf8")  # pyright: ignore[reportAttributeAccessIssue]
    sys.stdout.write(text)
    sys.stdout.flush()


def _answer(argv: list[str], cache: str) -> int:
    """The exit code of a command that only reads, its answer is printed: the kept one, or a new one that is then kept."""
    who = repr((argv, os.getcwd(), sorted((k, v) for k, v in os.environ.items() if k.startswith(("LABVIEW", "AIXML")))))
    file = os.path.join(cache, "kept", f"{zlib.crc32(who.encode('utf8', 'replace')):08x}")
    now = own()
    try:
        with open(file, "rb") as f:
            asked, made_by, came_from, text = marshal.loads(zlib.decompress(f.read()))
        if asked == who and made_by == now and all(_same(p, s) for p, s in came_from.items()):
            _say(text)
            return 0
    except (OSError, ValueError, EOFError, TypeError, zlib.error):
        pass    # there is none, or another lv wrote it

    import contextlib
    import io
    import tempfile
    tempfile.gettempdir()   # it tries the folder out with a file, which says nothing about the answer
    came_from = _watch(cache)
    import lv
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            code = lv.main(argv)
    finally:
        _say(out.getvalue())
    if code == 0:
        with contextlib.suppress(OSError):
            os.makedirs(os.path.dirname(file), exist_ok=True)
            part = f"{file}.{os.getpid()}"
            with open(part, "wb") as f:
                f.write(zlib.compress(marshal.dumps((who, now, came_from, out.getvalue())), 1))
            os.replace(part, file)
            _make_room(os.path.dirname(file))
    return code


def install():
    """Load modules from now on from the pack of their compiled form, see lvmodules. None when there is no place for it."""
    if not (base := os.environ.get("LOCALAPPDATA")):
        return None
    import lvmodules
    pack = lvmodules.Pack(os.path.join(base, "lv-agent", "modules"))
    sys.meta_path.insert(0, pack)
    return pack


def run(argv: list[str]) -> int:
    """Run a command line, return its exit code."""
    base = os.environ.get("LOCALAPPDATA")
    if base and argv and argv[0] in ("read", "find") and "-o" not in argv:
        return _answer(argv, os.path.join(base, "lv-agent"))
    import lv
    code = lv.main(argv)
    sys.stdout.flush()
    return code


def start(argv: list[str]) -> None:
    """Run a command line and end the process with its exit code. LV_PIPE is set by lv.exe when no warm Python waits
    for its commands and lvwarm has room for one: one is started then for the next command. `lv mcp` serves commands
    until stdin ends, see lvmcp."""
    if argv == ["mcp"]:
        import lvmcp
        lvmcp.serve()
    pipe = os.environ.pop("LV_PIPE", None)
    pack = install()
    if pipe:
        import lvwarm
        lvwarm.begin(pipe).join()
    code = run(argv)
    if pack:
        pack.keep()
    os._exit(code)
