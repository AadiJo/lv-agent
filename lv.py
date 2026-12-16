"""lv: read, write, check and run LabVIEW VIs from a shell. Nothing stays running.

  lv read  X.vi|X.ctl... [--outline] [--under UID] [-o FILE]
                                                         VI -> compact AIXML; a .ctl -> its type
  lv write X.xml X.vi [Y.xml Y.vi ...] [--replace] [--no-check] [--relayout]
                                                         text -> VI. A new one is laid out. In an old one nothing
                                                         that is there moves; new code goes to the nearest free spot
                                                         beside what it is wired to, or where it says: near="UID" or
                                                         below="UID" on one new element places it and what is wired
                                                         to it. push="right" or push="down" on it makes the room:
                                                         what lies past it moves on, as with Ctrl+drag.
                                                         Constants and comments go in without a rebuild.
                                                         Notes tell what is left out, overlaps, or had to grow
  lv check X.vi|DIR...                                   does LabVIEW accept it, and if not, why
  lv run   X.vi ["control=json" ...] [--seconds N] [--probe UID[.TERMINAL]]... [--png FILE] [--data FILE]
                                                         run it, print indicators, charts and probes as JSON;
                                                         a VI still running after N s (30) is read, then stopped
  lv see   X.vi [--diagram | --under UID[,UID...] | --changed [--since REV]] [--mark UID[,UID...]] [-o FILE.png]
                                                         picture of the front panel, of the diagram, or of the piece
                                                         that holds these objects: a structure, a frame (shown even
                                                         when hidden), a node. --mark draws a red box around objects by hand,
                                                         --changed shows and marks what is new since the last commit
  lv layout X.vi ["OP ..." ...] [-o FILE.png]            where each object and wire is, what overlaps and what lies
                                                         outside its structure; or change it:
                                                         "space X,Y DX,DY"   Ctrl+drag, negative closes a gap
                                                         "move UID X,Y"      on the diagram, a control's terminal too
                                                         "panel UID X,Y"     a control on the front panel
                                                         "route WIRE [X | X,Y ...]"  automatic, or through these points
                                                         "clean"             LabVIEW's Clean Up Diagram
  lv refresh X.vi|DIR... [--discard] | --cache           make the LabVIEW the user has open reload files from disk
  lv find  TEXT...                                       terminals of a node, path and pane of a subVI
  lv grep  PATTERN [DIR|FILE...] [--files]               the lines of every VI and .ctl of the project that match
  lv diff  A.vi B.vi | [REV:]X.vi                        what changed, one line each; REV is a git commit or branch,
                                                         X.vi alone means since the last commit
  lv merge BASE.vi OURS.vi THEIRS.vi [-o M.vi] | X.vi    three-way merge into OURS, checked by LabVIEW; conflicts are
                                                         listed, not guessed. X.vi alone: the one git has in conflict

read, find, grep and diff never need LabVIEW. The others start it and quit it again; a LabVIEW the user already has
open is used as it is and is left open, and its windows stay where they are.
"""
import contextlib
import copy
import hashlib
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import queue
import time
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
VENDOR = HERE / "vendor" / "labview-mcp"
ENGINE = VENDOR / "scripts" / "aixml-pylabview"
CACHE = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "lv-agent"
LABVIEW = Path(r"C:\Program Files\National Instruments")
ADDONS = Path(r"C:\Program Files\NI\LVAddons")
BIG = 60_000  # characters; a read longer than this prints the outline instead

sys.path[:0] = [str(HERE), str(ENGINE), str(VENDOR / "scripts")]
os.environ.setdefault("LABVIEWMCP_TARGET_BITNESS", "64")
os.environ.setdefault("LABVIEWMCP_CACHE_DIR", str(CACHE))
import lvheap  # noqa: E402
import lvkeep  # noqa: E402
import lvtext  # noqa: E402
import worker  # noqa: E402

lvheap.run_pylabview = worker._inproc_pylabview  # no second python per VI, whoever extracts one


class Fail(Exception):
    """A message for the agent, printed without a traceback."""


class Usage(Exception):
    """The command line is wrong: why, in a few words. It is printed with what the command takes."""


def win(path):
    """A Windows path from what a shell hands over, /mnt/c/... from WSL included."""
    m = re.match(r"/(?:mnt/)?([a-zA-Z])(/.*)?$", path)
    return Path(f"{m[1]}:{m[2] or '/'}" if m else path).absolute()


# ---- the engine: labview-mcp's reader and composer, called in this process ------------------------------------------

def _attr(s):
    """Text for an XML attribute in double quotes."""
    return html.escape(s, quote=False).replace('"', "&quot;")


def _engine(module, argv):
    """Run the vendored script's main(argv). Returns (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = __import__(module).main(argv)
        except SystemExit as e:
            code = worker._exit_code(e)
        except Exception as e:  # a construct the engine trips over, worth one line and not a traceback
            import traceback  # here and below: slow to load, seldom needed
            at = traceback.extract_tb(e.__traceback__)[-1]
            print(f"{type(e).__name__}: {e} ({Path(at.filename).name}:{at.lineno})", file=err)
            code = 1
    return code or 0, out.getvalue(), err.getvalue()


def read_full(vi):
    if not vi.is_file():
        raise Fail(f"no such file: {vi}")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "o.xml"
        code, so, se = _engine("vi2aixml", [str(vi), str(out)])
        if code or not (out.exists() or so):
            raise Fail(f"cannot read {vi.name}: {(se or so).strip()[-600:]}")
        return out.read_text(encoding="utf8") if out.exists() else so


def compose(full_xml, vi, old=None, wishes=None, relayout=False):
    """Build the VI, laid out like the VI `old` where one is given, with the new objects where `wishes` say (see
    lvkeep.Keep). Returns (how it was laid out, what the composer had to leave out). When the old layout cannot be
    kept, the whole diagram is laid out anew only with `relayout`: that moves everything someone drew."""
    import aixml2vi
    why = None
    if old:
        try:
            aixml2vi.Composer.keep = lvkeep.Keep(old, wishes)
            return compose(full_xml, vi)
        except Exception as e:
            if "UNSUPPORTED" in str(e):
                raise
            if os.environ.get("LV_DEBUG"):
                import traceback
                traceback.print_exc()
            why = e
        finally:
            aixml2vi.Composer.keep = None
    aixml2vi.Composer.reserved = {int(u) for u in re.findall(r'\buid="(\d+)"', full_xml)}
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "in.xml"
        src.write_text(full_xml, encoding="utf8")
        code, so, se = _engine("aixml2vi", [str(src), str(vi)])
    if code or not vi.exists():
        lines = [l for l in se.splitlines() if l.strip()]
        why = [l for l in lines if "UNSUPPORTED" in l] or lines[-4:] or ["unknown reason"]
        raise Fail("cannot compose: " + "\n".join(why))
    if why and not relayout:                                  # the text is fine, it is the old layout that did not go in
        _drop(vi)
        raise Fail(f"cannot keep the layout of the old diagram ({type(why).__name__}: {str(why).strip()[:300]}), nothing written.\n"
                   "  lv write --relayout lays the whole diagram out anew: everything on it moves.")
    _new_size(vi)
    kept = [l.split(": ", 1)[1] for l in so.splitlines() if l.startswith("layout: ")]
    return ", ".join(kept) or "auto layout", [l for l in so.splitlines() if re.search(r"not composed|skipped comment|left off|no free spot", l)]


def _new_size(vi):
    """Pad the file so that its size differs from every version written in the last 100 s. LabVIEW's compiled object
    cache knows a VI by path, size and date, and takes dates within about 10 s as equal: without this an edited VI
    of the same size runs its old code. LabVIEW ignores the bytes after the resource file's end."""
    with vi.open("ab") as f:
        f.write(bytes((int(time.time() * 10) - f.tell()) % 1024))


def to_compact(full_xml, vi):
    """What an agent reads. Typedef paths become relative to the VI's folder."""
    def rel(m):
        path = m[1].replace(r"\5C", "\\")
        with contextlib.suppress(ValueError):
            short = os.path.relpath(path, vi.parent).replace("\\", "/")
            if len(short) < len(path):
                return f'ctl="{short}"'
        return f'ctl="{path}"'.replace("\\", "/")
    return re.sub(r'ctl="([^"]+)"', rel, lvtext.pack(full_xml))


def from_compact(text, vi):
    if m := re.search(r"array(?:\.\d)?\{array", text):
        raise Fail(f"'{m[0]}...': LabVIEW has no array of arrays. Two dimensions are array.2{{double}}, value [[1,2],[3,4]].")
    full = lambda m: 'ctl="' + os.path.normpath(vi.parent / m[1].replace(r"\5C", "\\")).replace("\\", r"\5C") + '"'
    return re.sub(r'ctl="([^"]+)"', full, lvtext.unpack(text))


# ---- LabVIEW, on demand ---------------------------------------------------------------------------------------------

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


def _full_speed():
    """Keep this process on the fast cores. After some 2 s Windows moves a program without a window of its own to the
    efficiency cores, which take twice as long."""
    import ctypes
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    # ProcessPowerThrottling: version 1, the execution speed is ours to say, and it is not throttled
    kernel.SetProcessInformation(ctypes.c_void_p(kernel.GetCurrentProcess()), 4, (ctypes.c_uint32 * 3)(1, 1, 0), 12)


def _kill(pids):
    for pid in pids:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)


