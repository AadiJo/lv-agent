"""The LabVIEW that the commands drive, over ActiveX, or on Linux over what lvlinux puts in its place. One Session per command; everything here is a question to it or an
order, in terms of VI files: where is each object, why is this VI broken, take this file from disk again.

ActiveX references stay in this module. They live on the thread that made them, and LabVIEW keeps a VI file open for as
long as one is left: see Session.release().
"""
import contextlib
import hashlib
import html
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path
from typing import Any, NamedTuple

import lvdiagram
import lvfile
import lvlayout
import lvproject
import lvtext
from lvfile import CACHE, ROOT, SRC, Fail, NoAnswer, working_copy
from lvtext import Compact


class Loaded(NamedTuple):
    """A copy of a VI that LabVIEW has in memory. One that is open in a project is another copy than the one opened on
    its own."""
    vi: Path
    busy: str  # why it must be left alone, or ""
    ref: Any  # ActiveX, for the session only
    place: Any  # the application or project that holds it


def _labview_pids():
    """The processes named LabVIEW.exe, from the system's own list: `tasklist` takes 0.2 s each time."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
                    ("module", wintypes.DWORD), ("threads", wintypes.DWORD), ("parent", wintypes.DWORD),
                    ("priority", wintypes.LONG), ("flags", wintypes.DWORD), ("exe", wintypes.WCHAR * 260)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for f in (kernel.Process32FirstW, kernel.Process32NextW):
        f.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snap == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    pids, e = set(), Entry(size=ctypes.sizeof(Entry))
    more = kernel.Process32FirstW(snap, ctypes.byref(e))
    while more:
        if e.exe.lower() == "labview.exe":
            pids.add(e.pid)
        more = kernel.Process32NextW(snap, ctypes.byref(e))
    kernel.CloseHandle(snap)
    return set(filter(_born, pids))  # one that has ended stays on the list for a moment


def _born(pid) -> int:
    """When this LabVIEW.exe started, in seconds since 1970; 0 when no LabVIEW runs under this number. Windows gives the number of a
    process that has ended to another one. Asking about one takes nothing, the list of all takes 10 ms."""
    return _times(pid)[0]


def _times(pid) -> tuple[int, float]:
    """_born() of this LabVIEW.exe, and the seconds of CPU time that it has used."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = wintypes.HANDLE
    if not (h := wintypes.HANDLE(kernel.OpenProcess(0x1000, False, pid))):  # PROCESS_QUERY_LIMITED_INFORMATION
        return 0, 0
    name, size, code = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024), wintypes.DWORD()
    born, ended, kernels, users = (ctypes.c_ulonglong() for _ in range(4))
    known = (kernel.QueryFullProcessImageNameW(h, 0, name, ctypes.byref(size)) and kernel.GetExitCodeProcess(h, ctypes.byref(code))
             and kernel.GetProcessTimes(h, *map(ctypes.byref, (born, ended, kernels, users))))
    kernel.CloseHandle(h)
    if not known or code.value != 259 or not name.value.lower().endswith("\\labview.exe"):  # STILL_ACTIVE
        return 0, 0
    return born.value // 10**7 - 11644473600, (kernels.value + users.value) / 10**7


def is_open() -> bool:
    """Is any LabVIEW running?"""
    return bool(_labview_pids())


LOADED = (".vi", ".vim", ".vit", ".ctl", ".ctt", ".lvlib", ".lvclass", ".lvproj", ".xctl")


def _windows(pids):
    """Titles of the LabVIEW windows on the screen. A dialog of a running VI has none. Not the one that shows how far LabVIEW
    is with loading: no frame to resize it by, and its title is the file, where a panel's ends in "Front Panel"."""
    import ctypes
    from ctypes import wintypes
    user, titles = ctypes.windll.user32, []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def look(h, _):
        pid, text = wintypes.DWORD(), ctypes.create_unicode_buffer(256)
        user.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if pid.value in pids and user.IsWindowVisible(h):
            user.GetClassNameW(h, text, 256)
            if text.value == "LVDChild":
                user.GetWindowTextW(h, text, 256)
                fixed = not user.GetWindowLongW(h, -16) & 0x40000  # GWL_STYLE, WS_THICKFRAME
                if not (fixed and (text.value == "_Loading" or text.value.lower().endswith(LOADED))):
                    titles.append(text.value)
        return True
    user.EnumWindows(look, 0)
    return titles


