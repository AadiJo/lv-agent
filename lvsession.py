"""The LabVIEW that the commands drive, over ActiveX. One Session per command; everything here is a question to it or an
order, in terms of VI files: where is each object, why is this VI broken, take this file from disk again.

ActiveX references stay in this module. They live on the thread that made them, and LabVIEW keeps a VI file open for as
long as one is left: see Session.release().
"""
import contextlib
import copy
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

import lvfile
import lvlayout
import lvtext
from lvfile import CACHE, HERE, CannotRepack, Fail, drop, opened
from lvtext import Compact


Geometry = dict[int, tuple[int, int, int, int, list[int]]]  # uid -> x, y, width, height, the joints of a wire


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
    return pids


def is_open() -> bool:
    """Is any LabVIEW running?"""
    return bool(_labview_pids())


def _windows(pids):
    """Titles of the LabVIEW windows on the screen. A dialog of a running VI has none."""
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
    for pid in pids:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)


class Session:
    """One LabVIEW over ActiveX, on its own thread so that a hang has a deadline. It starts in the background as
    soon as the object exists, quits when the block ends, and never kills a LabVIEW it did not start. Commands that
    run at the same time take turns."""

    def __enter__(self) -> "Session":
        import msvcrt
        CACHE.mkdir(parents=True, exist_ok=True)
        self.lock = (CACHE / "lock").open("a+")
        for left in range(1200, -1, -1):
            try:
                self.lock.seek(0)
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if not left:
                    raise Fail("another lv command has been using LabVIEW for 5 minutes") from None
                time.sleep(0.25)
        # one that an earlier command started is on its way out: wait for it, it is not the user's
        mine = CACHE / "started"
        last = set(map(int, mine.read_text().split())) if mine.exists() else set()
        for _ in range(40):
            if not last & _labview_pids():
                break
            time.sleep(0.25)
        else:
            if not any(_windows(last)):  # no VI window on it, so nobody took it over
                _kill(last & _labview_pids())
        mine.unlink(missing_ok=True)
        self.before = _labview_pids()
        self.jobs = queue.Queue()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        return self

    def _loop(self):
        app = err = None
        up = threading.Event()
        threading.Thread(target=_off_taskbar, args=(self.before, up), daemon=True).start()
        try:
            base = HERE / "vendor" / "pywin32"
            sys.path[:0] = [str(base / "win32"), str(base / "win32" / "lib"), str(base)]
            os.add_dll_directory(str(base / "pywin32_system32"))
            import pythoncom
            import win32com.client
            pythoncom.CoInitialize()
            for left in range(20, -1, -1):  # refused while an earlier LabVIEW is still quitting
                try:
                    app = win32com.client.DispatchEx("LabVIEW.Application")
                    break
                except pythoncom.com_error:
                    if not left:
                        raise
                    time.sleep(0.5)
            app._FlagAsMethod("GetVIReference")
        except Exception as e:  # reported by the first job
            err = e
        up.set()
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
            del app
            pythoncom.CoUninitialize()

    def _call(self, fn, timeout: float = 90):
        box, done = [], threading.Event()
        self.jobs.put((fn, box, done))
        if not done.wait(timeout):
            ours = _labview_pids() - self.before
            _kill(ours)
            raise Fail(f"LabVIEW gave no answer in {timeout} s" + (", stopped it. " if ours else ". It is the user's own, left running. ")
                       + "It is usually behind a dialog: open LabVIEW by hand once and look (licence wizard, missing VI search).")
        if isinstance(box[0], Exception):
            raise box[0]
        return box[0]

    def __exit__(self, *_):
        ours = _labview_pids() - self.before
        (CACHE / "started").write_text(" ".join(map(str, ours)))
        self.jobs.put(None)
        self.thread.join(20)
        for _ in range(50):  # it is gone in about half a second, unless a dialog holds it
            titles = _windows(ours)
            # "": the dialog of a VI that was stopped. The other: LabVIEW converted VIs that were only loaded as callees.
            if {"", "Save changes? (Exit)"} & set(titles):
                _kill(ours)
            if titles or not ours & _labview_pids():
                break
            time.sleep(0.1)
        self.lock.close()

    def release(self) -> None:
        """Make LabVIEW let go of the files it was last asked about, so that they can be deleted."""
        self._call(lambda app: None)

    def compile(self, vi: Path) -> None:
        """Compile the VI now, else it has unsaved changes when the user opens it."""
        self._call(lambda app: _open(app, vi).ExecState and None)

    def clear_cache(self) -> None:
        """Empty LabVIEW's compiled object cache."""
        self._call(lambda app: (app._FlagAsMethod("ClearUserAndLVAddonsCompiledObjectCache"), app.ClearUserAndLVAddonsCompiledObjectCache()) and None)

    def layout(self, vi: Path, scene: lvlayout.Scene | None = None) -> tuple[lvlayout.Scene, Geometry]:
        """What is on the diagram, and where LabVIEW draws each object and wire of it."""
        s = scene or lvlayout.scene(vi)
        uids = [int(u) for u in lvtext.elements(s.root) if u.isdigit()]
        return s, self.geometry(vi, [*uids, *s.terminal.values(), *(w.uid for w in s.wires)])

    def geometry(self, vi: Path, uids: list[int]) -> Geometry:
        """Where LabVIEW draws each of these. An object that it does not have under that uid is at 0,0 and has no size."""
        return self._geometry(vi, uids)

    def _geometry(self, vi, uids, place=None):
        """`place` is the project that holds the copy to ask, else the VI as it is on its own."""
        helper = helper_vi("geometry")

        def go(app):
            got = _ask(place or app, helper, {"path": str(vi), "uids": uids}, "position", "size", "joints", "error")
            return {u: (*p, *s, [int(n) for n in re.findall(r"<Val>(-?\d+)</Val>", j)]) if not e[0] else (0, 0, 0, 0, [])
                    for u, p, s, j, e in zip(uids, *got)}
        return self._call(go)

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
        self._call(go)

    def panel_window(self, vi: Path, width: int, height: int) -> None:
        """Make the front panel window show this much of the panel."""
        def go(app):
            v = _open(app, vi)
            left, top = v.FPWinPanelBounds[:2]
            v.FPWinPanelBounds = left, top, left + width, top + height
            v.SaveInstrument()
        self._call(go)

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
        got = self._call(go)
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
        return self._call(ask)

    def see(self, vi: Path, panel: Path | None = None, diagram: Path | None = None) -> None:
        def go(app):
            v = _open(app, vi)
            with _panel(v):
                _print(v, panel, diagram)
        self._call(go)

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
        return self._call(go, seconds + 60)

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
        vi = loaded.vi
        saved = vi.with_name(f"{vi.stem}.lv-saved.vi")
        try:
            shutil.copyfile(vi, saved)
            _, at = self.layout(saved)
            return self._geometry(vi, list(at), loaded.place) != at
        finally:
            self.release()
            drop(saved)

    def reload(self, found: list[Loaded]) -> None:
        """Make LabVIEW read these copies from disk again. A reload puts the windows where the file says: `pin` makes
        the file say where they are, and what still moved is put back here."""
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

    def pin(self, draft: Path, found: list[Loaded]) -> None:
        """Give a draft the window place, size and scroll position of the copy that the user has open, so that the
        reload moves nothing on the screen. LabVIEW writes these into a copy of what it has in memory, and the draft
        takes them from there. A draft that cannot take them stays as it is."""
        live, pinned = (draft.with_name(f"{draft.stem.removesuffix('.lv-draft')}.lv-{n}.vi") for n in ("live", "pinned"))

        def save(app):
            for _, _, ref, _ in found:
                if _shown(ref):
                    ref._FlagAsMethod("SaveInstrument")
                    ref.SaveInstrument(str(live), True, False)  # a copy: the VI in memory keeps its file and its state
                    return True
        try:
            if self._call(save) and _windows_from(live, draft, pinned) and self.errors(pinned) == self.errors(draft):
                os.replace(pinned, draft)
        except Exception:
            pass
        finally:
            self.release()
            drop(live)
            drop(pinned)


