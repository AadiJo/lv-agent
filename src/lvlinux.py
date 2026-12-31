"""What lvsession takes from Windows, for Linux: the processes, the locks, and an Application and VI that answer to the names
they have in ActiveX. Behind them is a LabVIEW of lv's own, started with --headless, so it never has a window. It runs the
VI of lvbridge, and only takes orders from there.

A LabVIEW that the user has open is another process that lv cannot reach. It neither shows an edit by itself nor tells
of unsaved changes.
"""
# pyright: reportAttributeAccessIssue=false, reportReturnType=false
# the checks run as for Windows, whose os, signal and fcntl have less
import contextlib
import fcntl
import glob
import json
import os
import re
import secrets
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import lvfile
from lvfile import CACHE, SRC, Fail

BRIDGE, PORT, TOKEN, OPEN = (CACHE / n for n in ("lv-agent-bridge.vi", "bridge.port", "bridge.token", "bridge.projects"))
STARTS = 60     # seconds that LabVIEW may take to start
STILL = 6       # seconds without using the CPU after which a start has failed
_TICK = os.sysconf("SC_CLK_TCK")


class com_error(Exception):
    """An error that LabVIEW gives, in the form of pythoncom's."""

    def __init__(self, code: int, source: str) -> None:
        super().__init__(f"error {code}: {source}")
        self.excepinfo = (code, "LabVIEW", f"error {code}, {meaning(code)}: {source}")


def meaning(code: int) -> str:
    """LabVIEW's own words for one of its error codes."""
    for f in sorted(glob.glob("/usr/local/natinst/LabVIEW-*/resource/errors/English/*.txt") + glob.glob("/usr/local/natinst/share/errors/English/*.txt")):
        with contextlib.suppress(OSError):
            if m := re.search(rf'<nierror code="{code}">\s*(.*?)\s*</nierror>', Path(f).read_text(encoding="cp1252", errors="replace"), re.S):
                return " ".join(re.sub(r"<[^>]*>", " ", m[1]).split())[:400]
    return "see LabVIEW's help"


# The processes

def _stat(pid: int) -> list[str]:
    """/proc/PID/stat from the state on, [] when it is gone or only waits to be buried."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except OSError:
        return []
    return fields if fields[0] not in "ZX" else []


def labview_pids() -> set[int]:
    """The LabVIEW that runs our bridge. The user's own is none of our business."""
    pids = set()
    for d in os.scandir("/proc"):
        if d.name.isdigit():
            with contextlib.suppress(OSError):
                with open(f"/proc/{d.name}/cmdline", "rb") as f:
                    said = f.read().split(b"\0")
                if b"labview" in said[0].lower() and os.fsencode(BRIDGE) in said and _stat(int(d.name)):
                    pids.add(int(d.name))
    return pids


def times(pid: int) -> tuple[int, float]:
    """When this process started, in clock ticks since the computer did, and the seconds of CPU time that it has used."""
    if not (s := _stat(pid)):
        return 0, 0
    return int(s[19]), (int(s[11]) + int(s[12])) / _TICK


def kill(pids) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)    # it has nothing to save, and as headless it does not always follow SIGTERM
    for _ in range(100):
        if not any(map(_stat, pids)):
            break
        time.sleep(0.02)
    OPEN.unlink(missing_ok=True)


def lock(file) -> bool:
    """Lock a file for as long as it is open. False when another process has it."""
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def unlock(file) -> None:
    fcntl.flock(file, fcntl.LOCK_UN)