def _off_taskbar(users, up):
    """While LabVIEW starts, until `up` is set: hide its empty frame window, all it has on the screen, a taskbar button.
    `users` are the processes that were there before, and are not touched."""
    import ctypes
    from ctypes import wintypes
    user, pid, last = ctypes.windll.user32, wintypes.DWORD(), False
    user.FindWindowExW.restype, user.FindWindowExW.argtypes = wintypes.HWND, [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    while not last:
        last, h = up.wait(0.02), None
        while h := user.FindWindowExW(None, h, "LVFrame", None):
            user.GetWindowThreadProcessId(wintypes.HWND(h), ctypes.byref(pid))
            if pid.value not in users and user.IsWindowVisible(wintypes.HWND(h)):
                user.ShowWindow(wintypes.HWND(h), 0)


def _kill(pids):
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = wintypes.HANDLE
    for pid in pids:
        if h := wintypes.HANDLE(kernel.OpenProcess(1, False, pid)):  # PROCESS_TERMINATE
            kernel.TerminateProcess(h, 1)
            kernel.CloseHandle(h)


STARTED = CACHE / "started"  # the LabVIEW that lv started: its process and _born(). Written at the last command that used it
HOLDER = CACHE / "holder"  # locked while hold() holds that LabVIEW
PROJECTS = CACHE / "projects"  # there while a command waits for hold() to take the projects that it opened
KEPT = 600  # seconds that it stays open after the last command
WORKING = 180  # more seconds at most for a LabVIEW that works: it can take 90 s to compile a robot project after refresh --cache
# seconds of CPU time in 5 s that show that it works. Measured: up to 0.03 idle or behind a dialog, 4 and more while it compiles,
# 0.15 and more when it shares one processor with nine busy programs
BUSY = 0.06


def _finishes(done: threading.Event, pids) -> bool:
    """Wait for `done` for 5 s, and on while this LabVIEW works: it uses the CPU and has no window open. False when it stops first."""
    used = lambda: sum(_times(pid)[1] for pid in pids)
    for _ in range(WORKING // 5):
        before = used()
        if done.wait(5):
            return True
        if _windows(pids) or used() - before < BUSY:
            return False
    return False


def started():
    """The LabVIEW that lv started, if it still runs."""
    said = list(map(int, STARTED.read_text().split())) if STARTED.exists() else []
    return {pid for pid in said if (born := _born(pid)) and (born in said or said == [pid])}  # an earlier lv wrote the process alone


DIALOGS = {"", "Save changes? (Exit)"}  # of a VI that was stopped; LabVIEW converted VIs that were only loaded as callees


def _end(ours) -> bool:
    """End this LabVIEW that lv started. Every way to end one leads here: one with a window that the user opened, up to this
    moment, is theirs from now on. False when it is, or there is none."""
    ours = ours & _labview_pids()
    if not set(_windows(ours)) <= DIALOGS:
        STARTED.unlink(missing_ok=True)
        return False
    _kill(ours)
    return bool(ours)


def _lock(file) -> bool:
    """Lock a file for as long as it is open. False when another process has it."""
    import msvcrt
    try:
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def _unlock(file) -> None:
    import msvcrt
    file.seek(0)
    msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def _held() -> bool:
    """Does a hold() hold the LabVIEW that lv started?"""
    with HOLDER.open("a+") as f:
        return not _lock(f)


def _quitting(ours) -> None:
    """Wait until a LabVIEW that nobody holds any more is gone, and end it when it does not go: a dialog stops it, or it
    waits for a command that was killed."""
    for left in range(100, -1, -1):  # it takes about a second
        if not (ours := ours & _labview_pids()):
            break
        if (_windows(ours) or left == 50) and not _end(ours):
            break
        time.sleep(0.1)


def _start_holder() -> None:
    """Run hold() in a process of its own. It outlives the command and whoever called it, and has no console."""
    code = f"import sys; sys.path.insert(0, {str(SRC)!r}); import lvsession; lvsession.hold()"
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    for more in (subprocess.CREATE_BREAKAWAY_FROM_JOB, 0):  # not every job lets a process go
        with contextlib.suppress(OSError):
            subprocess.Popen([sys.executable, "-c", code], creationflags=flags | more, cwd=CACHE,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return


def hold() -> None:
    """Keep the LabVIEW that lv started open, by a reference to it, until no command has used it for KEPT seconds.
    Commands do not go through here: each talks to LabVIEW itself. The projects that they open are held here too. When
    the user has opened a window in it by then, it stays open and is theirs."""
    with HOLDER.open("a+") as held, (CACHE / "lock").open("a+") as turn:
        app: Any = _connect() if sys.platform == "win32" else None    # on Linux LabVIEW stays open by itself, and its bridge keeps the projects
        for left in range(10, -1, -1):  # _held() has it for a moment
            if _lock(held):
                break
            if not left:  # another hold() was faster
                return
            time.sleep(0.05)
        projects = []
        while ours := started():
            if PROJECTS.exists():
                if app:
                    projects = [p for p in app.AllProjects or () if os.path.exists(p.Path)]  # not those of a deleted worktree
                PROJECTS.unlink(missing_ok=True)
            if time.time() - STARTED.stat().st_mtime > KEPT and _lock(turn):
                if time.time() - STARTED.stat().st_mtime > KEPT:  # no command came in between
                    projects.clear()
                    if app:
                        del app
                        _disconnect()
                    _quitting(ours)
                    return
                _unlock(turn)
            time.sleep(0.5)


def quit_kept() -> bool:
    """Let the LabVIEW that lv keeps open quit now. False when there is none, or a command is using it."""
    if not (ours := started()):
        return False
    if _held():
        os.utime(STARTED, (0, 0))  # its time is up
        for _ in range(150):
            if not _held():
                break
            time.sleep(0.1)
    with (CACHE / "lock").open("a+") as turn:
        if _lock(turn):
            _quitting(ours)
    return not ours & _labview_pids()


def _connect():
    """LabVIEW over ActiveX: the one that is open, else Windows starts one."""
    base = ROOT / "vendor" / "pywin32"
    sys.path[:0] = [str(base / "win32"), str(base / "win32" / "lib"), str(base)]
    os.add_dll_directory(str(base / "pywin32_system32"))
    import pythoncom
    from win32com.client.dynamic import Dispatch
    pythoncom.CoInitialize()
    for left in range(20, -1, -1):  # refused while an earlier LabVIEW is still quitting
        try:
            # what win32com.client.DispatchEx does, without its store of classes made for other programs
            app = Dispatch(pythoncom.CoCreateInstanceEx("LabVIEW.Application", None, pythoncom.CLSCTX_SERVER, None,  # pyright: ignore
                                                        (pythoncom.IID_IDispatch,))[0])  # pyright: ignore  its types are wrong
            app._FlagAsMethod("GetVIReference")
            return app
        except pythoncom.com_error:
            if not left:
                raise
            time.sleep(0.5)


def _disconnect():
    """After the last reference of this thread is gone."""
    import pythoncom  # loaded by _connect()
    pythoncom.CoUninitialize()


if sys.platform == "linux":
    import lvlinux
    _labview_pids, _times, _kill, _lock, _unlock = lvlinux.labview_pids, lvlinux.times, lvlinux.kill, lvlinux.lock, lvlinux.unlock  # noqa: F811
    _start_holder, _connect, _disconnect = lvlinux.start_holder, lvlinux.connect, lvlinux.disconnect  # noqa: F811

    def _windows(pids):
        """None: it runs without a screen, where LabVIEW answers each dialog by itself."""
        return []

    def _quitting(ours) -> None:
        """Nobody but lv uses this LabVIEW, and it has nothing to save."""
        _kill(ours & _labview_pids())


class Session:
    """One LabVIEW over ActiveX, on its own thread so that a hang has a deadline. It starts in the background as
    soon as the object exists. When the block ends it stays open for the next command, without a window: see hold().
    A LabVIEW that lv did not start is never killed. Commands that run at the same time take turns."""

    def __enter__(self) -> "Session":
        if sys.platform not in ("win32", "linux"):
            raise Fail("this needs LabVIEW, and lv reaches LabVIEW only on Windows and Linux. Here lv can read, find, grep and diff, and write with --no-check")
        CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = (CACHE / "lock").open("a+")
        for left in range(1200, -1, -1):
            if _lock(self.lock):
                break
            if not left:
                raise Fail("another lv command has been using LabVIEW for 5 minutes")
            time.sleep(0.25)
        kept = started()
        if kept and not _held():  # nobody holds it, so it is on its way out: wait for that
            _quitting(kept)
            kept = started()
        self.before = kept or _labview_pids()
        self.users = self.before if _windows(kept) else self.before - kept  # one with a window is the user's by now
        self.places: dict[Path, Any] = {}  # folder -> its project's application, None for the main one. See _call_in()
        self.projects = []  # those that this session opened
        self.stuck: NoAnswer | None = None  # LabVIEW waits for the user: it is asked nothing more
        self.jobs = queue.Queue()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        return self

    def _loop(self):
        app = err = None
        up = threading.Event()
        if not self.before and sys.platform == "win32":
            threading.Thread(target=_off_taskbar, args=(self.before, up), daemon=True).start()
        try:
            app = _connect()
        except Exception as e:  # reported by the first job
            err = e
        up.set()
        if app and (ours := self._ours()) and not self.before:
            STARTED.write_text(" ".join(f"{pid} {_born(pid)}" for pid in ours))
            _start_holder()
        while (job := self.jobs.get()) is not None:
            fn, box, done = job
            try:
                if err:
                    raise Fail(f"LabVIEW did not start: {err}")
                box.append(fn(app))
            except Exception as e:
                box.append(e)
            done.set()
        if app:
            self.places.clear()
            self.projects.clear()
            del app
            _disconnect()

    def _ours(self):
        """The LabVIEW that lv started, now or for an earlier command. Windows starts none while there is one."""
        return (self.before or _labview_pids()) - self.users

    def _call(self, fn, timeout: float = 90):
        if self.stuck:
            raise self.stuck
        box, done = [], threading.Event()
        self.jobs.put((fn, box, done))
        if not done.wait(timeout - 5) and not _finishes(done, self._ours() or self.users):
            shows = _windows(self._ours() or self.users)  # the one in front is the first
            if _end(self._ours()):
                raise Fail("LabVIEW gave no answer, stopped it. It is usually behind a dialog: open LabVIEW by hand once and look "
                           "(license wizard, missing VI search).")
            self.users = self.before or _labview_pids()  # the user's own, from the start or by a window opened since
            window = "" if not shows else f", with the window {shows[0]!r} in front" if shows[0] else ", with a window without a title in front"
            self.stuck = NoAnswer(f"LabVIEW gave no answer in {timeout:.0f} s, so the command stops here. It is the user's own, left running{window}. "
                                  "The user has to answer or close what is open there. Then run the command again.")
            raise self.stuck
        if isinstance(box[0], Exception):
            raise box[0]
        return box[0]

    def _call_in(self, vi: Path, fn, timeout: float = 90):
        """fn(the application that the VI belongs to), with the VI in memory. In the LabVIEW that lv started, that is the
        one of the .lvproj around it: VIs of the same name in two worktrees are then two VIs, where the main application
        takes the one it has in memory for both. The user's own LabVIEW opens the VI on its own, as do folders without a
        project. Fails rather than use a VI of another worktree: see lvproject.stand_in()."""
        folder = vi.parent

        def find(app):
            file = None if self.users else next(iter(sorted(lvproject.root(folder).glob("*.lvproj"))), None)
            place = None
            if file:
                same = lambda p: os.path.normcase(p.Path) == os.path.normcase(str(file))
                project = next(filter(same, app.AllProjects or ()), None)
                if project is None:
                    app._FlagAsMethod("OpenProject")
                    try:
                        project = app.OpenProject(str(file))
                    except Exception as e:
                        raise Fail(f"LabVIEW cannot open {file}: {_why(e)}") from None
                    self.projects.append(project)
                place = project.Application
                place._FlagAsMethod("GetVIReference")
            self.places[folder] = place

        def go(app):
            place = self.places[folder] or app
            if place is app:  # LabVIEW would keep the mix-up in the compiled code of this VI
                self._own(app, place, folder)
            v = _open(place, vi)  # noqa: F841  keeps it in memory until fn is done
            self._own(app, place, folder)
            return fn(place)
        if folder not in self.places:
            self._call(find)
        return self._call(go, timeout)

    def _own(self, app, place, folder: Path) -> None:
        """Fail when a VI from elsewhere is in memory that LabVIEW can take for one of the tree around this folder. In a
        project that comes from the compiled code that LabVIEW keeps for each VI, under its path, size and date: it has the
        paths of the subVIs, those of the other worktree if both were once open without a project."""
        names, paths = _ask(place, helper_vi("paths"), {}, "names", "paths")
        if p := lvproject.stand_in(zip(names or (), paths or (), strict=True), folder):
            raise Fail(f"LabVIEW has {p} in memory and can take it for a VI of the project around {folder}. " + (
                "Compiled code from an earlier mix-up does that: lv refresh --cache clears it, and LabVIEW compiles each VI again when it loads it. "
                "If it is still there then, a VI was saved with that path." if place is not app else
                "Close it in the LabVIEW that is open first." if self.users else "lv quit clears its memory."))

    def __exit__(self, *_):
        ours = self._ours()
        for _ in range(50 if ours else 0):  # the holder starts while the command works, so this is short
            if _held():
                STARTED.touch()
                break
            time.sleep(0.1)
        earlier = False
        if self.projects and _held():  # a project closes with its last reference
            PROJECTS.touch()
            for _ in range(100):
                if not PROJECTS.exists() or not _held():
                    break
                time.sleep(0.05)
            else:
                earlier = True
        self.jobs.put(None)
        self.thread.join(20)
        if ours and (not _held() or set(_windows(ours)) == {""}):  # the dialog of a VI that was stopped blocks the next command
            _quitting(ours)
        self.lock.close()
        if earlier:  # the hold() of an lv from before an update holds no projects: the next command starts a new one
            quit_kept()

    def release(self) -> None:
        """Make LabVIEW let go of the files it was last asked about, so that they can be deleted."""
        self._call(lambda app: None)

    def compile(self, vi: Path) -> None:
        """Compile the VI now, else it has unsaved changes when the user opens it."""
        self._call_in(vi, lambda app: _open(app, vi).ExecState and None)

    def clear_cache(self) -> None:
        """Empty LabVIEW's compiled object cache."""
        self._call(lambda app: (app._FlagAsMethod("ClearUserAndLVAddonsCompiledObjectCache"), app.ClearUserAndLVAddonsCompiledObjectCache()) and None)
        if sys.platform == "linux":     # that ended this LabVIEW, so nothing is in memory
            self.before = set()

    def layout(self, vi: Path, scene: lvlayout.Scene | None = None) -> tuple[lvlayout.Scene, lvdiagram.Geometry]:
        """What is on the diagram, and where LabVIEW draws each object and wire of it."""
        s = scene or lvlayout.scene(vi)
        return s, self.geometry(vi, s.uids())

    def geometry(self, vi: Path, uids: list[int]) -> lvdiagram.Geometry:
        """Where LabVIEW draws each of these. An object that it does not have under that uid is at 0,0 and has no size."""
        return self._geometry(vi, uids)

    def _geometry(self, vi, uids, place=None):
        """`place` is the project that holds the copy to ask, else the one that the VI belongs to."""
        helper = helper_vi("geometry")

        def go(app):
            got = _ask(place or app, helper, {"path": str(vi), "uids": uids}, "position", "size", "joints", "error")
            return {u: lvdiagram.Placed(p[0], p[1], s[0], s[1], [int(n) for n in re.findall(r"<Val>(-?\d+)</Val>", j)]) if not e[0] else lvdiagram.Placed(0, 0, 0, 0, [])
                    for u, p, s, j, e in zip(uids, *got)}
        return self._call(go) if place else self._call_in(vi, go)

    def arrange(self, vi: Path, steps: list[tuple[str, dict]]) -> None:
        """Run layout steps, (helper, its inputs), on the VI and save it."""
        helpers = [helper_vi(name) for name, _ in steps]

        def go(app):
            v = _open(app, vi)
            for h, (name, inputs) in zip(helpers, steps):
                failed, code, source = _ask(app, h, {"path": str(vi)} | {k: _variants(x) for k, x in inputs.items()}, "error")[0]
                if failed:
                    raise Fail(f"LabVIEW refuses {name} {inputs}: {code} {source}")
            v.SaveInstrument()
        self._call_in(vi, go)

    def edit(self, vi: Path, deletes: Iterable[int] = (), wires: Iterable[tuple[int, int]] = (), donor: Path | None = None,
             grafts: Iterable[tuple[int, int, tuple[int, int]]] = ()) -> None:
        """Change the diagram of the VI where it lies, and save it. In this order: delete the objects and wires
        `deletes`, move each of `grafts`, (its uid in the VI `donor`, the uid of the diagram it goes to, (x, y) there),
        in, and draw the `wires`, (terminal of the source, terminal of the sink). Every number is a uid of the heap.
        What the edit does not name keeps its uid and its place. The VI is saved also when LabVIEW refuses a step,
        because one that leaves memory changed asks to be saved: throw the file away then."""
        helper = helper_vi("edit")
        deletes, wires, grafts = list(deletes), list(wires), list(grafts)
        ends = list(dict.fromkeys(t for w in wires for t in w))

        def go(app):
            v = _open(app, vi)
            d = _open(app, donor) if donor else None
            failed, code, source = _ask(app, helper, {
                "path": str(vi), "from": str(donor or vi), "ends": ends, "deletes": deletes,
                "grafts": [g[0] for g in grafts], "owners": [g[1] for g in grafts],
                "places": _variants([[int(x), int(y)] for _, _, (x, y) in grafts]),
                "sources": [ends.index(a) for a, _ in wires], "sinks": [ends.index(b) for _, b in wires]}, "error")[0]
            v.SaveInstrument()
            if d is not None:
                d.SaveInstrument()
            if failed:
                raise Fail(f"LabVIEW refuses the edit: {code} {source}")
        self._call_in(vi, go)

    def describe(self, vi: Path, text: str) -> None:
        """Give the VI this description, the one of File > VI Properties > Documentation, and save it."""
        def go(app):
            v = _open(app, vi)
            v.Description = text
            v.SaveInstrument()
        self._call_in(vi, go)

    def panel_window(self, vi: Path, width: int, height: int) -> None:
        """Make the front panel window show this much of the panel."""
        def go(app):
            v = _open(app, vi)
            left, top = v.FPWinPanelBounds[:2]
            v.FPWinPanelBounds = left, top, left + width, top + height
            v.SaveInstrument()
        self._call_in(vi, go)

    def link(self, vi: Path, jobs: list[tuple[int, Path, str]]) -> list:
        """Make controls and constants instances of a typedef again. jobs: [(uid, .ctl, kind)]. Returns the errors."""
        helper = helper_vi("link")

        def go(app):
            v = _open(app, vi)
            held = [_open(app, ctl) for _, ctl, _ in jobs]  # one that leaves memory halfway asks to be saved
            got = [_ask(app, helper, {"path": str(vi), "uid": u, "ctl": str(ctl), "kind": kind}, "error")[0] for u, ctl, kind in jobs]
            v.SaveInstrument()
            del v, held
            return got
        got = self._call_in(vi, go)
        lvfile.new_size(vi)
        return got

    def busy(self, vi: Path) -> None:
        """Stop when the open LabVIEW holds the VI in a state that a write would destroy."""
        if why := next((c.busy for c in self.loaded([vi]) if c.busy), ""):
            raise Fail(f"{why} in LabVIEW, nothing written. " + ("Stop it there first." if "running" in why else
                       "Save it there, or drop the changes with lv refresh --discard."))

    def errors(self, vi: Path) -> list[str] | None:
        """None when LabVIEW would run the VI, else the lines of its Error List."""
        helper = helper_vi("errors")

        def ask(app):
            if _open(app, vi).ExecState != 0:
                return None
            names, notes, why = _ask(app, helper, {"path": str(vi)}, "errors", "details", "source")
            return list(dict.fromkeys(_unxml(v) for v in re.findall(r"<Val>(.*?)</Val>", names, re.S))) or [why or "broken, LabVIEW lists no reason"]
        return self._call_in(vi, ask)

    def see(self, vi: Path, panel: Path | None = None, diagram: Path | None = None) -> None:
        def go(app):
            v = _open(app, vi)
            with _panel(v):
                _print(v, panel, diagram)
        self._call_in(vi, go)

    def run(self, vi: Path, values: dict, outputs: list[str], charts: dict[str, str], seconds: float, png: Path | None) -> tuple[str, dict]:
        """(how it ended, values of the outputs). `charts` is name -> type."""
        helpers = {helper_vi("chart", TYPE=t) for t in charts.values()}

        def go(app):
            v = _open(app, vi)
            if v.ExecState > 1:
                raise Fail(f"{vi.name} is already running in the LabVIEW that is open")
            for k, x in values.items():
                _set(v, k, x)
            with _panel(v):
                start = time.perf_counter()
                v.Run(True)
                while (alive := v.ExecState > 1) and time.perf_counter() - start < seconds:
                    time.sleep(0.01)
                end = f"finished in {time.perf_counter() - start:.2f} s"
                if alive:
                    waits = "waiting in a dialog" if "" in _windows(_labview_pids()) else "still running"
                    end = f"{waits} after {seconds:g} s: read, then stopped"
                try:
                    got = {k: v.GetControlValue(k) for k in outputs}
                    for h in helpers:
                        names, data = _ask(app, h, {"path": str(vi)}, "names", "data")
                        got |= {n: value(x) for n, x in zip(names, data) if n in charts and "<Dimsize>0<" not in x[:200]}
                    if png:
                        _print(v, png)
                finally:
                    if alive:
                        v.Abort()
            return end, got
        return self._call_in(vi, go, seconds + 60)

    def loaded(self, vis: Iterable[Path], state=True) -> list[Loaded]:
        """The copies of these VIs that the user's LabVIEW has in memory. Without `state` nobody asks whether they are
        busy, which is faster."""
        if not self.before:
            return []
        want = {}
        for v in vis:
            want.setdefault(v.name.lower(), []).append(v)
        helper, edited, norm = helper_vi("unsaved"), helper_vi("edited"), lambda p: os.path.normcase(str(p))

        def go(app):
            unsaved = {norm(p) for p in _ask(app, helper, {}, "unsaved")[0] or ()} if state else set()

            def why(place, ref, v):
                if not state:
                    return ""
                if ref.ExecState > 1:
                    return "is running"
                if norm(v) not in unsaved:
                    return ""
                # a VI that LabVIEW compiled when it loaded it stays on that list, even after a save
                return "has unsaved changes" if _ask(place, edited, {"path": str(v)}, "edited")[0] else "recompiled"
            found = []
            for place in (app, *(p.Application for p in app.AllProjects or ())):
                place._FlagAsMethod("GetVIReference")
                for name in place.ExportedVIs or ():
                    for v in want.get(name.rpartition(":")[2].lower(), ()):
                        with contextlib.suppress(Fail):  # another file of that name is the one in memory
                            ref = _open(place, v)
                            if norm(ref.Path) == norm(v):
                                found.append(Loaded(v, why(place, ref, v), ref, place))
            return found
        return [c if c.busy != "recompiled" else c._replace(busy="has unsaved changes" if self._moved(c) else "") for c in self._call(go)]

    def _moved(self, loaded: Loaded) -> bool:
        """Is an object or wire of the copy in memory elsewhere than in its file? LabVIEW does not count a move by a
        script as an edit, so this looks for itself."""
        with working_copy(loaded.vi, "saved") as saved:
            try:
                _, at = self.layout(saved)
                return self._geometry(loaded.vi, list(at), loaded.place) != at
            finally:
                self.release()

    def reload(self, found: list[Loaded]) -> None:
        """Make LabVIEW read these copies from disk again. A reload puts the windows where the file says:
        lvswap makes it say where they are, and what still moved is put back here."""
        window, scroll = helper_vi("window"), helper_vi("scroll")

        def go(app):
            for v, _, ref, place in found:
                with _windows_kept(place, ref, v, window, scroll):
                    try:
                        # twice: the first load compiles, which LabVIEW counts as an unsaved change, the second takes it
                        # from the cache
                        ref.Revert()
                        ref.Revert()
                    except Exception as e:
                        raise Fail(f"LabVIEW did not reload {v.name}: {_why(e)}") from None
        self._call(go)

    def save_shown(self, found: list[Loaded], to: Path) -> bool:
        """Write what LabVIEW has in memory of the one of these with a window on the screen to another file. The VI keeps
        its file and its state. False when none has a window."""
        def go(app):
            for _, _, ref, _ in found:
                if _shown(ref):
                    ref._FlagAsMethod("SaveInstrument")
                    ref.SaveInstrument(str(to), True, False)  # a copy
                    return True
            return False
        return self._call(go)


def helper_vi(name: str, **places: str) -> Path:
    """One of the VIs in helpers/, composed when it is first needed. `places` fill the @NAME@s in its text. No VI of the
    user's has such a name: LabVIEW would take that one, when it is in memory."""
    src = ROOT / "helpers" / f"{name}.xml"
    vi = CACHE / ("lv-agent-" + name + ("-" + hashlib.sha1(repr(places).encode()).hexdigest()[:8] if places else "") + ".vi")
    if not vi.exists() or vi.stat().st_mtime < src.stat().st_mtime:
        CACHE.mkdir(parents=True, exist_ok=True)
        text = src.read_text(encoding="utf8")
        for k, x in places.items():
            text = text.replace(f"@{k}@", lvtext.attr(x))
        lvfile.compose(lvtext.from_compact(Compact(text), vi), vi)
    return vi


def _ask(app, helper, inputs, *outputs):
    h = _open(app, helper)
    for k, x in inputs.items():
        h.SetControlValue(k, x)
    h.Run(False)
    return [h.GetControlValue(k) for k in outputs]


def _shown(ref):
    """The handles of the VI's windows that are on the screen: panel, diagram."""
    if sys.platform != "win32":     # there is no window
        return []
    import ctypes
    with contextlib.suppress(Exception):  # a VI without a window has no handles to give
        return [h for h in (ref._FPWinOSWindow, ref._BDWinOSWindow) if h and ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(h))]
    return []


@contextlib.contextmanager
def _windows_kept(place, ref, vi, window, scroll):
    """While LabVIEW reloads a VI: put its panel and diagram windows back at the place, size and scroll position the
    user gave them, when the reload took other ones from the file. `window` and `scroll` are the helpers that read and
    set where the diagram is scrolled to."""
    if sys.platform != "win32":     # there is no window
        yield
        return
    import ctypes
    from ctypes import wintypes
    user = ctypes.windll.user32

    class Placement(ctypes.Structure):
        _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT), ("show", wintypes.UINT),
                    ("min", wintypes.POINT), ("max", wintypes.POINT), ("normal", wintypes.RECT)]

    def placed(h):
        p = Placement(length=ctypes.sizeof(Placement))
        user.GetWindowPlacement(wintypes.HWND(h), ctypes.byref(p))
        return p
    was = [(h, placed(h)) for h in _shown(ref)]
    if not was:
        yield
        return
    panel_at, diagram_at = ref.FPWinOrigin, _ask(place, window, {"path": str(vi)}, "origin")[0]
    try:
        yield
    finally:
        for h, p in was:
            if bytes(placed(h)) != bytes(p):
                p.show = {1: 4, 2: 7}.get(p.show, p.show)     # as it was shown, without making it the active window
                user.SetWindowPlacement(wintypes.HWND(h), ctypes.byref(p))
        with contextlib.suppress(Exception):
            if ref.FPWinOrigin != panel_at:
                ref.FPWinOrigin = panel_at
            if _ask(place, window, {"path": str(vi)}, "origin")[0] != diagram_at:
                _ask(place, scroll, {"path": str(vi), "origin": _variants(list(diagram_at))}, "error")


