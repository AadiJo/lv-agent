"""A Python that has loaded lv and waits for one command of lv.exe, so that the command does not wait some 70 ms for
Python to start and load lv. lv.exe sends it the command line, its folder and its environment, and prints what comes
back.

Each one runs one command and then ends, so nothing that a command leaves in memory reaches the next one. When a
command comes in, it starts the next one, which loads lv while the command runs, some 0.2 s. Two wait at a time (SLOTS),
so a command that comes right after another one finds the second. A command that finds none runs in lv.exe's own
process, as it would without us. One that waits WAIT seconds in vain ends too; when none is left, lv.exe runs the
command itself and starts a new one (lvkept.start).

The pipe, in order:
  lv.exe sends  u32 length, then UTF-16: its process id, its folder, how many arguments, the arguments, each ended by
                a 0, then its environment block
  back          frames of u8 kind, u32 n, then n bytes: 1 stdout, 2 stderr, both UTF-8; 0 the end, n is the exit
                code; 3 nothing was run, lv.exe runs it itself: lv's code, or a setting read while loading, changed
"""
import _winapi
import io
import os
import struct
import subprocess
import sys
import threading

import lvkept

WAIT = 600              # seconds that one waits for a command
SLOTS = 2               # how many load or wait at a time; lv.c has the same number
# what is read while lv loads, so a command that has other values cannot use what is loaded
LOADED = ("LOCALAPPDATA", "LABVIEW", "AIXML", "TEMP", "TMP", "PYTHON")
_PIPE_REJECT_REMOTE_CLIENTS = 8


def _kernel32():
    import ctypes
    k32 = ctypes.WinDLL("kernel32")
    k32.FindFirstChangeNotificationW.restype = ctypes.c_void_p
    k32.FindFirstChangeNotificationW.argtypes = (ctypes.c_wchar_p, ctypes.c_int, ctypes.c_uint32)
    return k32


def _slot(name: str, mine: int | None = None) -> tuple[int, int] | None:
    """Take one of the SLOTS mutexes of the pipe `name`: (which, its handle), held by this thread until it releases it
    or the process ends. None when each is held: that many load or wait already. lv.exe looks at the same ones. `mine`:
    the one that this thread holds, which it could take again."""
    for i in range(SLOTS):
        if i == mine:
            continue
        try:
            slot = _winapi.CreateMutexW(_winapi.NULL, False, f"Local\\{name.rsplit('\\', 1)[1]}-slot{i}")
        except OSError:
            continue
        if _winapi.WaitForSingleObject(slot, 0) in (_winapi.WAIT_OBJECT_0, _winapi.WAIT_ABANDONED_0):
            return i, slot
        _winapi.CloseHandle(slot)
    return None


def _room(name: str, mine: int) -> bool:
    """Is a slot other than `mine` free?"""
    if (other := _slot(name, mine)) is None:
        return False
    _winapi.ReleaseMutex(other[1])
    _winapi.CloseHandle(other[1])
    return True