class LabVIEW_:
    """One LabVIEW over ActiveX, on its own thread so that a hang has a deadline. It starts in the background as
    soon as the object exists, quits when the block ends, and never kills a LabVIEW it did not start. Commands that
    run at the same time take turns."""

    def __enter__(self):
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

    def call(self, fn, timeout=90):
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

    def geometry(self, vi, uids, place=None):
        """uid -> (x, y, width, height, joints). `place` is the project that holds the copy to ask, else the VI as it is
        on its own. An object that LabVIEW does not have under that uid is at 0,0 and has no size."""
        helper = _helper("geometry")

        def go(app):
            got = _ask(place or app, helper, {"path": str(vi), "uids": uids}, "position", "size", "joints", "error")
            return {u: (*p, *s, [int(n) for n in re.findall(r"<Val>(-?\d+)</Val>", j)]) if not e[0] else (0, 0, 0, 0, [])
                    for u, p, s, j, e in zip(uids, *got)}
        return self.call(go)

    def arrange(self, vi, steps):
        """Run layout steps, (helper, its inputs), on the VI and save it."""
        helpers = [_helper(name) for name, _ in steps]

        def go(app):
            v = _open(app, vi)
            for h, (name, inputs) in zip(helpers, steps):
                failed, code, source = _ask(app, h, {"path": str(vi)} | {k: _variants(x) for k, x in inputs.items()}, "error")[0]
                if failed:
                    raise Fail(f"LabVIEW refuses {name} {inputs}: {code} {source}")
            v.SaveInstrument()
        self.call(go)

    def panel_window(self, vi, width, height):
        """Make the front panel window show this much of the panel."""
        def go(app):
            v = _open(app, vi)
            left, top = v.FPWinPanelBounds[:2]
            v.FPWinPanelBounds = left, top, left + width, top + height
            v.SaveInstrument()
        self.call(go)

    def link(self, vi, jobs):
        """Make controls and constants instances of a typedef again. jobs: [(uid, .ctl, kind)]. Returns the errors."""
        helper = _helper("link")

        def go(app):
            v = _open(app, vi)
            held = [_open(app, ctl) for _, ctl, _ in jobs]  # one that leaves memory halfway asks to be saved
            got = [_ask(app, helper, {"path": str(vi), "uid": u, "ctl": str(ctl), "kind": kind}, "error")[0] for u, ctl, kind in jobs]
            v.SaveInstrument()
            del v, held
            return got
        got = self.call(go)
        _new_size(vi)
        return got

    def busy(self, vi):
        """Stop when the open LabVIEW holds the VI in a state that a write would destroy."""
        if self.before and (why := next((m[2] for m in self.in_memory([vi]) if m[2]), "")):
            raise Fail(f"{why} in LabVIEW, nothing written. " + ("Stop it there first." if "running" in why else
                       "Save it there, or drop the changes with lv refresh --discard."))

    def errors(self, vi):
        """None when LabVIEW would run the VI, else the lines of its Error List."""
        helper = _helper("errors")

        def ask(app):
            if _open(app, vi).ExecState != 0:
                return None
            names, notes, why = _ask(app, helper, {"path": str(vi)}, "errors", "details", "source")
            return list(dict.fromkeys(_unxml(v) for v in re.findall(r"<Val>(.*?)</Val>", names, re.S))) or [why or "broken, LabVIEW lists no reason"]
        return self.call(ask)

    def see(self, vi, panel=None, diagram=None):
        def go(app):
            v = _open(app, vi)
            with _panel(v):
                _print(v, panel, diagram)
        self.call(go)

    def run(self, vi, values, outputs, charts, seconds, png):
        """(how it ended, values of the outputs). `charts` is name -> type."""
        helpers = {_helper("chart", TYPE=t) for t in charts.values()}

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
                        got |= {n: _data(x) for n, x in zip(names, data) if n in charts and "<Dimsize>0<" not in x[:200]}
                    if png:
                        _print(v, png)
                finally:
                    if alive:
                        v.Abort()
            return end, got
        return self.call(go, seconds + 60)

    def in_memory(self, vis, state=True):
        """(vi, its reference there, why it must be left alone or "", where it is loaded) for each copy of the VIs that
        LabVIEW has loaded. A VI open from a project is another copy than the one opened on its own, and each copy is
        asked where it lives. Without `state` nobody asks why, which is faster."""
        want = {}
        for v in vis:
            want.setdefault(v.name.lower(), []).append(v)
        helper, edited, norm = _helper("unsaved"), _helper("edited"), lambda p: os.path.normcase(str(p))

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
                                found.append((v, ref, why(place, ref, v), place))
            return found
        return [(v, ref, why if why != "recompiled" else "has unsaved changes" if self._moved(v, place) else "", place)
                for v, ref, why, place in self.call(go)]

    def _moved(self, vi, place):
        """Is an object or wire of the copy in memory elsewhere than in its file? LabVIEW does not count a move by a
        script as an edit, so this looks for itself."""
        copy = vi.with_name(f"{vi.stem}.lv-saved.vi")
        try:
            shutil.copyfile(vi, copy)
            s, at = _layout(self, copy)
            return self.geometry(vi, list(at), place) != at
        finally:
            self.call(lambda app: None)  # LabVIEW has let go of the copy
            _drop(copy)

    def reload(self, found):
        """Make LabVIEW read these copies from disk again. A reload puts the windows where the file says: `pin` makes
        the file say where they are, and what still moved is put back here."""
        window, scroll = _helper("window"), _helper("scroll")

        def go(app):
            for v, ref, _, place in found:
                with _windows_kept(place, ref, v, window, scroll):
                    try:
                        # twice: the first load compiles, which LabVIEW counts as an unsaved change, the second takes it
                        # from the cache
                        ref.Revert()
                        ref.Revert()
                    except Exception as e:
                        raise Fail(f"LabVIEW did not reload {v.name}: {_why(e)}") from None
        self.call(go)

    def pin(self, draft, found):
        """Give a draft the window place, size and scroll position of the copy that the user has open, so that the
        reload moves nothing on the screen. LabVIEW writes these into a copy of what it has in memory, and the draft
        takes them from there. A draft that cannot take them stays as it is."""
        live, pinned = (draft.with_name(f"{draft.stem.removesuffix('.lv-draft')}.lv-{n}.vi") for n in ("live", "pinned"))

        def save(app):
            for _, ref, _, _ in found:
                if _shown(ref):
                    ref._FlagAsMethod("SaveInstrument")
                    ref.SaveInstrument(str(live), True, False)  # a copy: the VI in memory keeps its file and its state
                    return True
        try:
            if self.call(save) and _windows_from(live, draft, pinned) and self.errors(pinned) == self.errors(draft):
                os.replace(pinned, draft)
        except Exception:
            pass
        finally:
            self.call(lambda app: None)  # LabVIEW has let go of the copies
            _drop(live)
            _drop(pinned)


def _helper(name, **places):
    """One of the VIs in helpers/, composed when it is first needed. `places` fill the @NAME@s in its text."""
    src = HERE / "helpers" / f"{name}.xml"
    vi = CACHE / (name + ("-" + hashlib.sha1(repr(places).encode()).hexdigest()[:8] if places else "") + ".vi")
    if not vi.exists() or vi.stat().st_mtime < src.stat().st_mtime:
        CACHE.mkdir(parents=True, exist_ok=True)
        text = src.read_text(encoding="utf8")
        for k, x in places.items():
            text = text.replace(f"@{k}@", _attr(x))
        compose(from_compact(text, vi), vi)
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
    with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
        main, other = lvheap.extract(str(draft), a), lvheap.extract(str(live), b)
        for heap in ("_BDHb.xml", "_FPHb.xml"):
            tree, theirs = ET.parse(main[:-4] + heap), ET.parse(other[:-4] + heap).getroot()
            ours = tree.getroot()
            take(ours, theirs, ("winFlags", "pBounds", "origin"), "instrStyle")
            p, q = (r.find("root/paneHierarchy") for r in (ours, theirs))
            if p is not None and q is not None and p.get("class") == q.get("class") == "pane":
                take(p, q, ("bounds", "paneFlags", "origin"), "docBounds")
                was = {e.findtext("partID"): e for e in q.find("partsList")}
                for e in p.find("partsList"):  # the content and the scroll bars, which follow the size of the window
                    if e.findtext("partID") in ("28", "38", "39", "44") and (w := was.get(e.findtext("partID"))) is not None:
                        take(e, w, ("objFlags", "bounds"), "partID")
            tree.write(main[:-4] + heap, encoding="utf-8", xml_declaration=True)
        try:
            lvheap.rebuild(main, str(to))
        except RuntimeError:  # pylabview cannot repack every VI it can unpack
            return False
    _new_size(to)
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


def _drop(f):
    """Delete a working copy. A LabVIEW that just died holds on to it for a moment; that must not hide why it died."""
    for _ in range(25):
        try:
            return f.unlink(missing_ok=True)
        except PermissionError:
            time.sleep(0.2)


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
    raise Fail(f"control '{k}' did not take {json.dumps(x)}, it holds {json.dumps(_brief(v.GetControlValue(k)), default=str)}. "
               "Write a cluster as a list in the order of its type, an enum as its index.")


def _same(x, y):
    if isinstance(x, list):
        return isinstance(y, (list, tuple)) and len(x) == len(y) and all(map(_same, x, y))
    if isinstance(x, (int, float)) and isinstance(y, (int, float)):
        return abs(x - y) <= 1e-6 * max(1, abs(x))
    return str(x) == str(y)


def _unxml(s):
    return html.unescape(s).strip()


def _data(xml):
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


def _brief(x):
    """The same value with every long list cut to what an agent needs to see its shape."""
    if isinstance(x, dict):
        return {k: _brief(v) for k, v in x.items()}
    if not isinstance(x, (list, tuple)):
        return x
    n = len(x)
    if n <= 24:
        return [_brief(v) for v in x]
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in x):
        pick = [x[round(i * (n - 1) / 19)] for i in range(20)]
        return {"points": n, "min": min(x), "max": max(x), "mean": float(f"{sum(x) / n:.6g}"),
                "20 evenly spaced": [float(f"{v:.6g}") if isinstance(v, float) else v for v in pick]}
    return {"items": n, "first 5": [_brief(v) for v in x[:5]], "last 5": [_brief(v) for v in x[-5:]]}


# ---- commands -------------------------------------------------------------------------------------------------------

def outline(root):
    """Panel, structures and calls, with uids to pass to --under. Primitives are only counted."""
    lines = []

    def size(e):
        return sum(1 for x in e.iter() if x.get("uid")) - 1

    def go(e, depth):
        prims = 0
        for c in e:
            pad, u = " " * depth, c.get("uid")
            if c.tag in ("Control", "Indicator"):
                lines.append(f"{pad}{c.tag} {c.get('_name')}: {(c.get('type') or '')[:60]} #{u}")
            elif c.tag == "Call":
                lines.append(f"{pad}Call {c.get('target')} #{u}")
            elif len(c) and c.tag != "ShiftReg":
                label = c.get("label") or ""
                lines.append(f"{pad}{c.get('_name') or c.tag}{' ' + c.get('selector') if c.get('selector') else ''}"
                             f"{' -- ' + label if label else ''} #{u} ({size(c)} elements)")
                go(c, depth + 1)
            elif c.tag == "Node":
                prims += 1
        if prims:
            lines.append(f"{' ' * depth}+ {prims} primitives")
    go(root, 0)
    return "\n".join(lines)


def _ctl_text(ctl):
    """A type definition as text: the type that its users get."""
    import vi2aixml
    if not ctl.is_file():
        raise Fail(f"no such file: {ctl}")
    tree, _, why = vi2aixml._ctl_typedef(str(ctl))
    if tree is None or not (kind := vi2aixml.aixml_type(tree)):
        raise Fail(f"cannot read {ctl.name}: {why or 'it is a custom control and no type definition, it gives its users no type'}")
    return f'<Typedef _name="{_attr(ctl.name)}" type="{_attr(kind)}"/>\n'