@contextlib.contextmanager
def _panel(v):
    """The panel in memory, hidden when it was closed. Without it a chart draws nothing."""
    closed = v.FPState == 2
    if closed:
        v.OpenFrontPanel(False, 3)
    try:
        yield
    finally:
        if closed:
            v.CloseFrontPanel()


def _print(v, panel=None, diagram=None):
    with tempfile.TemporaryDirectory() as tmp:
        v.PrintVIToHTML(os.path.join(tmp, "x.html"), False, 1, 0, 24, tmp)
        for end, to in (("p", panel), ("d", diagram)):
            if to:
                if not os.path.exists(os.path.join(tmp, f"x{end}.png")):
                    raise Fail("LabVIEW prints no diagram for this VI: it is a global, polymorphic, or its diagram is locked or removed")
                to.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(os.path.join(tmp, f"x{end}.png"), to)


def _why(e):
    """LabVIEW's own words in an ActiveX error."""
    info = getattr(e, "excepinfo", None)
    return info[2] if info else e


def _open(app, vi):
    try:
        v = app.GetVIReference(str(vi), "", False, 0)
    except Exception as e:
        raise Fail(f"LabVIEW cannot load {os.path.basename(str(vi))}: {_why(e)}") from None
    if os.path.normcase(v.Path) != os.path.normcase(str(vi)) and not (os.path.exists(v.Path) and os.path.samefile(v.Path, vi)):
        raise Fail(f"LabVIEW has another VI of that name in memory, {v.Path or 'not saved yet'}, and gives that one for {vi}. Close it there first.")
    v._FlagAsMethod("Run", "Abort", "SetControlValue", "GetControlValue", "OpenFrontPanel", "CloseFrontPanel", "PrintVIToHTML", "Revert", "SaveInstrument")
    return v