def begin(name: str, env: dict[str, str] | None = None) -> threading.Thread:
    """Start one that waits for a command on the pipe `name`, with the environment `env`: not the one of a process that
    loaded lv, which sets some. It ends at once when it finds no free slot."""
    code = f"import sys; sys.path.insert(0, {lvkept.SRC!r}); import lvwarm; lvwarm.serve({name!r})"
    # A console without a window, not none: git and the helpers that a command starts use it. With none, Windows made
    # each of them a console of its own, some 100 ms and a window that could flash.
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP

    def start():
        for more in (subprocess.CREATE_BREAKAWAY_FROM_JOB, 0):  # not every job lets a process go
            try:
                subprocess.Popen([sys.executable, "-c", code], creationflags=flags | more, cwd=lvkept.ROOT, close_fds=True,
                                 env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except OSError:
                pass
    thread = threading.Thread(target=start)
    thread.start()
    return thread


def _listen(name: str) -> int:
    """A new end of the pipe. lv.exe can connect to it from now on, and then waits until we read."""
    return _winapi.CreateNamedPipe(name, _winapi.PIPE_ACCESS_DUPLEX | _winapi.FILE_FLAG_OVERLAPPED,
                                   _winapi.PIPE_WAIT | _PIPE_REJECT_REMOTE_CLIENTS, _winapi.PIPE_UNLIMITED_INSTANCES,
                                   1 << 16, 1 << 16, _winapi.NMPWAIT_WAIT_FOREVER, _winapi.NULL)


def _done(ov, err: int, wait: int = _winapi.INFINITE) -> bool:
    """Wait for an overlapped call. False when `wait` ms passed first."""
    if err == _winapi.ERROR_IO_PENDING and _winapi.WaitForMultipleObjects([ov.event], False, wait) == _winapi.WAIT_TIMEOUT:
        ov.cancel()
        return False
    _, err = ov.GetOverlappedResult(True)
    if err:
        raise OSError(err, "the pipe to lv.exe")
    return True


def _read(pipe: int, n: int) -> bytes:
    got = b""
    while len(got) < n:
        ov, err = _winapi.ReadFile(pipe, n - len(got), overlapped=True)
        _done(ov, err)
        part = ov.getbuffer()
        if not part:
            raise OSError("lv.exe closed the pipe")
        got += part
    return got


def _send(pipe: int, kind: int, data: bytes = b"", n: int | None = None) -> None:
    ov, err = _winapi.WriteFile(pipe, struct.pack("<BI", kind, len(data) if n is None else n) + data, overlapped=True)
    _done(ov, err)


class _Frames(io.RawIOBase):
    """sys.stdout or sys.stderr of the command: what is written goes to lv.exe."""

    def __init__(self, pipe: int, kind: int):
        self.pipe, self.kind = pipe, kind

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        if b:
            _send(self.pipe, self.kind, bytes(b))
        return len(b)


def _request(pipe: int) -> tuple[int, str, list[str], dict[str, str]]:
    """(process id, folder, arguments, environment) of the command that lv.exe sends."""
    size, = struct.unpack("<I", _read(pipe, 4))
    pid, cwd, count, *rest = _read(pipe, size).decode("utf-16-le").split("\0")
    argv, env = rest[:int(count)], rest[int(count):]
    return int(pid), cwd, argv, {k.upper(): v for k, v in (e.split("=", 1) for e in env if "=" in e[1:] and not e.startswith("="))}


def _watch() -> list[int] | None:
    """Handles that Windows signals once a file in a folder of lvkept.OWN is written, added, removed or renamed from now
    on, or the folder goes. None when a folder cannot be watched."""
    k32 = _kernel32()
    handles = [k32.FindFirstChangeNotificationW(folder, False, 0x1 | 0x8 | 0x10) for folder in lvkept.OWN]  # name, size, write
    return None if any(h in (None, 2 ** 64 - 1) for h in handles) else handles


def _loaded() -> None:
    """Load lv, then rehearse the three kinds of edit on an example in a folder that is deleted after: a new VI, a
    constant changed in place, a diagram rebuilt. What an edit loads or works out the first time (modules, tables,
    parts, regular expressions) is then there when the command comes, some 30 ms of it. The example has no subVIs, so
    what the engine keeps by path is only about files that are gone. Three things that the example does not need are
    loaded too: the reader's table of node templates, the version of LabVIEW, read off LabVIEW.exe by the first
    resolver of subVI paths, and that resolver's index of the installation's VIs. The first read of a VI with a subVI
    or such a node paid some 20 ms for each of the first two, the first rebuild with a subVI call 80 ms for the index.
    The engine keeps the index for INSTALL_INDEX_SECONDS, which is as long as a worker waits (WAIT), so a toolkit
    installed meanwhile is missed no longer than in one long process."""
    import contextlib
    import tempfile

    import lv
    import lvsession  # noqa: F401
    example = os.path.join(lvkept.ROOT, "examples", "scale.xml")
    with tempfile.TemporaryDirectory(prefix="lv-warm-") as folder, contextlib.suppress(Exception, SystemExit), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        vi, xml = os.path.join(folder, "scale.vi"), os.path.join(folder, "scale.xml")
        lv.main(["write", example, vi, "--no-check"])
        lv.main(["read", vi, "-o", xml])
        with open(xml, encoding="utf8") as f:
            text = f.read()
        for edit in (text.replace(' value="2"/>', ' value="3"/>', 1),
                     text[:text.rindex("</VI>")] + ' <Constant type="int32" uid="n1" value="7"/>\n</VI>\n'):
            with open(xml, "w", encoding="utf8", newline="") as f:
                f.write(edit)
            lv.main(["write", xml, vi, "--replace", "--no-check"])
    import resolve
    import vi2aixml
    vi2aixml.template_names("")
    resolve.Resolver()._index()


def serve(name: str) -> None:
    """Take a slot, load lv, wait for one command on the pipe `name`, run it, end. Without a free slot, end at once."""
    if (slot := _slot(name)) is None:
        os._exit(0)
    began = {k.upper(): v for k, v in os.environ.items()}
    watched = _watch()      # before loading: what changes from now on can differ from what is loaded
    pack = lvkept.install()
    _loaded()
    own = lvkept.own()
    if pack:
        pack.hold()
        pack.keep()
    try:
        pipe = _listen(name)
    except OSError:
        os._exit(0)
    # the second one, when it is not there yet; it is given our slot when we take a command, so each one replaces
    # itself from then on
    second = begin(name, began) if _room(name, slot[0]) else None
    ov = _winapi.ConnectNamedPipe(pipe, overlapped=True)
    try:
        if not _done(ov, _winapi.ERROR_IO_PENDING, WAIT * 1000):
            os._exit(0)
    except OSError:
        os._exit(0)
    _winapi.ReleaseMutex(slot[1])
    successor = begin(name, began)
    try:
        pid, cwd, argv, env = _request(pipe)
        changed = (_winapi.WaitForMultipleObjects(watched, False, 0) != _winapi.WAIT_TIMEOUT if watched
                   else lvkept._files_of_own() != own)
        if changed or any(env.get(k) != v for k, v in began.items() if k.startswith(LOADED)) \
                or any(k not in began for k in env if k.startswith(LOADED)):
            _send(pipe, 3)
            raise SystemExit
        client = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
    except (OSError, ValueError, SystemExit):
        _started(successor, second)
        os._exit(0)
    over = threading.Event()

    def watch():    # a command whose lv.exe is stopped stops too, as it would in lv.exe's own process
        _winapi.WaitForSingleObject(client, _winapi.INFINITE)
        if not over.is_set():
            os._exit(1)
    threading.Thread(target=watch, daemon=True).start()

    for k in began.keys() | env.keys():
        if env.get(k) != began.get(k):
            if k in env:
                os.environ[k] = env[k]
            else:
                os.environ.pop(k, None)
    os.chdir(cwd)
    sys.argv = [os.path.join(lvkept.ROOT, "lvstart.py"), *argv]
    sys.stdout = io.TextIOWrapper(_Frames(pipe, 1), encoding="utf8")  # type: ignore[arg-type]
    sys.stderr = io.TextIOWrapper(_Frames(pipe, 2), encoding="utf8", errors="backslashreplace", line_buffering=True)  # type: ignore[arg-type]
    written = _written()
    try:
        code = lvkept.run(argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 0 if e.code is None else 1
    except BaseException:
        import traceback
        traceback.print_exc()
        code = 1
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        over.set()
        _send(pipe, 0, n=code & 0xFFFFFFFF)
        _read(pipe, 1)  # until lv.exe has read it all and closes the pipe
    except OSError:
        pass
    if pack:
        pack.keep()
    _scanned(written)
    _started(successor, second)
    os._exit(code)


def _written() -> set[str]:
    """The files that this process writes from now on, by the name that they have in the end."""
    written: set[str] = set()

    def note(event: str, args: tuple) -> None:
        if event == "open" and isinstance(args[0], (str, os.PathLike)) and set(args[1] or "") & set("wax+"):
            written.add(os.path.abspath(args[0]))
        elif event == "os.rename" and isinstance(args[1], (str, os.PathLike)):  # os.replace too
            written.add(os.path.abspath(args[1]))
    sys.addaudithook(note)
    return written


def _scanned(written: set[str]) -> None:
    """Open each file that the command wrote, after it has answered. The first open of a new file waits while the
    virus scanner reads it, some 4 ms for a VI of 15 kB; a later one does not, in any process. So the next command, or
    LabVIEW, opens the VI without that wait."""
    for path in written:
        try:
            with open(path, "rb"):
                pass
        except OSError:
            pass


def _started(*threads: threading.Thread | None) -> None:
    """Wait until the processes that begin() starts are there."""
    for thread in threads:
        if thread:
            thread.join()