def _text(p):
    """What an agent reads of a file: a VI as compact AIXML, a .ctl as the type it defines."""
    return _ctl_text(p) if p.suffix.lower() == ".ctl" else to_compact(read_full(p), p)


def cmd_read(paths, opt):
    for p in map(win, paths):
        text = _text(p)
        root = ET.fromstring(text)
        if opt.get("-o"):
            win(opt["-o"]).write_text(text, encoding="utf8")
            print(f"{opt['-o']}: {len(text)} characters")
            if len(text) > BIG:
                print(outline(root))
            continue
        if u := opt.get("--under"):
            el = next((e for e in root.iter() if e.get("uid") == u), None)
            if el is None:
                raise Fail(f"no element with uid {u} in {p.name}")
            types = [t for t in root.findall("Type") if f'"${t.get("id")}"' in ET.tostring(el, encoding="unicode")]
            text = "".join(ET.tostring(x, encoding="unicode") for x in (*types, el))
        elif opt.get("--outline") or len(text) > BIG:
            if not opt.get("--outline"):
                print(f"# {p.name} is {len(text)} characters, this is its outline. Read a part with --under UID, or all of it with -o FILE.")
            text = outline(root)
        if len(paths) > 1:
            print(f"# {p}")
        print(text.rstrip())


def _elements(root):
    return {e.get("uid"): e for e in root.iter() if e.get("uid")}


def _only_constants(old, new):
    """The constants whose value changed, when nothing else did. None otherwise."""
    a, b = ([e for e in ET.fromstring(lvtext.pack(t)).iter()] for t in (old, new))
    if len(a) != len(b):
        return None
    changed = []
    for x, y in zip(a, b):
        if (x.tag, (x.text or "").strip()) != (y.tag, (y.text or "").strip()):
            return None
        if x.attrib != y.attrib:
            if x.tag != "Constant" or {k: v for k, v in x.items() if k != "value"} != {k: v for k, v in y.items() if k != "value"}:
                return None
            changed.append(y)
    return changed


def patch_constants(vi, changed, new_xml, out):
    """Write new constant values into a copy of the VI and touch nothing else, so the layout stays as drawn.
    False when one of them cannot be found or encoded; the caller then rebuilds."""
    import aixml2vi
    full = _elements(ET.fromstring(lvtext.PI.sub("", new_xml)))
    with tempfile.TemporaryDirectory() as tmp:
        main = lvheap.extract(str(vi), tmp)
        heap = main[:-4] + "_BDHb.xml"
        tree = ET.parse(heap)
        by_uid = {}
        for dco in tree.getroot().iter("dco"):
            ddo = dco.find("ddo")
            if dco.get("class") == "bDConstDCO" and ddo is not None:
                for u in (dco.get("uid"), ddo.get("uid")):
                    by_uid.setdefault(u, []).append(dco)
        for c in changed:
            e = full[c.get("uid")]
            hit = by_uid.get(e.get("uid"), [])
            if len(hit) != 1 or hit[0].find("ConstValue") is None:
                return False
            try:
                t = aixml2vi.type_tree(e.get("type"), label=e.get("_name") or None, constant=True)
                hit[0].find("ConstValue").text = aixml2vi.const_value(t, e.get("value"))
            except Exception:
                return False
        tree.write(heap, encoding="utf-8", xml_declaration=True)
        try:
            lvheap.rebuild(main, str(out))
        except RuntimeError:  # pylabview cannot repack every VI it can unpack
            out.unlink(missing_ok=True)
            return False
    values = {u: e.get("value") for u, e in _elements(ET.fromstring(lvtext.PI.sub("", read_full(out)))).items()}
    _new_size(out)
    return all(values.get(c.get("uid")) == full[c.get("uid")].get("value") for c in changed)


TAG = re.compile(r'<(\w+)((?:\s+[\w:.-]+="[^"]*")*)\s*/?>')
WISH = re.compile(r'\s+(near|below|push)="([^"]*)"')


def _wishes(text, have, comments=False):
    """Take near="UID", below="UID" and push="right" or "down" off the elements that are not comments, or with
    `comments` off the comments: (the text, {uid: ("near", "below" or None, UID or None, the push or None)} for those
    of them that the old VI, which has the uids `have`, does not hold, the uids of those that it holds).
    One on an object that is there already says nothing: lv layout moves those."""
    found, there = {}, []

    def tag(m):
        said = dict(WISH.findall(m[2]))
        if (m[1] == "FreeLabel") != comments or not said:
            return m[0]
        uid = re.search(r'\buid="([^"]*)"', m[2])
        which = next((k for k in ("below", "near") if k in said), None)
        if uid and uid[1] not in have:
            found[uid[1]] = which, said.get(which), said.get("push")
        elif uid:
            there.append(uid[1])
        else:
            raise Fail(f'<{m[1]}> with {" ".join(f"{k}=" for k in said)} needs a uid of its own, one that lv read does not show.')
        return m[0].replace(m[2], WISH.sub("", m[2]))
    return TAG.sub(tag, text), found, there


def _numbered(text):
    """Give each comment without a uid one that is free: the checks after a rebuild find an object by its uid."""
    top = max([int(u) for u in re.findall(r'\buid="(\d+)"', text)] + [0])
    count = iter(range(top + 1, top + 1 + text.count("<FreeLabel")))
    return re.sub(r"<FreeLabel\b(?![^>]*\buid=)", lambda m: f'<FreeLabel uid="{next(count)}"', text)


def _comments(text):
    """(the document without its comments, the comments). Each comment has its uid_parent."""
    root = ET.fromstring(lvtext.PI.sub("", text).strip())
    found = [(p, e) for p in root.iter() for e in p.findall("FreeLabel")]
    for p, e in found:
        p.remove(e)
    return ET.tostring(root, encoding="unicode"), [e for _, e in found]


def _only_comments(old, new):
    """(constants with a new value, comments added, comments with new words, uids of comments removed) when the edit
    is nothing but that. None otherwise, and for a comment with an arrow that comes, goes or moves."""
    (a, was), (b, now) = _comments(old), _comments(new)
    constants = _only_constants(a, b)
    if constants is None:
        return None
    was, added, reworded = {e.get("uid"): e for e in was}, [], []
    for e in now:
        o = was.pop(e.get("uid"), None)
        if o is None:
            if e.get("about"):
                return None
            added.append(e)
        elif e.get("near") is None and (o.get("uid_parent"), o.get("about")) != (e.get("uid_parent"), e.get("about")):
            return None
        elif o.get("comment") != e.get("comment"):
            reworded.append(e)
    if any(o.get("about") for o in was.values()):
        return None
    return constants, added, reworded, list(was)


def _comment_size(comment):
    """(height, width) of the box LabVIEW needs for the text: it does not grow a box that is too small."""
    import aixml2vi
    lines = aixml2vi.unescape(comment or "").split("\n")
    return 16 * len(lines) + 2, 6 * max(len(l) for l in lines) + 10


def _spots(lv, vi, added):
    """Where each new comment goes: [(element, uid of its diagram in the heap, (top, left) in that diagram, x, y on
    the whole diagram, what it is beside, a note or None)]. One with near="UID" goes to the nearest free spot beside
    that object, in the diagram of that object; when that is a frame too small for it, beside the structure. One
    without goes above all the code, or in a structure to the first free spot.
    None when a diagram is empty or has no room: the caller then rebuilds, and that grows the structure."""
    import lvlayout
    from collections import Counter
    s, at = _layout(lv, vi)
    heap = lvlayout._heap(vi)
    known = lambda u: heap.full.get(str(s.terminal.get(u, u)))
    rooms = {r.diagram: r for r in lvlayout.rooms(vi, s, at)}
    holder = {d.get("uid"): e.get("uid") for e in heap.full.values() for d in e.findall("diagramList/*")}
    thing = lambda d, u: next((t[2] for t in rooms[d].things if t[0] == u), None) if d in rooms else None
    busy, start, out = {}, {}, []
    for el in added:
        if not (el.get("comment") or "").strip():
            raise Fail("a FreeLabel needs a comment=")
        below = el.get("below")
        near, parent, anchor, note = el.get("near") or below, heap.full.get(el.get("uid_parent")), None, None
        if near:
            if known(near) is None or heap.home.get(known(near).get("uid"), (None,))[0] is None:
                raise Fail(f'near="{near}": no element {near} on the diagram. Take the uid from lv read. '
                           "A comment beside code that is new too goes in the same write without a near=, then lv layout moves it.")
            d = heap.home[known(near).get("uid")][0].get("uid")
            anchor = thing(d, near)
            if not anchor:
                raise Fail(f'near="{near}": #{near} is a tunnel or a frame. Name a node, a constant, a terminal or a whole structure.')
        elif el.get("uid_parent") == "root":
            d = str(s.diagram)
        elif parent is not None and parent.get("class") == "diag":
            d = parent.get("uid")
        elif parent is not None and len(parent.findall("diagramList/*")) == 1:
            d = parent.find("diagramList/*").get("uid")
        else:
            raise Fail("a FreeLabel goes at the top level, in a loop, or in one frame of a case, event or sequence structure")
        h, w = _comment_size(el.get("comment"))
        while True:
            room = rooms.get(d)
            if not room:
                return None
            if d not in busy:
                busy[d] = [t[2] for t in room.things] + [p for wire, _ in room.wires for p in lvlayout._pieces(at[wire.uid][4])]
                # LabVIEW's pixels count from elsewhere than the heap's: an object that has both says by how much
                both = [known(u) for u, name, _ in room.things if not name.startswith("the label of")]
                start[d] = Counter((at[int(o.get("uid"))][1] - lvkeep.rect(o)[0], at[int(o.get("uid"))][0] - lvkeep.rect(o)[1])
                                   for o in both).most_common(1)[0][0]
            inside = lambda y, x: not room.walls or (room.walls[0] + 24 <= y and room.walls[1] + 12 <= x
                                                    and y + h <= room.walls[2] - 12 and x + w <= room.walls[3] - 12)
            free = lambda y, x: not any(lvkeep.hits((y, x, y + h, x + w), b, 4) for b in busy[d])
            if anchor:
                t, l, b, r = anchor
                steps = range(0, 246, 6)
                ys = sorted({v for k in steps for v in (t - h - 8 - k, b + 8 + k, t + k, t - k)})
                xs = sorted({v for k in steps for v in (l - w - 8 - k, r + 8 + k, l + k, l - k)})

                def far(p):                                   # the gap to the object, then how far out of line with it
                    dy, dx = max(t - p[0] - h, p[0] - b, 0), max(l - p[1] - w, p[1] - r, 0)
                    return dy + dx + (abs(p[1] - l) if dx == 0 else abs(p[0] - t)) / 2 + (p[0] > t) + (32768 if below and p[0] < b else 0)
                spots = sorted(((y, x) for y in ys for x in xs if inside(y, x) and not lvkeep.hits((y, x, y + h, x + w), anchor, 8)), key=far)
                spot = next((p for p in spots if free(*p)), None)
                if not spots and d in holder and thing(heap.home[holder[d]][0].get("uid"), holder[d]):
                    note = f"the frame of #{el.get('near')} is too small for the comment, it is beside structure #{holder[d]}"
                    near, d = holder[d], heap.home[holder[d]][0].get("uid")
                    anchor = thing(d, near)
                    continue
                if not spot and spots:
                    spot, note = spots[0], f"no free spot within 240 px of #{near}: the comment lies on something. lv layout moves it."
            elif room.walls:
                spot = next(((y, x) for y in range(room.walls[0] + 24, room.walls[2], 6) for x in range(room.walls[1] + 12, room.walls[3], 6)
                             if inside(y, x) and free(y, x)), None)
            else:
                spot = min(b[0] for b in busy[d]) - h - 12, min(b[1] for b in busy[d])
            break
        if not spot:
            return None
        busy[d].append((*spot, spot[0] + h, spot[1] + w))
        out.append((el, d, (spot[0] - start[d][0], spot[1] - start[d][1]), spot[1], spot[0], near, note))
    return out