def _variants(x):
    """A list as an array of variants at every level, which is how LabVIEW takes a cluster."""
    if not isinstance(x, list) or sys.platform != "win32":
        return x
    import pythoncom
    from win32com.client import VARIANT
    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_VARIANT, [_variants(i) for i in x])


def _set(v, k, x):
    """Set a control and look whether it took the value: LabVIEW drops one of the wrong shape, often without an error."""
    if sys.platform == "win32":
        from pythoncom import com_error
    else:
        from lvlinux import com_error
    for form in (lambda y: y, _variants):
        try:
            v.SetControlValue(k, form(x))
        except (TypeError, com_error):
            continue
        if _same(x, v.GetControlValue(k)):
            return
    raise Fail(f"control '{k}' did not take {json.dumps(x)}, it holds {json.dumps(brief(v.GetControlValue(k)), default=str)}. "
               "Write a cluster as a list in the order of its type, an enum as its index.")


def _same(x, y):
    if isinstance(x, list):
        return isinstance(y, (list, tuple)) and len(x) == len(y) and all(map(_same, x, y))
    if isinstance(x, (int, float)) and isinstance(y, (int, float)):
        return abs(x - y) <= 1e-6 * max(1, abs(x))
    return str(x) == str(y)


def _unxml(s):
    return html.unescape(s).strip()