def start_holder() -> None:
    """Run lvsession.hold() in a process of its own that outlives the command."""
    code = f"import sys; sys.path.insert(0, {str(SRC)!r}); import lvsession; lvsession.hold()"
    subprocess.Popen([sys.executable, "-c", code], start_new_session=True, cwd=CACHE,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _program() -> str:
    """The newest LabVIEW on this computer."""
    if (root := os.environ.get("LABVIEW_ROOT")) and os.path.exists(os.path.join(root, "labview")):
        return os.path.join(root, "labview")
    if found := sorted(glob.glob("/usr/local/natinst/LabVIEW-20*-64/labview")):
        return found[-1]
    raise Fail("there is no LabVIEW in /usr/local/natinst. LABVIEW_ROOT names its folder when it is elsewhere")


def _start() -> None:
    """Start LabVIEW with the bridge, and wait until that listens."""
    import lvbridge
    PORT.unlink(missing_ok=True)
    OPEN.unlink(missing_ok=True)
    program, token = _program(), secrets.token_hex(24)
    with open(os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(token)
    lvbridge.compose(BRIDGE, token, PORT)
    BRIDGE.chmod(0o600)     # the token is in it
    # It takes 2 s. Once in some 50 starts it stood still before it opened the bridge, and the next start was fine
    for _ in range(3):
        started = subprocess.Popen([program, "--headless", str(BRIDGE)], start_new_session=True, cwd=CACHE,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if _listens(started):
            return
        kill({started.pid})
        started.wait()
    raise Fail(f"it did not run lv's bridge in three tries. Start it by hand once and look whether it is activated: {program}")


def _listens(started: subprocess.Popen[bytes]) -> bool:
    """Wait for the bridge of this LabVIEW. False when it stands still for STILL seconds, or after STARTS seconds."""
    begun = moved = time.monotonic()
    used = 0.0
    while time.monotonic() - begun < STARTS:
        if PORT.exists() and PORT.read_text().strip():
            return True
        if started.poll() is not None:
            raise Fail(f"it ended by itself with code {started.returncode}. Start it by hand once and look whether it is activated")
        if (now := times(started.pid)[1]) - used > 0.05:
            used, moved = now, time.monotonic()
        elif time.monotonic() - moved > STILL:
            return False
        time.sleep(0.02)
    return False


# Values: LabVIEW gives and takes each with a description of its type

_INTS = {1: ">b", 2: ">h", 3: ">i", 4: ">q", 5: ">B", 6: ">H", 7: ">I", 8: ">Q", 0x15: ">B", 0x16: ">H", 0x17: ">I", 0x21: ">?",
         9: ">f", 0x0A: ">d"}
_COMPLEX = {0x0C: ">ff", 0x0D: ">dd"}
CHARS = "cp1252"        # what the engine writes into a VI, see lvheap.value_bytes


def _text(b: bytes) -> str:
    return b.decode(CHARS, "replace")


def _kind(td: bytes, at: int = 0) -> tuple[int, Any]:
    """(code, what it holds) of the type description at this place: the parts of a cluster, or (dimensions, element)."""
    size, _, code = struct.unpack_from(">HBB", td, at)
    inner = at + 4
    if code == 0x40:
        n = struct.unpack_from(">H", td, inner)[0]
        return code, (n, _kind(td, inner + 2 + 4 * n))
    if code == 0x50:
        n = struct.unpack_from(">H", td, inner)[0]
        parts, inner = [], inner + 2
        for _ in range(n):
            parts.append(_kind(td, inner))
            inner += struct.unpack_from(">H", td, inner)[0]
        return code, parts
    if code == 0x54:    # a time stamp, or a waveform
        return code, struct.unpack_from(">H", td, inner)[0]
    return code, td[inner:at + size]


class _Unknown(Exception):
    """A type that is not taken apart here."""


def _decoded(kind: tuple[int, Any], b: bytes, at: int) -> tuple[Any, int]:
    """(the value, where the next one starts). A list or cluster is a tuple, as ActiveX has it."""
    code, more = kind
    if code in _INTS:
        return struct.unpack_from(_INTS[code], b, at)[0], at + struct.calcsize(_INTS[code])
    if code in _COMPLEX:
        return struct.unpack_from(_COMPLEX[code], b, at), at + struct.calcsize(_COMPLEX[code])
    if code == 0x30:
        n = struct.unpack_from(">i", b, at)[0]
        return _text(b[at + 4:at + 4 + n]), at + 4 + n
    if code == 0x32:
        n = struct.unpack_from(">i", b, at + 4)[0]
        kind_of, count = struct.unpack_from(">HH", b, at + 8)
        parts, p = [], at + 12
        for _ in range(count):
            parts.append(_text(b[p + 1:p + 1 + b[p]]))
            p += 1 + b[p]
        return ("/" if kind_of == 0 and count else "") + "/".join(parts), at + 8 + n
    if code == 0x40:
        dims, element = more
        sizes = struct.unpack_from(f">{dims}i", b, at)
        at += 4 * dims
        count = 1
        for n in sizes:
            count *= n
        if element[0] in _INTS and count:   # all at once
            form = f">{count}{_INTS[element[0]][1]}"
            flat: list[Any] = list(struct.unpack_from(form, b, at))
            at += struct.calcsize(form)
        else:
            flat = []
            for _ in range(count):
                value, at = _decoded(element, b, at)
                flat.append(value)
        for n in reversed(sizes[1:]):
            flat = [tuple(flat[i:i + n]) for i in range(0, len(flat), n)] if n else []
        return tuple(flat), at
    if code == 0x50:
        values = []
        for part in more:
            value, at = _decoded(part, b, at)
            values.append(value)
        return tuple(values), at
    if code == 0x54 and more == 6:      # seconds since 1904, and 2**-64 of one
        whole, rest = struct.unpack_from(">qQ", b, at)
        return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(whole - 2082844800)) + f"{rest / 2**64:.3f}"[1:] + "Z", at + 16
    if code == 0x70:
        return struct.unpack_from(">I", b, at)[0], at + 4
    raise _Unknown(f"type 0x{code:02X}")


def _encoded(kind: tuple[int, Any], x: Any) -> bytes:
    """The bytes of a value. Raises TypeError when it has not the shape of the type."""
    code, more = kind
    if code in _INTS:
        if not isinstance(x, (int, float)) or isinstance(x, bool) != (code == 0x21) and code == 0x21:
            raise TypeError(x)
        try:
            return struct.pack(_INTS[code], x if code in (9, 0x0A, 0x21) else int(x) if x == int(x) else round(x))
        except (struct.error, OverflowError) as e:
            raise TypeError(e) from None
    if code == 0x30:
        if not isinstance(x, str):
            raise TypeError(x)
        b = x.encode(CHARS, "replace")
        return struct.pack(">i", len(b)) + b
    if code == 0x32:
        if not isinstance(x, str):
            raise TypeError(x)
        parts = [p.encode(CHARS, "replace") for p in x.split("/") if p]
        b = struct.pack(">HH", 0 if x.startswith("/") or not parts else 1, len(parts)) + b"".join(bytes([len(p)]) + p for p in parts)
        return b"PTH0" + struct.pack(">i", len(b)) + b
    if code == 0x40:
        dims, element = more
        sizes, level = [], [x]
        for _ in range(dims):
            if not all(isinstance(v, (list, tuple)) for v in level):
                raise TypeError(x)
            sizes.append(len(level[0]) if level else 0)
            if any(len(v) != sizes[-1] for v in level):
                raise TypeError(x)
            level = [v for row in level for v in row]
        return struct.pack(f">{dims}i", *sizes) + b"".join(_encoded(element, v) for v in level)
    if code == 0x50:
        if not isinstance(x, (list, tuple)) or len(x) != len(more):
            raise TypeError(x)
        return b"".join(map(_encoded, more, x))
    raise TypeError(f"lv cannot set a control of type 0x{code:02X}")


# LabVIEW

class _Line:
    """The connection to the bridge."""

    def __init__(self) -> None:
        self.token = TOKEN.read_text().encode()
        self.socket = socket.create_connection(("127.0.0.1", int(PORT.read_text())), timeout=10)
        self.socket.settimeout(None)        # the deadline is the session's
        self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.file = self.socket.makefile("rb")
        self.over = False

    def _part(self) -> bytes:
        head = self.file.read(4)
        n = struct.unpack(">i", head)[0] if len(head) == 4 else -1
        data = self.file.read(n) if n >= 0 else b""
        if len(data) != n:
            self.over = True
            raise com_error(66, "LabVIEW ended while it worked")
        return data

    def ask(self, op: str, *args: bytes | str) -> tuple[bytes, bytes]:
        parts = [self.token, op.encode(), *(a if isinstance(a, bytes) else os.fsencode(a) for a in args)]
        parts += [b""] * (6 - len(parts))
        try:
            self.socket.sendall(b"".join(struct.pack(">i", len(p)) + p for p in parts))
            code, source, one, two = (self._part() for _ in range(4))
        except OSError as e:
            self.over = True
            raise com_error(66, f"LabVIEW ended while it worked: {e}") from None
        if n := struct.unpack(">i", code)[0]:
            raise com_error(n, " ".join(re.sub(r"<[^>]*>", " ", _text(source)).split()))
        return one, two

    def close(self) -> None:
        self.over = True
        self.file.close()
        self.socket.close()


class VI:
    """A VI in memory. LabVIEW keeps it there until this object is gone."""

    def __init__(self, line: _Line, ref: bytes, path: str) -> None:
        self._line, self._ref, self.Path = line, ref, path
        self._kinds: dict[str, tuple[bytes, tuple[int, Any]]] = {}

    def __del__(self) -> None:
        if not self._line.over:
            with contextlib.suppress(Exception):
                self._line.ask("close", self._ref)

    def _FlagAsMethod(self, *names: str) -> None:
        """ActiveX has to be told what is a method."""

    def _ask(self, op: str, *args: bytes | str) -> bytes:
        return self._line.ask(op, self._ref, *args)[0]

    def _number(self, op: str) -> int:
        return struct.unpack(">I", self._ask(op))[0]

    @property
    def ExecState(self) -> int:
        return self._number("state")

    @property
    def FPState(self) -> int:
        return self._number("panel")

    def _set_description(self, text: str) -> None:
        self._ask("description=", text.encode(CHARS, "replace"))
    Description = property(None, _set_description)

    @property
    def FPWinPanelBounds(self) -> tuple[int, ...]:
        return struct.unpack(">4h", self._ask("bounds"))

    @FPWinPanelBounds.setter
    def FPWinPanelBounds(self, at) -> None:
        self._ask("bounds=", struct.pack(">4h", *at))

    @property
    def FPWinOrigin(self) -> tuple[int, ...]:
        return struct.unpack(">2h", self._ask("origin"))

    @FPWinOrigin.setter
    def FPWinOrigin(self, at) -> None:
        self._ask("origin=", struct.pack(">2h", *at))

    def GetControlValue(self, name: str) -> Any:
        data, td = self._line.ask("get", self._ref, name.encode(CHARS, "replace"))
        kind = _kind(td)
        self._kinds[name] = td, kind
        try:
            return _decoded(kind, data, 0)[0]
        except _Unknown as e:
            return f"({len(data)} bytes, lv does not show {e})"

    def SetControlValue(self, name: str, x: Any) -> None:
        if name not in self._kinds:
            self.GetControlValue(name)
        td, kind = self._kinds[name]
        self._ask("set", name.encode(CHARS, "replace"), td, _encoded(kind, x))

    def Run(self, at_once: bool = False) -> None:
        self._ask("run", "" if at_once else "wait")

    def Abort(self) -> None:
        self._ask("abort")

    def Revert(self) -> None:
        self._ask("revert")

    def SaveInstrument(self, to: str = "", copy: bool = False, no_diagram: bool = False) -> None:
        self._ask("copy", to) if to else self._ask("save")

    def OpenFrontPanel(self, activate: bool, state: int) -> None:
        self._ask("show", struct.pack(">I", state))

    def CloseFrontPanel(self) -> None:
        self._ask("hide")

    def PrintVIToHTML(self, file: str, append: bool, form: int, image: int, depth: int, folder: str) -> None:
        self._ask("print", file, folder)


class Project:
    def __init__(self, line: _Line, path: str, app: bytes) -> None:
        self.Path, self.Application = path, Application(line, app)


class Application:
    """LabVIEW, or the part of it that belongs to a project."""

    def __init__(self, line: _Line, ref: bytes) -> None:
        self._line, self._ref = line, ref

    def _FlagAsMethod(self, *names: str) -> None:
        """ActiveX has to be told what is a method."""

    def GetVIReference(self, path: str, password: str = "", again: bool = False, options: int = 0) -> VI:
        ref, at = self._line.ask("open", self._ref, path)
        return VI(self._line, ref, _text(at))

    @property
    def ExportedVIs(self) -> list[str]:
        import lvsession
        return lvsession.value(_text(self._line.ask("loaded", self._ref)[0]))

    def _projects(self) -> dict[str, str]:
        """path -> its application, as hex. Only lv opens projects in this LabVIEW, and the bridge keeps the references."""
        try:
            return json.loads(OPEN.read_text())
        except (OSError, ValueError):
            return {}

    @property
    def AllProjects(self) -> list[Project]:
        return [Project(self._line, path, bytes.fromhex(app)) for path, app in self._projects().items()]

    def OpenProject(self, path: str) -> Project:
        _, app = self._line.ask("project", self._ref, path)
        OPEN.write_text(json.dumps(self._projects() | {path: app.hex()}))
        return Project(self._line, path, app)

    def ClearUserAndLVAddonsCompiledObjectCache(self) -> None:
        """LabVIEW has no VI Server method for that which a VI can call. The store is one file, that no LabVIEW may have open."""
        others = [d.name for d in os.scandir("/proc") if d.name.isdigit() and _is_labview(d.name)]
        if set(map(int, others)) - labview_pids():
            raise com_error(1, "close the LabVIEW that is open first: the compiled code that it uses is in the same file")
        self._line.close()
        kill(labview_pids())
        for f in glob.glob(os.path.expanduser("~/natinst/LabVIEW Data/VIObjCache/*/objFileDB.vidb")):
            os.unlink(f)


def _is_labview(pid: str) -> bool:
    with contextlib.suppress(OSError):
        return os.path.basename(os.readlink(f"/proc/{pid}/exe")).startswith("labview")
    return False


_line: _Line | None = None


def connect() -> Application:
    """The LabVIEW that lv keeps, else a new one."""
    global _line
    CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not labview_pids():
        _start()
    try:
        _line = _Line()
    except OSError:     # it was killed in the middle of its start
        kill(labview_pids())
        _start()
        _line = _Line()
    return Application(_line, _line.ask("main")[0])


def disconnect() -> None:
    if _line and not _line.over:
        _line.close()


assert lvfile   # it puts the engine on the path, which lvbridge needs