def patch_comments(lv, vi, added, reworded, removed, out):
    """Add, reword and remove diagram comments in a copy of the VI and touch nothing else, so the layout stays as
    drawn. Returns (what it did, notes), or None when it cannot."""
    import aixml2vi
    spots = _spots(lv, vi, added) if added else []
    if spots is None:
        return None
    did, notes, want = [], [n for *_, n in spots if n], {}
    with tempfile.TemporaryDirectory() as tmp:
        main = lvheap.extract(str(vi), tmp)
        path = main[:-4] + "_BDHb.xml"
        tree = ET.parse(path)
        heap = lvkeep.Heap(tree.getroot())
        plane = {c: z for z in tree.getroot().iter("zPlaneList") for c in z}
        uid = max(int(u) for f in (path, main[:-4] + "_FPHb.xml") for u in re.findall(r'\buid="(\d+)"', Path(f).read_text(encoding="utf8", errors="replace")))
        text = lambda e: '"%s"' % lvheap.lv_text(aixml2vi.unescape(e.get("comment")))
        for e in reworded:
            lab = heap.full.get(e.get("uid"))
            if lab is None or lab.find("textRec/text") is None or lab.find("bounds") is None:
                return None
            t, l, b, r = lvkeep.rect(lab)
            lab.find("textRec/text").text = text(e)
            if b > t and r > l:                               # any other box LabVIEW sizes to its text when it loads
                h, w = _comment_size(e.get("comment"))
                lvkeep.put(lab, (t, l, t + h, l + w))
            want[e.get("uid")] = e.get("comment")
        for u in removed:
            lab = heap.full.get(u)
            if lab is None or lab not in plane or lab.find("attachment") is not None:
                return None
            plane[lab].remove(lab)
            plane[lab].set("elements", str(len(plane[lab])))
            want[u] = None
        for e, d, (top, left), x, y, near, _ in spots:
            z = heap.full[d].find("zPlaneList")
            if z is None:
                return None
            uid += 1
            h, w = _comment_size(e.get("comment"))
            lab = ET.Element("SL__arrayElement", {"class": "label", "uid": str(uid)})
            ET.SubElement(lab, "objFlags").text = aixml2vi.Composer.LABEL_FLAGS
            ET.SubElement(lab, "howGrow").text = "240"
            ET.SubElement(lab, "bounds").text = lvheap.fmt_bounds((top, left, top + h, left + w))
            ET.SubElement(ET.SubElement(lab, "image", {"class": "Image"}), "ImageResID").text = "-619"
            ET.SubElement(lab, "bgColor").text = aixml2vi.Composer.LABEL_COLOUR
            rec = ET.SubElement(lab, "textRec", {"class": "textHair"})
            ET.SubElement(rec, "mode").text = aixml2vi.Composer.LABEL_MODE
            ET.SubElement(rec, "text").text = text(e)
            ET.SubElement(rec, "bgColor").text = aixml2vi.Composer.LABEL_COLOUR
            z.insert(0, lab)                                  # z-order runs newest first
            z.set("elements", str(len(z)))
            want[str(uid)] = e.get("comment")
            did.append(f"comment #{uid} added" + (f" near #{near}" if near else "") + f" at {x},{y}")
        tree.write(path, encoding="utf-8", xml_declaration=True)
        try:
            lvheap.rebuild(main, str(out))
        except RuntimeError:                                  # pylabview cannot repack every VI it can unpack
            out.unlink(missing_ok=True)
            return None
    got = {e.get("uid"): e.get("comment") for e in _comments(read_full(out))[1]}
    if any(got.get(u) != c for u, c in want.items()):
        out.unlink(missing_ok=True)
        return None
    _new_size(out)
    did += [f"{len(n)} comment(s) {what}" for n, what in ((reworded, "reworded"), (removed, "removed")) if n]
    return ", ".join(did), notes


def _in_place(lv, v, edit, new, draft):
    """Make the draft from the VI with nothing but the changed constants and comments patched in. Returns (what was
    done, notes), or None when that cannot be done: the caller then rebuilds the diagram."""
    changed, *comments = edit
    did, notes, with_comments = [], [], draft.with_name(f"{v.stem}.lv-draft3.vi")
    if changed:
        if not patch_constants(v, changed, new, draft):
            return None
        did.append(f"{len(changed)} constant(s) changed")
    if any(comments):
        done = lv and patch_comments(lv, draft if changed else v, *comments, with_comments)
        if not done:
            _drop(draft)
            return None
        os.replace(with_comments, draft)
        did, notes = did + [done[0]], done[1]
    return ", ".join(did) + " in place, layout kept", notes


def _trailers(old_xml, new_xml):
    """The settings AIXML has no element for (reentrancy, window, pane pattern, link paths), from the VI replaced."""
    uids = set(_elements(ET.fromstring(new_xml)))
    keep = [p.strip() for p in lvtext.PI.findall(old_xml) if not (m := re.search(r'\buid="(\d+)"', p)) or m[1] in uids]
    return new_xml.rstrip() + "\n" + "\n".join(keep) + "\n"


def _relink(lv, wanted, draft):
    """Have LabVIEW put back the typedef links that the composer cannot write: a typedef in a typedef, an array, a
    member of a library. Returns (notes, uids that LabVIEW replaced by a linked object)."""
    import aixml2vi
    have, jobs = _elements(ET.fromstring(lvtext.PI.sub("", read_full(draft)))), []
    for u, e in _elements(ET.fromstring(lvtext.PI.sub("", wanted))).items():
        if e.get("ctl") and u in have and not have[u].get("ctl"):
            ctl = Path(e.get("ctl").replace(r"\5C", "\\"))
            defined = aixml2vi.ctl_typedef(str(ctl))[0]
            whole = defined is not None and defined.find("TypeDesc").get("Type") == "Array"
            kind = "constant" if e.tag == "Constant" else "element" if have[u].get("type", "").startswith("array") and not whole else "control"
            jobs.append((e, ctl, kind))
    if not jobs:
        return [], set()
    if not lv:
        return [f"{e.tag} {e.get('_name')} {e.get('uid')} is no longer linked to {ctl.name}: only LabVIEW can do that, write without --no-check" for e, ctl, _ in jobs], set()
    got = lv.link(draft, [(int(e.get("uid")), ctl, kind) for e, ctl, kind in jobs])
    return [f"{e.tag} {e.get('_name')} {e.get('uid')} is NOT linked to {ctl.name}: {code} {source.splitlines()[0]}"
            for (e, ctl, _), (failed, code, source) in zip(jobs, got) if failed], {e.get("uid") for e, _, _ in jobs}


def _settle(lv, draft):
    """LabVIEW makes each call of a malleable VI (.vim) anew when it loads a diagram that was rebuilt, and gives it a
    uid of its own: the file and LabVIEW then know the call by different numbers, so lv layout finds no such object and
    LabVIEW's next save changes the text. Here LabVIEW saves the draft once, and the calls get the uids of the text
    back, in the heap and in the link table that names them. Returns the file to go on with: the draft as it was when
    that does not come out as the same code."""
    saved = draft.with_name(draft.name.replace(".lv-draft", ".lv-draft2"))
    shutil.copyfile(draft, saved)
    try:
        lv.arrange(saved, [])
        a, b = (list(ET.fromstring(lvtext.PI.sub("", read_full(f))).iter()) for f in (draft, saved))
        back = {y.get("uid"): x.get("uid") for x, y in zip(a, b) if x.get("uid") != y.get("uid")}
        if len(a) != len(b) or not back or not all((u or "").isdigit() for pair in back.items() for u in pair):
            return draft
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(lvheap.extract(str(saved), tmp))
            heap = main.with_name(main.stem + "_BDHb.xml")
            text, links = heap.read_text(encoding="utf8"), main.read_text(encoding="utf8")
            if any(f'uid="{u}"' in text for u in back.values()):
                return draft
            heap.write_text(re.sub(r'uid="(\d+)"', lambda m: f'uid="{back.get(m[1], m[1])}"', text), encoding="utf8")
            start, end = links.index("<LIbd"), links.index("</LIbd>")
            named = lambda m: f"<Offset>0x{int(back.get(str(int(m[1], 16)), int(m[1], 16))):04X}</Offset>"
            main.write_text(links[:start] + re.sub(r"<Offset>0x([0-9A-Fa-f]+)</Offset>", named, links[start:end]) + links[end:], encoding="utf8")
            lvheap.rebuild(str(main), str(saved))
        _new_size(saved)
        if _code(saved) == _code(draft) and not lv.errors(saved):
            _drop(draft)
            draft, saved = saved, draft
    except (Fail, RuntimeError, ValueError, OSError):         # the draft is good as it is, only its uids are not LabVIEW's
        if os.environ.get("LV_DEBUG"):
            import traceback
            traceback.print_exc()
    finally:
        _drop(saved)
    return draft


def _leftovers(v):
    """Clear away what a write of this VI left beside it when it was stopped halfway: its working copies, and the VI
    itself put back when the stop came in the middle of the swap."""
    old = v.with_name(f"{v.stem}.lv-old")
    if old.exists() and not v.exists():
        os.replace(old, v)
    for end in ("lv-old", "lv-draft.vi", "lv-draft2.vi", "lv-draft3.vi", "lv-live.vi", "lv-pinned.vi"):
        _drop(v.with_name(f"{v.stem}.{end}"))