def value(xml: str):
    """A value out of LabVIEW's Flatten To XML."""
    def go(e):
        kids = [c for c in e if c.tag not in ("Name", "NumElts", "Dimsize", "Choice")]
        val = e.findtext("Val")
        if e.tag == "Array":
            dims = [int(d.text) for d in e.findall("Dimsize")]
            flat = [] if 0 in dims else [go(c) for c in kids]
            for n in reversed(dims[1:]):
                flat = [flat[i:i + n] for i in range(0, len(flat), n)]
            return flat
        if e.tag == "Cluster":
            return {c.findtext("Name") or str(i): go(c) for i, c in enumerate(kids)}
        if e.tag == "Boolean":
            return val == "1"
        if choices := [c.text for c in e.findall("Choice")]:
            return choices[int(val)] if int(val) < len(choices) else int(val)
        if val is None:
            return {c.findtext("Name") or str(i): go(c) for i, c in enumerate(kids)} if kids else (e.text or "")
        for number in (int, float):
            with contextlib.suppress(ValueError):
                return number(val)
        return val
    try:
        return go(ET.fromstring(xml))
    except (ET.ParseError, ValueError):
        return xml


def brief(x):
    """The same value with every long list cut to what an agent needs to see its shape."""
    if isinstance(x, dict):
        return {k: brief(v) for k, v in x.items()}
    if not isinstance(x, (list, tuple)):
        return x
    n = len(x)
    if n <= 24:
        return [brief(v) for v in x]
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in x):
        pick = [x[round(i * (n - 1) / 19)] for i in range(20)]
        return {"points": n, "min": min(x), "max": max(x), "mean": float(f"{sum(x) / n:.6g}"),
                "20 evenly spaced": [float(f"{v:.6g}") if isinstance(v, float) else v for v in pick]}
    return {"items": n, "first 5": [brief(v) for v in x[:5]], "last 5": [brief(v) for v in x[-5:]]}