def helper_vi(name: str, **places: str) -> Path:
    """One of the VIs in helpers/, composed when it is first needed. `places` fill the @NAME@s in its text."""
    src = HERE / "helpers" / f"{name}.xml"
    vi = CACHE / (name + ("-" + hashlib.sha1(repr(places).encode()).hexdigest()[:8] if places else "") + ".vi")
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
    import ctypes
    with contextlib.suppress(Exception):  # a VI without a window has no handles to give
        return [h for h in (ref._FPWinOSWindow, ref._BDWinOSWindow) if h and ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(h))]
    return []


def _windows_from(live, draft, to):
    """Write `draft` to `to` with what `live` says of its windows: where the panel and the diagram are on the screen,
    their size, how far they are scrolled, the scroll bars. False when the file cannot be written."""

    def take(ours, theirs, tags, before):
        for tag in tags:
            x, y = ours.find(tag), theirs.find(tag)
            if x is not None and y is not None:
                x.text = y.text
            elif y is not None:
                ours.insert(list(ours).index(ours.find(before)), copy.deepcopy(y))
            elif x is not None:
                ours.remove(x)
    with opened(draft) as new, opened(live) as shown:
        for ours, theirs in ((new.diagram, shown.diagram), (new.panel, shown.panel)):
            take(ours, theirs, ("winFlags", "pBounds", "origin"), "instrStyle")
            p, q = (r.find("root/paneHierarchy") for r in (ours, theirs))
            if p is not None and q is not None and p.get("class") == q.get("class") == "pane":
                take(p, q, ("bounds", "paneFlags", "origin"), "docBounds")
                was = {e.findtext("partID"): e for e in q.find("partsList")}
                for e in p.find("partsList"):  # the content and the scroll bars, which follow the size of the window
                    if e.findtext("partID") in ("28", "38", "39", "44") and (w := was.get(e.findtext("partID"))) is not None:
                        take(e, w, ("objFlags", "bounds"), "partID")
        try:
            new.save(to)
        except CannotRepack:
            return False
    return True


@contextlib.contextmanager
def _windows_kept(place, ref, vi, window, scroll):
    """While LabVIEW reloads a VI: put its panel and diagram windows back at the place, size and scroll position the
    user gave them, when the reload took other ones from the file. `window` and `scroll` are the helpers that read and
    set where the diagram is scrolled to."""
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
    v._FlagAsMethod("Run", "Abort", "SetControlValue", "GetControlValue", "OpenFrontPanel", "CloseFrontPanel", "PrintVIToHTML", "Revert", "SaveInstrument")
    return v


def _variants(x):
    """A list as an array of variants at every level, which is how LabVIEW takes a cluster."""
    if not isinstance(x, list):
        return x
    import pythoncom
    from win32com.client import VARIANT
    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_VARIANT, [_variants(i) for i in x])


def _set(v, k, x):
    """Set a control and look whether it took the value: LabVIEW drops one of the wrong shape, often without an error."""
    from pythoncom import com_error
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