def _lost(wanted, draft, relinked=()):
    """Objects and wires of the text that the file does not have."""
    import lvmerge
    if re.search(r'\buid="[^"]*[^0-9"]', wanted):  # named by the author: the file has numbers, nothing to compare by
        return []
    said = [c.split(" ", 1)[1] for c in lvmerge.changes(wanted, read_full(draft))
            if re.match(r"- (?!<|Event )|~ .*: (input .*|type|ctl|mode|concat) .* -> ", c)
            and not any(re.search(rf'(Control|Indicator|Constant)( "[^"]*")? {u}\b', c) for u in relinked)]
    return [f"NOT in the file: {c}" for c in said[:10]] + ([f"... and {len(said) - 10} more"] if len(said) > 10 else [])


def _callers(vi):
    """VIs of the project (the folder with the .lvproj, else the VI's own) that name this one in their link table."""
    root = next((d for d in list(vi.parents)[:6] if any(d.glob("*.lvproj"))), vi.parent)
    name = vi.name.encode("mbcs", "replace")
    return [f for f in root.rglob("*.vi") if f != vi and ".lv-draft" not in f.name and name in f.read_bytes()]


def _is_global(vi):
    import aixml2vi
    el = lvheap.Bundle(aixml2vi._extract_callee(str(vi))).main.find("LVSR/Section/Instrument")
    return el is not None and el.get("Type") == "Global"


def _swap(lv, draft, v):
    """Put the draft in place. When that breaks a VI that calls this one, put the old file back."""
    callers = [c for c in _callers(v) if lv.errors(c) is None]
    found = lv.in_memory([v], state=False) if lv.before else []
    reload = lambda: lv.reload(found)
    lv.pin(draft, found)
    old = v.with_name(f"{v.stem}.lv-old")
    os.replace(v, old)
    try:
        os.replace(draft, v)
        reload()
        broken = {c.name: e for c in callers if (e := lv.errors(c))}
        if broken:
            raise Fail("it would break its callers, nothing written:\n  " + "\n  ".join(f"{n}: {'; '.join(e[:3])}" for n, e in broken.items()))
    except BaseException:
        os.replace(old, v)
        reload()
        raise
    old.unlink()
    return len(callers)


def _put(lv, draft, v):
    """Put a draft with the same code in place."""
    found = lv.in_memory([v], state=False) if lv and lv.before else []
    if found:
        lv.pin(draft, found)
    _new_size(draft)                                          # LabVIEW saved it: without this the next read of a second
    os.replace(draft, v)                                      # change within 10 s shows the first one
    if found:
        lv.reload(found)
        lv.call(lambda app: _open(app, v).ExecState and None)  # compiled now, else it has unsaved changes when the user opens it


def cmd_write(paths, opt):
    if len(paths) % 2 or not paths:
        raise Usage("wrong number of files")
    pairs = [(win(x), win(v)) for x, v in zip(paths[::2], paths[1::2])]
    for x, v in pairs:
        if v.exists() and not opt.get("--replace"):
            raise Fail(f"{v} exists. --replace overwrites it.")
    bad = 0
    with contextlib.nullcontext() if opt.get("--no-check") else LabVIEW_() as lv:
        for x, v in pairs:
            t = time.perf_counter()
            draft = v.with_name(f"{v.stem}.lv-draft.vi")
            try:
                _leftovers(v)
                old = read_full(v) if v.exists() else ""
                have = set(re.findall(r'\buid="(\d+)"', old))
                # near= and below= stay on the comments for now: those can go in without a rebuild
                asked, wishes, there = _wishes(from_compact(x.read_text(encoding="utf8"), v), have)
                new, more, _ = _wishes(_numbered(asked), have, comments=True)
                if pushy := [u for u, w in more.items() if w[2]]:
                    raise Fail(f'push= on comment {pushy[0]}: push is for code. A comment goes to a free spot beside its near=.')
                wishes |= more
                for u, (which, to, push) in wishes.items():
                    if to is not None and (not re.search(rf'\buid="{re.escape(to)}"', new) or to == u):
                        raise Fail(f'{which}="{to}" on element {u}: no element {to} in the text. Take the uid from lv read.')
                    if push not in (None, "right", "down"):
                        raise Fail(f'push="{push}" on element {u}: it is push="right" or push="down".')
                    if push == "right" and which == "below":
                        raise Fail(f'below="{to}" with push="right" on element {u}: near="{to}" push="right" puts it at the right of '
                                   f'#{to}, below="{to}" push="down" under it.')
                stay = [f"near=, below= or push= on #{u} did nothing: it was on the diagram already and stays there. "
                        'lv layout "move UID X,Y" moves an old object.' for u in there]
                how, swap, notes, done = "new", False, [], None
                if v.exists():
                    if lv:
                        lv.busy(v)
                    edit = _only_comments(old, asked)
                    if edit and not any(edit):
                        print(f"{v.name}: no change", *stay, sep="\n  note: ")
                        continue
                    if done := edit and _in_place(lv, v, edit, new, draft):
                        how, notes = done
                    elif _is_global(v):
                        raise Fail("a global VI cannot be rebuilt, its users would lose their links. Change it in LabVIEW.")
                    else:
                        how, swap = "diagram rebuilt", True
                        if not lvtext.PI.search(new):
                            new = _trailers(old, new)
                if not done:
                    laid, notes = compose(new, draft, v if swap else None, wishes, opt.get("--relayout"))
                    unlinked, relinked = _relink(lv, new, draft)
                    if lv and swap and re.search(r'<Call\b[^>]*\btarget="[^"]*\.vim"', new):
                        draft = _settle(lv, draft)
                    notes += unlinked + _lost(new, draft, relinked)
                    how += f", {laid}" if swap else ""
                state, clear = "NOT checked in LabVIEW", ""
                if lv:
                    state = "LabVIEW accepts it"
                    if errors := lv.errors(draft):
                        before = (lv.errors(v) or []) if v.exists() else []
                        fresh = [e for e in errors if e not in before]
                        if fresh:
                            raise Fail("LabVIEW says it is broken, nothing written:\n  " + "\n  ".join(fresh)
                                       + ("\n  (it was broken before too, these lines are new)" if before else ""))
                        state = "STILL BROKEN as before, no new errors: " + "; ".join(errors)
                    else:
                        lv.errors(draft)                      # a file with a bad object opens once, then no more: this raises
                    if how == "new":
                        draft = _tidy(lv, draft, "<?lvmcp window" in new)
                    if how == "new" or swap:                  # said when clean too, so that nobody lists the layout to see
                        over = _overlaps(lv, draft, v if swap else None)
                        cut, before = _outside(draft, v if swap else None)
                        over += cut
                        notes += over + before
                        clear = "" if over else ", no new overlaps" if swap else ", no overlaps"
                if lv and swap:
                    if n := _swap(lv, draft, v):
                        state += f", and so are its {n} caller(s)" if "accepts" in state else ""
                else:
                    _put(lv, draft, v)
                print(f"{v.name}: {how}, {state}{clear} ({time.perf_counter() - t:.1f} s)", *notes, *stay, sep="\n  note: ")
            except (Fail, ValueError, OSError, ET.ParseError) as e:
                bad = 1
                print(f"{v.name}: {e}")
            finally:
                _drop(draft)
    return bad


def _tidy(lv, draft, sized):
    """Lay out a new VI: the diagram with LabVIEW's Clean Up Diagram, which knows nothing of comments, so those that end up
    on top of something move, and the front panel in columns, in a window of its size unless the text has one. Returns the
    file to go on with, the draft as it was if LabVIEW changed more than the layout."""
    import lvlayout
    tidy = draft.with_name(draft.name.replace(".lv-draft", ".lv-draft2"))
    shutil.copyfile(draft, tidy)
    try:
        s = lvlayout.scene(tidy)
        lv.arrange(tidy, [("clean", {})] + [("move", {"uid": int(e.get("uid")), "to": [0, 0]}) for e in lvlayout.controls(s)])
        s, at = _layout(lv, tidy, s)
        moves = lvlayout.free_comments(lvlayout.rooms(tidy, s, at), s, at)
        spots, (width, height) = lvlayout.panel(s, at)
        if moves or spots:
            lv.arrange(tidy, [("move", {"uid": int(u), "to": [*to]}) for u, to in (moves | spots).items()])
        if spots and not sized:
            lv.panel_window(tidy, min(max(width, 320), 1400), min(max(height, 200), 800))
        if _code(tidy) == _code(draft) and not lv.errors(tidy):
            _new_size(tidy)
            _drop(draft)
            return tidy
    except Fail:                                              # the layout is a nicety, the code is not
        if os.environ.get("LV_DEBUG"):
            import traceback
            traceback.print_exc()
    _drop(tidy)
    return draft


def _overlaps(lv, vi, old=None):
    """Notes on what lies on top of what on the diagram, without what did so in `old` already."""
    import lvlayout

    def look(f):
        s, at = _layout(lv, f)
        return lvlayout.overlaps(lvlayout.rooms(f, s, at), at)
    got = look(vi)
    if got and old:
        was = look(old)
        new = {k: x for k, x in got.items() if k not in was and k[::-1] not in was}
        gone = [k[1] for k in was if k not in got and k[::-1] not in got]
        got = {}
        for k, x in new.items():
            if k[1] in gone:                                  # the same overlap: a rebuilt wire can get another name
                gone.remove(k[1])
            else:
                got[k] = x
    said = list(got.values())
    return said[:10] + ([f"... and {len(said) - 10} more overlaps"] if len(said) > 10 else [])


def _outside(vi, old=None):
    """Notes on what the border of its structure cuts off: (what was not so in `old`, what `old` hid already). The second
    is told too, because a picture then shows a wire that leads to nothing and looks like the edit's fault."""
    import lvlayout
    look = lambda f: lvlayout.outside(f, lvlayout.scene(f))
    got = look(vi)
    was = look(old) if got and old else {}
    worse = [x for u, (x, hidden) in got.items() if u not in was or hidden and not was[u][1]]
    return worse, [f"{x}. It was so before this edit" for u, (x, hidden) in got.items() if hidden and x not in worse]


def _code(vi):
    """The VI as text without the name of the file."""
    return to_compact(read_full(vi), vi).partition(">")[2]


def _layout(lv, vi, s=None):
    """(what is on the diagram, uid -> geometry)"""
    import lvlayout
    s = s or lvlayout.scene(vi)
    uids = [int(u) for u in _elements(s.root) if u.isdigit()]
    return s, lv.geometry(vi, [*uids, *s.terminal.values(), *(w.uid for w in s.wires)])


def _print_layout(vi, s, at):
    import lvlayout
    box = lambda u: "{},{} {}x{}".format(*at[u][:4]) if at.get(u, (0,) * 4)[2] else "?"
    panel = []

    def go(e, depth):
        for c in e:
            if not (u := c.get("uid") or "").isdigit():
                continue
            name = " ".join(filter(None, (c.tag if c.tag != "Node" else "", c.get("_name") or c.get("target") or c.get("_id") or c.get("selector"))))
            if u in s.terminal:
                panel.append(f" {name} #{u} {box(int(u))}")
            print(f"{' ' * depth}{name} #{u} {box(s.terminal.get(u, int(u)))}")
            go(c, depth + 1)
    print("diagram, x,y width x height:")
    go(s.root, 1)
    print("panel:", *panel, sep="\n")
    print("wires, source -> ends: corners from the source to each end")
    for w in s.wires:
        print(f" {w.name} -> {' '.join(w.sinks)}: " + " | ".join(" ".join(f"{x},{y}" for x, y in l) for l in lvlayout.paths(at[w.uid][4])))
    if over := lvlayout.overlaps(lvlayout.rooms(vi, s, at), at):
        print("overlaps:", *over.values(), sep="\n ")
    if out := lvlayout.outside(vi, s):
        print("outside their structure:", *(x for x, _ in out.values()), sep="\n ")


def _steps(s, ops):
    """Layout operations as steps for LabVIEW, and the wires to lay through given points: (Wire, corners)."""
    steps, through = [], []
    point = lambda x: [int(n) for n in x.split(",")]
    by_name = {w.name: w for w in s.wires}
    known = _elements(s.root)
    for op in ops:
        try:
            what, *a = op.split()
            if what in ("move", "panel") and a[0] not in known:
                raise Fail(f"no element with uid {a[0]}. Take it from lv read.")
            if what == "space":
                (x, y), (dx, dy) = map(point, a)
                steps.append(("space", {"uid": s.diagram, "to": [x, y, x + dx, y + dy]}))
            elif what == "move":
                (x, y), uid = point(a[1]), s.terminal.get(a[0], int(a[0]))
                steps.append(("move", {"uid": uid, "to": [x, y]}))
            elif what == "panel":
                if a[0] not in s.terminal:
                    raise Fail(f"{a[0]} is not a control or indicator")
                x, y = point(a[1])
                steps.append(("move", {"uid": int(a[0]), "to": [x, y]}))
            elif what == "route":
                name, to = re.fullmatch(r"\s*route\s+(.+?)((?:\s+-?\d+(?:,-?\d+)?)*)\s*", op).groups()  # "43.error out 300"
                if name not in by_name:  # quoted for a shell once too often
                    name = name.replace("\\ ", " ").strip("'\"")
                w, to = by_name.get(name) or by_name.get(name.partition(".")[0]), to.split()
                if not w:
                    raise Fail(f"no wire starts at '{name}'. lv layout X.vi lists them.")
                if to:
                    through.append((w, int(to[0]) if "," not in to[0] else [tuple(point(p)) for p in to]))
                else:
                    steps.append(("route", {"uid": w.uid}))
            elif what == "clean":
                steps.append(("clean", {}))
            else:
                raise ValueError
        except (ValueError, IndexError, AttributeError):
            raise Fail(f"cannot read '{op}'. Operations: space X,Y DX,DY | move UID X,Y | panel UID X,Y | route WIRE [X | X,Y ...] | clean") from None
    return steps, through


def cmd_layout(args, opt):
    import lvlayout
    v, ops = win(args[0]), args[1:]
    if not ops:
        with LabVIEW_() as lv:
            _print_layout(v, *_layout(lv, v))
        return
    s = lvlayout.scene(v)
    steps, through = _steps(s, ops)
    draft = v.with_name(f"{v.stem}.lv-draft.vi")
    with LabVIEW_() as lv:
        try:
            lv.busy(v)
            before = lv.errors(v)
            shutil.copyfile(v, draft)
            spaced = [w.uid for w in s.wires] if any(name == "space" for name, _ in steps) else []
            old = lv.geometry(v, spaced) if spaced else {}
            if steps:
                lv.arrange(draft, steps)
            want = {}
            if through or spaced:
                at = lv.geometry(draft, spaced or [w.uid for w, _ in through])
                again = []
                for u in {*spaced} - {w.uid for w, _ in through}:
                    if bad := lvlayout.detour(old[u][4], at[u][4]):
                        try:
                            want[u] = lvlayout.table(*bad)
                        except ValueError:
                            again.append(("route", {"uid": u}))
                if again:
                    lv.arrange(draft, again)
                for w, corners in through:
                    lines = lvlayout.paths(at[w.uid][4])
                    try:
                        want[w.uid] = lvlayout.table(lines[0][0], [l[-1] for l in lines], corners)
                    except ValueError as e:
                        raise Fail(f"route {w.name}: {e}. Nothing written.") from None
            if want:
                last, draft = draft, v.with_name(f"{v.stem}.lv-draft2.vi")  # a name that LabVIEW has not loaded
                shutil.copyfile(last, draft)
                _drop(last)
                lvlayout.set_tables(draft, want)
                _new_size(draft)
            if _code(draft) != _code(v):
                raise Fail("nothing written: LabVIEW updates the code of this older VI when it saves it. Save it in LabVIEW once, then try again")
            if (after := lv.errors(draft)) and not before:
                raise Fail("LabVIEW says it is broken, nothing written:\n  " + "\n  ".join(after))
            if png := opt.get("-o"):
                lv.see(draft, diagram=win(png))
            out = [f"{x}. Make room with space, or move it back" for x in _outside(draft, v)[0]] + _overlaps(lv, draft)
            _put(lv, draft, v)
        finally:
            _drop(draft)
    print(f"{v.name}: {len(ops)} layout change(s), same code" + (f", {win(opt['-o'])}" if opt.get("-o") else ""))
    for note in out:
        print("note:", note)


def _vis(paths):
    for p in map(win, paths):
        if p.is_dir():
            yield from sorted(p.rglob("*.vi"))
        elif p.exists():
            yield p
        else:
            raise Fail(f"no such file: {p}")


def cmd_check(paths, opt):
    vis = list(_vis(paths))
    broken = 0
    with LabVIEW_() as lv:
        for v in vis:
            try:
                e = lv.errors(v)
            except Fail as x:
                e = [str(x)]
            if e:
                broken += 1
                print(f"BROKEN {v}\n  " + "\n  ".join(e))
            elif len(vis) < 6:
                print(f"ok {v}")
    print(f"{len(vis) - broken} of {len(vis)} runnable")
    return 1 if broken else 0


_plain = lambda s: re.sub(r"\\([0-9A-F]{2})", lambda m: chr(int(m[1], 16)), s)


def _probe(full, probes):
    """The document with a tap on each probed wire: Flatten To XML into lv-tap.vi, on the diagram the wire starts on."""
    tail = lvtext.PI.findall(full)
    root = ET.fromstring(lvtext.PI.sub("", full).strip())
    parent = {c: e for e in root.iter() for c in e}
    for n, probe in enumerate(probes):
        uid, _, want = probe.partition(".")
        e = next((e for e in root.iter() if e.get("uid") == uid), None)
        if e is None:
            raise Fail(f"no element with uid {uid}. Take it from lv read.")
        outs = lvtext._pairs(e.get("outputs"))
        if e.tag == "Structure" and (count := e.get("count")):
            outs.append(("value", count))
        hit = [(a, b) for a, b in outs if not want or want in (a, _plain(a), (b or "").partition(".")[2])]
        if len(hit) != 1:
            raise Fail(f"probe {probe}: write uid.output, uid {uid} has: {', '.join(_plain(a) for a, _ in outs) or 'no outputs'}")
        name, net = hit[0]
        if not net:
            net = f"{uid}.{name}"
            e.set("outputs", lvtext._join((a, net if a == name else b) for a, b in outs))
        up = parent.get(e, root)
        if e.tag == "Structure" and net == e.get("count"):
            up = e
        elif e.tag in ("Left", "Right"):
            up = parent[up] if e.tag == "Left" else parent[parent[up]]
        elif e.tag == "Tunnel" and (e.get("_id") or "").startswith("Out"):
            up = parent[up]
        at = up.get("uid") or "root"
        new = lambda tag, **kw: ET.SubElement(up, tag, {k.lstrip("_") if k != "_name" else k: v for k, v in kw.items()} | {"uid_parent": at})
        new("Constant", _name="probe", type="string", value=f"{n}", uid=f"{990000 + 3 * n}", outputs=f"value:{990000 + 3 * n}.value")
        new("Node", _name="Flatten To XML", inputs=f"anything:{net}", uid=f"{990001 + 3 * n}", outputs=f"xml string:{990001 + 3 * n}.xml")
        new("Call", target="lv-tap.vi", inputs=f"probe:{990000 + 3 * n}.value,xml:{990001 + 3 * n}.xml", outputs="", uid=f"{990002 + 3 * n}")
    return ET.tostring(root, encoding="unicode") + "\n" + "\n".join(p.strip() for p in tail) + "\n"


def cmd_run(args, opt):
    vi = win(args[0])
    full = read_full(vi)
    root = ET.fromstring(lvtext.PI.sub("", full))
    controls, outputs = ([_plain(e.get("_name")) for e in root.iter(t)] for t in ("Control", "Indicator"))
    charts = {_plain(e.get("_name")): e.get("type") for e in root.iter("Indicator") if e.get("style") == "graph21717"}
    values = {}
    for a in args[1:]:
        k, eq, x = a.partition("=")
        if not eq or k not in controls:
            raise Fail(f"no control '{k}'. Controls: {', '.join(controls) or 'none'}")
        try:
            values[k] = json.loads(x)
        except ValueError:
            values[k] = x
    png = win(opt["--png"]) if "--png" in opt else None
    probes, log = opt.get("--probe", []), CACHE / "probe.txt"
    tapped = _probe(full, probes) if probes else ""
    target, tap = vi, vi.with_name("lv-tap.vi")
    with LabVIEW_() as lv:
        if e := lv.errors(vi):
            raise Fail("broken, not run:\n  " + "\n  ".join(e))
        try:
            if probes:  # a copy with the taps runs instead, next to the original so that its subVIs are found
                target = vi.with_name(f"{vi.stem}.lv-probe.vi")
                log.unlink(missing_ok=True)
                shutil.copyfile(_helper("tap", LOG=str(log).replace("\\", r"\5C").replace(":", r"\3A")), tap)
                compose(tapped, target)
                if e := lv.errors(target):
                    raise Fail("LabVIEW refuses the copy with the probes, not run:\n  " + "\n  ".join(e))
            seconds = float(opt.get("--seconds", 30))
            end, got = lv.run(target, values, outputs, charts, seconds, png)
        finally:
            if probes:
                lv.call(lambda app: None)  # LabVIEW has let go of the copy
                _drop(target)
                _drop(tap)
    print(end)
    if probes:
        seen = re.findall(r"^@@(\d+) (\d+)\r?\n(.*?)(?=^@@\d+ \d+\r?$|\Z)", log.read_text(encoding="mbcs", newline="") if log.exists() else "", re.S | re.M)
        for n, p in enumerate(probes):
            got[f"probe {p}"] = [_data(x) for i, _, x in seen if int(i) == n]
    if "--data" in opt:
        win(opt["--data"]).write_text(json.dumps(got, default=str, ensure_ascii=False), encoding="utf8")
    print("{\n" + ",\n".join(f" {json.dumps(k, ensure_ascii=False)}: {json.dumps(_brief(x), default=str, ensure_ascii=False)}" for k, x in got.items()) + "\n}")


def cmd_see(paths, opt):
    if len(paths) != 1:
        raise Usage("wrong number of files")
    vi = win(paths[0])
    uids, marks = ([u for u in (opt.get(k) or "").split(",") if u] for k in ("--under", "--mark"))
    if opt.get("--changed") or "--since" in opt:
        import lvmerge
        with _versions(f"{opt.get('--since', 'HEAD')}:{paths[0]}") as (old,):
            marks, gone = lvmerge.changed(read_full(old), read_full(vi))
        if gone:
            print(f"note: {gone} object(s) are gone, a picture cannot show that. lv diff lists them.")
        if not marks:
            print("nothing on the diagram is new or different" + ("" if gone else ": no picture"))
            return 0 if gone else 1
        uids = marks
    what = "diagram" if opt.get("--diagram") or uids or marks else "panel"
    name = "changed" if uids and uids == marks else "-".join(uids or marks)[:40] or what
    to = win(opt["-o"]).resolve() if "-o" in opt else CACHE / "see" / f"{vi.stem}.{name}.png"
    if uids or marks:
        return _see_piece(vi, uids, marks, to)
    with LabVIEW_() as lv:
        lv.see(vi, **{what: to})
    print(to)


def _sketch(im, boxes, colour=(224, 49, 49), big=4):
    """Draw a box around each of `boxes` (a name, left, top, right, bottom) as Excalidraw draws one by hand: each side
    is two strokes that bow a little and miss the corners a little (the line of rough.js). The name decides the
    strokes, so the same picture comes out each time. Drawn `big` times the size and scaled down, for smooth lines."""
    import random
    from PIL import Image, ImageDraw
    ink = Image.new("L", (im.width * big, im.height * big), 0)
    pen = ImageDraw.Draw(ink)
    for name, l, t, r, b in boxes:
        rnd = random.Random(name)
        for (x1, y1), (x2, y2) in (((l, t), (r, t)), ((r, t), (r, b)), ((r, b), (l, b)), ((l, b), (l, t))):
            dx, dy = x2 - x1, y2 - y1
            for off in (min(2, (abs(dx) + abs(dy)) / 10), min(1, (abs(dx) + abs(dy)) / 20)):
                j = lambda: rnd.uniform(-off, off)
                d, bx, by = 0.2 + rnd.random() * 0.2, rnd.uniform(-1, 1) * dy / 100, rnd.uniform(-1, 1) * dx / 100
                ends = [(x1 + j(), y1 + j()), (bx + x1 + dx * d + j(), by + y1 + dy * d + j()),
                        (bx + x1 + 2 * dx * d + j(), by + y1 + 2 * dy * d + j()), (x2 + j(), y2 + j())]
                curve = [tuple(big * sum(w * e[i] for w, e in zip(((1 - q) ** 3, 3 * q * (1 - q) ** 2, 3 * q * q * (1 - q), q ** 3), ends))
                               for i in (0, 1)) for q in (n / 24 for n in range(25))]
                pen.line(curve, fill=255, width=round(1.4 * big), joint="curve")
    im.paste(colour, mask=ink.resize(im.size, Image.LANCZOS))


def _see_piece(vi, uids, marks, to):
    """Picture a copy of the VI that has the wanted frames on show, cut out the piece that holds `uids` (all of it when
    there are none) and draw a red box by hand around each of `marks`, see _sketch."""
    import lvlayout
    from PIL import Image, ImageOps
    copy = vi.with_name(f"{vi.stem}.lv-see.vi")
    try:
        shutil.copyfile(vi, copy)
        found, hidden, drawn, unseen, wires, unprinted = lvlayout.show(copy, list(dict.fromkeys([*uids, *marks])))
        if unprinted:
            print(f"note: LabVIEW leaves these comments out of a printed picture: {', '.join('#' + u for u in unprinted)}. lv read shows their words.")
        if not found:
            print("no picture: nothing that was asked for can be shown")
            return 1
        _new_size(copy)
        with LabVIEW_() as lv:
            lv.see(copy, diagram=to)
            joints = [a[4] for a in lv.geometry(copy, wires).values()] if wires else []
            lv.call(lambda app: None)  # LabVIEW has let go of the copy
    finally:
        _drop(copy)
    # the picture starts where the first object or wire does, a wire is drawn with 3 px around it. Comments that
    # LabVIEW does not print take room in the picture of one VI and none in another: the picture's size tells which
    rim = 10 if marks else 0                                  # room for the box around an object at the edge
    wire = [(y - 3, x - 3, y + 3, x + 3) for j in joints for x, y in zip(j[0::8], j[1::8])]
    with Image.open(to) as im:
        span = lambda rs, k: max(r[k + 2] for r in rs) - min(r[k] for r in rs)
        base = min((drawn + wire, drawn + wire + unseen), key=lambda rs: abs(span(rs, 0) - im.height) + abs(span(rs, 1) - im.width))
        top, left = min(r[0] for r in base) - rim, min(r[1] for r in base) - rim
        im = ImageOps.expand(im.convert("RGB"), rim, "white")
        _sketch(im, [(u, found[u][0][1] - left - 6, found[u][0][0] - top - 6, found[u][0][3] - left + 5, found[u][0][2] - top + 5)
                     for u in marks if u in found])
        # around a structure a little, around a small object enough to see what it is wired to
        edges = [(box, 12 if structure else 90) for u, (box, structure) in found.items() if u in uids]
        crop = (max(0, min(b[1] - e for b, e in edges) - left), max(0, min(b[0] - e for b, e in edges) - top),
                min(im.width, max(b[3] + e for b, e in edges) - left), min(im.height, max(b[2] + e for b, e in edges) - top)) if edges else None
        if crop and crop[0] < crop[2] and crop[1] < crop[3]:
            # an object that the edge would cut a little off comes in whole
            box = (crop[1] + top, crop[0] + left, crop[3] + top, crop[2] + left)
            cut = [r for r in drawn if lvkeep.hits(r, box) and max(box[0] - r[0], box[1] - r[1], r[2] - box[2], r[3] - box[3]) <= 48]
            crop = (max(0, min([crop[0]] + [r[1] - left - 6 for r in cut])), max(0, min([crop[1]] + [r[0] - top - 6 for r in cut])),
                    min(im.width, max([crop[2]] + [r[3] - left + 6 for r in cut])), min(im.height, max([crop[3]] + [r[2] - top + 6 for r in cut])))
        if crop and (crop[0] >= crop[2] or crop[1] >= crop[3]):
            print("note: the piece was not found in the picture, this is the whole diagram")
        elif crop:
            im = im.crop(crop)
            marks = [u for u in marks if u in found and lvkeep.hits(found[u][0], (crop[1] + top, crop[0] + left, crop[3] + top, crop[2] + left))]
        im.save(to)
        size = im.size
    if hidden:
        print(f"note: not in this picture, they lie in another frame of a structure: {', '.join('#' + u for u in hidden)}. Take a picture of each: lv see {vi.name} --under UID --mark UID")
    shown = [u for u in marks if u in found]
    if shown and max(size) > 1400:
        print(f"note: the picture is {size[0]}x{size[1]} px and the marked objects are small in it. For a close look take one picture per object: lv see {vi.name} --under UID --mark UID")
    print(to, f"({size[0]}x{size[1]} px" + (f", red box around {', '.join('#' + u for u in shown)})" if shown else ")"))


def cmd_refresh(paths, opt):
    if not _labview_pids():
        print("LabVIEW is not open: nothing holds an old copy, the next start reads the files from disk")
        return 0
    bad = 0
    with LabVIEW_() as lv:
        if opt.get("--cache"):
            lv.call(lambda app: (app._FlagAsMethod("ClearUserAndLVAddonsCompiledObjectCache"), app.ClearUserAndLVAddonsCompiledObjectCache()))
            print("compiled object cache cleared, LabVIEW recompiles each VI when it next loads it")
        found = lv.in_memory(list(_vis(paths)))
        for f in found:
            if f[2] and not (opt.get("--discard") and "unsaved" in f[2]):
                bad = 1
                print(f"{f[0]}: {f[2]} in LabVIEW, left alone" + (" (--discard drops them)" if "unsaved" in f[2] else ""))
            else:
                lv.reload([f])
                print(f"{f[0]}: reloaded")
        if paths and not found:
            print("none of these VIs is in memory")
    return bad


def _library_vis():
    """Every .vi the block diagram can call by name: vi.lib, instr.lib and the add-ons, .llb members included."""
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


def _pane(path):
    """A subVI's terminals as the Call element that uses it."""
    import resolve
    real = Path(path) if os.path.exists(path) else Path(resolve.materialize(path))
    root = ET.fromstring(lvtext.PI.sub("", read_full(real)))
    on = lambda tag: [e for e in root.iter(tag) if e.get("conIdx")]
    one = lambda e: f"{e.get('_name')} ({(e.get('type') or '')[:70]}{', required' if e.get('connection') == 'required' else ''})"
    return f"    in:  {'; '.join(map(one, on('Control'))) or '-'}\n    out: {'; '.join(map(one, on('Indicator'))) or '-'}"


def cmd_find(words, opt):
    ref = (VENDOR / "docs" / "aixml-reference.md").read_text(encoding="utf8")
    table = ref.partition("<!-- BEGIN generated: node terminals")[2].partition("<!-- END")[0]
    nodes = {c[1].strip(" `"): c for l in table.splitlines() if l.startswith("| `") and len(c := l.split("|")) == 5}
    examples = [e for f in sorted((HERE / "examples").glob("*.xml")) for e in ET.parse(f).iter("Node")]
    for w in words:
        q = w.lower()
        rows = [n for n in nodes if q == n.lower()] or sorted((n for n in nodes if q in n.lower()), key=len)
        for n in rows[:8]:
            print(f"node {n} | in: {nodes[n][2].strip()} | out: {nodes[n][3].strip()}"[:500])
        for n in rows[:2]:
            for e in [e for e in examples if e.get("_name") == n][:2]:
                print("  e.g. " + ET.tostring(e, encoding="unicode").strip())
        hits = [v for v in _library_vis() if q in os.path.basename(v).lower()]
        hits.sort(key=lambda v: (os.path.basename(v).lower() != q + ".vi", len(os.path.basename(v))))
        for i, v in enumerate(hits[:8]):
            print(f"subVI {os.path.basename(v)}  {v}")
            if i < 2:
                with contextlib.suppress(Exception):
                    print(_pane(v))
        if len(hits) > 8:
            print(f"  and {len(hits) - 8} more subVIs")
        if not rows and not hits:
            print(f"nothing called '{w}'")


def _project(start):
    """The folder with the .lvproj that `start` is in, else `start` itself."""
    return next((d for d in (start, *start.parents) if any(d.glob("*.lvproj"))), start)


def _texts(files):
    """path -> its text, "" for a file that cannot be read. Texts are kept per project until the file changes; a first
    pass over a large project reads in several processes."""
    files = list(files)
    if not files:
        return {}
    root = _project(Path(os.path.commonpath([f.parent for f in files])))
    # a VI's text holds the types of the typedefs it uses, and its form is the engine's
    stamp = hashlib.sha1(repr(sorted((str(f), f.stat().st_size, f.stat().st_mtime_ns)
                                     for f in [*root.rglob("*.ctl"), HERE / "lvtext.py", ENGINE / "vi2aixml.py"])).encode()).hexdigest()
    store = CACHE / "texts" / (hashlib.sha1(os.path.normcase(str(root)).encode()).hexdigest()[:16] + ".z")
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
                    got[str(f)] = _text(f)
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


def cmd__texts(args, opt):
    """For _texts, in a process of its own: read the files that LIST names into OUT."""
    got = {}
    for f in Path(args[0]).read_text(encoding="utf8").splitlines():
        with contextlib.suppress(Exception):
            got[f] = _text(Path(f))
    Path(args[1]).write_text(json.dumps(got), encoding="utf8")


def cmd_grep(args, opt):
    while args and re.fullmatch("-[inrE]+", args[0]):         # the habits of grep: all of these are how it works anyway
        args = args[1:]
    if not args:
        raise Usage("no pattern")
    t = time.perf_counter()
    try:
        pattern = re.compile(args[0], re.I)
    except re.error:
        pattern = re.compile(re.escape(args[0]), re.I)
    here = Path.cwd()
    files = []
    for p in map(win, args[1:]) if args[1:] else [_project(here)]:
        if not p.exists():
            raise Fail(f"no such file: {p}")
        files += [p] if p.is_file() else sorted(f for f in p.rglob("*") if f.suffix.lower() in (".vi", ".ctl")
                                                 and ".lv-" not in f.name and ".git" not in f.parts)
    texts = _texts(files)
    shown, hits, lines = 0, 0, 0
    for f in files:
        found = [(l.strip(), m) for l in texts[f].splitlines() if (m := pattern.search(l.strip()))]
        if not found:
            continue
        hits, lines = hits + 1, lines + len(found)
        name = os.path.relpath(f, here) if f.is_relative_to(here) else str(f)
        if opt.get("--files") or shown > 150:
            print(f"{name}  ({len(found)})")
            continue
        print(name)
        for l, m in found[:10]:
            # a long line: its start, which names the element, and the text around the hit
            print("  " + (l if len(l) <= 300 else l[:300] + " ..." if m.end() <= 300 else
                          f"{l[:160]} ... {l[max(160, m.start() - 60):m.end() + 60]} ..."))
        if len(found) > 10:
            print(f"  and {len(found) - 10} more lines")
        shown += min(len(found), 10) + 1
    unread = [f.name for f in files if not texts[f]]
    print(f"{lines} line(s) in {hits} of {len(files)} file(s), {time.perf_counter() - t:.1f} s"
          + (f"; not readable: {', '.join(unread[:5])}{f' and {len(unread) - 5} more' if len(unread) > 5 else ''}" if unread else ""))
    return 0 if hits else 1


def _rev(name):
    """REV:X.vi in its two parts, REV is None for a plain path (C:/X.vi too)."""
    m = re.fullmatch(r"(?:(.{2,}?):)?((?:[A-Za-z]:)?[^:]+)", name)
    if not m:
        raise Fail(f"{name} is not a file")
    return m.groups()


@contextlib.contextmanager
def _versions(*names):
    """The files behind X.vi or REV:X.vi (a commit, a branch, or :1: :2: :3: in a merge conflict). A git version is
    put next to the real file, so that its relative paths hold, and removed again."""
    made, out = [], []
    try:
        for n in names:
            rev, path = _rev(n)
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
            made.append(home / f"{path.stem}.lv-git{len(made)}{path.suffix}")
            made[-1].write_bytes(got.stdout)
            out.append(made[-1])
        yield out
    finally:
        for f in made:
            f.unlink(missing_ok=True)


def cmd_diff(args, opt):
    import lvmerge
    if len(args) not in (1, 2):
        raise Usage("wrong number of files")
    if len(args) == 1:
        rev, path = _rev(args[0])
        args = [f"{rev or 'HEAD'}:{path}", path]
    with _versions(*args) as (a, b):
        print("\n".join(lvmerge.changes(read_full(a), read_full(b))) or "same diagram and panel")


def cmd_merge(args, opt):
    import lvmerge
    if len(args) == 1:
        args = [args[0], *(f":{n}:{args[0]}" for n in (1, 2, 3))]
    elif len(args) == 3:
        args = [args[1], *args]
    else:
        raise Usage("wrong number of files")
    with _versions(*args) as (here, base, ours, theirs):
        v = win(opt["-o"]) if "-o" in opt else here
        if here.read_bytes() != ours.read_bytes() and v == here:
            raise Fail(f"{v} is not the version of ours any more. -o M.vi writes the merge elsewhere.")
        b, o, t = map(read_full, (base, ours, theirs))
        # A side that changed nothing: the file of the other side is the merge, with its look and layout.
        whole = ours if not lvmerge.changes(b, t) else theirs if not lvmerge.changes(b, o) else None
        text, clashes = lvmerge.merge(b, o, t)
        text = text.replace(f'_name="{html.escape(ours.name, quote=False)}"', f'_name="{html.escape(v.name, quote=False)}"', 1)  # ours may be a copy out of git
        if whole or v != here:
            draft = v.with_name(f"{v.stem}.lv-draft.vi")
            shutil.copyfile(whole or ours, draft)
            with LabVIEW_() as lv:
                if v.exists():
                    lv.busy(v)
                _put(lv, draft, v)
        if whole:
            print(f"{v.name}: only {'ours' if whole == ours else 'theirs'} changed the code or the panel, that file is taken as it is")
            return 0
        x = v.with_name(f"{v.stem}.merge.xml")
        x.write_text(to_compact(text, v), encoding="utf8")
    if not clashes and not cmd_write([str(x), str(v)], {"--replace": True}):
        x.unlink()
        return 0
    if clashes:
        print(f"{v.name}: {len(clashes)} conflict(s), the VI still is the version of ours", *clashes, sep="\n  ")
    print(f"The merge is in {x}. Put it right there, then: lv write \"{x}\" \"{v}\" --replace")
    return 1


class Command(NamedTuple):
    run: Callable                  # (arguments, options) -> exit code, or None for 0
    values: tuple[str, ...] = ()   # the options that take a value
    flags: tuple[str, ...] = ()    # the options that do not
    least: int = 1                 # arguments


# Every command and all that it takes: main refuses the rest, as an option that is dropped in silence looks like one that worked.
COMMANDS = {
    "read": Command(cmd_read, ("-o", "--under"), ("--outline",)),
    "write": Command(cmd_write, (), ("--replace", "--no-check", "--relayout"), 2),
    "check": Command(cmd_check),
    "run": Command(cmd_run, ("--seconds", "--probe", "--png", "--data")),
    "see": Command(cmd_see, ("-o", "--under", "--mark", "--since"), ("--diagram", "--changed")),
    "layout": Command(cmd_layout, ("-o",)),
    "refresh": Command(cmd_refresh, (), ("--discard", "--cache"), 0),
    "find": Command(cmd_find),
    "grep": Command(cmd_grep, (), ("--files",)),
    "diff": Command(cmd_diff),
    "merge": Command(cmd_merge, ("-o",)),
    "_texts": Command(cmd__texts, (), (), 2),
}


def _parse(command, argv):
    """(arguments, options) of a command line. --probe may come more than once: its value is a list."""
    opt, args, rest = {}, [], list(argv)
    while rest:
        a = rest.pop(0)
        if a in command.values:
            if not rest:
                raise Usage(f"{a} needs a value")
            if a == "--probe":
                opt.setdefault(a, []).append(rest.pop(0))
            else:
                opt[a] = rest.pop(0)
        elif a in command.flags:
            opt[a] = True
        elif a.startswith("--") or a == "-o":
            raise Usage(f"no option {a}")
        else:
            args.append(a)
    if len(args) < command.least:
        raise Usage("too few arguments")
    return args, opt


def _usage(name):
    """The lines about one command in the text at the top of this file."""
    found = re.search(rf"^  lv {name}\b.*\n(?:   .*\n)*", __doc__, re.M)
    return found[0].rstrip() if found else ""


def main(argv):
    sys.stdout.reconfigure(encoding="utf8")
    _full_speed()
    name, *rest = argv or [""]
    if not (command := COMMANDS.get(name)):
        if name and name not in ("-h", "--help"):
            print(f"no command {name}\n")
        print(__doc__.strip())
        return 0 if name in ("-h", "--help") else 2
    if {"-h", "--help"} & set(rest):
        print(_usage(name))
        return 0
    try:
        return command.run(*_parse(command, rest)) or 0
    except Usage as e:
        print(f"lv {name}: {e}. Nothing is done.\n{_usage(name)}")
        return 2
    except (Fail, ValueError, OSError, ET.ParseError) as e:
        print(e)
        return 1


if __name__ == "__main__":
    sys.stdout.flush()
    code = main(sys.argv[1:])
    sys.stdout.flush()
    os._exit(code)
