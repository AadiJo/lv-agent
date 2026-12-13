"""lv: read, write, check and run LabVIEW VIs from a shell. Nothing stays running.

  lv read  X.vi... [--outline] [--under UID] [-o FILE]   VI -> compact AIXML
  lv write X.xml X.vi [Y.xml Y.vi ...] [--replace] [--no-check]
                                                         text -> VI. A new one is laid out, an old one keeps its
                                                         layout and look; notes tell what is left out or overlaps
  lv check X.vi|DIR...                                   does LabVIEW accept it, and if not, why
  lv run   X.vi ["control=json" ...] [--seconds N] [--probe UID[.TERMINAL]]... [--png FILE] [--data FILE]
                                                         run it, print indicators, charts and probes as JSON;
                                                         a VI still running after N s (30) is read, then stopped
  lv see   X.vi [--diagram | --under UID] [-o FILE.png]  picture of the front panel, of the diagram, or of one piece:
                                                         a structure, a frame (shown even when hidden), a node
  lv layout X.vi ["OP ..." ...] [-o FILE.png]            where each object and wire is, and what overlaps; or change it:
                                                         "space X,Y DX,DY"   Ctrl+drag, negative closes a gap
                                                         "move UID X,Y"      on the diagram, a control's terminal too
                                                         "panel UID X,Y"     a control on the front panel
                                                         "route WIRE [X | X,Y ...]"  automatic, or through these points
                                                         "clean"             LabVIEW's Clean Up Diagram
  lv refresh X.vi|DIR... [--discard] | --cache           make the LabVIEW the user has open reload files from disk
  lv find  TEXT...                                       terminals of a node, path and pane of a subVI
  lv diff  A.vi B.vi | [REV:]X.vi                        what changed, one line each; REV is a git commit or branch,
                                                         X.vi alone means since the last commit
  lv merge BASE.vi OURS.vi THEIRS.vi [-o M.vi] | X.vi    three-way merge into OURS, checked by LabVIEW; conflicts are
                                                         listed, not guessed. X.vi alone: the one git has in conflict

read, find and diff never need LabVIEW. The others start it and quit it again; a LabVIEW the user already has open
is used as it is and is left open.
"""
import contextlib
import hashlib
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
import traceback
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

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
import lvkeep  # noqa: E402
import lvtext  # noqa: E402


class Fail(Exception):
    """A message for the agent, printed without a traceback."""


def win(path):
    """A Windows path from what a shell hands over, /mnt/c/... from WSL included."""
    m = re.match(r"/(?:mnt/)?([a-zA-Z])(/.*)?$", path)
    return Path(f"{m[1]}:{m[2] or '/'}" if m else path).absolute()


# ---- the engine: labview-mcp's reader and composer, called in this process ------------------------------------------

def _engine(module, argv):
    """Run the vendored script's main(argv). Returns (exit code, stdout, stderr)."""
    import lvheap
    import worker
    lvheap.run_pylabview = worker._inproc_pylabview  # no second python per VI
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = __import__(module).main(argv)
        except SystemExit as e:
            code = worker._exit_code(e)
        except Exception as e:  # a construct the engine trips over, worth one line and not a traceback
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


def compose(full_xml, vi, old=None):
    """Build the VI, laid out like the VI `old` where one is given. Returns (how it was laid out, what the composer
    had to leave out)."""
    import aixml2vi
    if old:
        try:
            aixml2vi.Composer.keep = lvkeep.Keep(old)
            return compose(full_xml, vi)
        except Exception as e:                                # the layout is a nicety, the code is not
            if "UNSUPPORTED" in str(e):
                raise
            if os.environ.get("LV_DEBUG"):
                traceback.print_exc()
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
    _new_size(vi)
    kept = [l.split(": ", 1)[1] for l in so.splitlines() if l.startswith("layout: ")]
    return ", ".join(kept) or "auto layout", [l for l in so.splitlines() if re.search(r"not composed|skipped comment|left off", l)]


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
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq LabVIEW.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True).stdout
    return {int(m) for m in re.findall(r'^"LabVIEW\.exe","(\d+)"', out, re.M | re.I)}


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

    def geometry(self, vi, uids):
        """uid -> (x, y, width, height, joints)"""
        helper = _helper("geometry")

        def go(app):
            got = _ask(app, helper, {"path": str(vi), "uids": uids}, "position", "size", "joints")
            return {u: (*p, *s, [int(n) for n in re.findall(r"<Val>(-?\d+)</Val>", j)]) for u, p, s, j in zip(uids, *got)}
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

    def in_memory(self, vis):
        """(vi, its reference there, why it must be left alone or "") for each copy of the VIs that LabVIEW has loaded.
        A VI open from a project is another copy than the one opened on its own."""
        want = {}
        for v in vis:
            want.setdefault(v.name.lower(), []).append(v)
        helper, edited, norm = _helper("unsaved"), _helper("edited"), lambda p: os.path.normcase(str(p))

        def go(app):
            unsaved = {norm(p) for p in _ask(app, helper, {}, "unsaved")[0] or ()}

            def state(place, ref, v):
                if ref.ExecState > 1:
                    return "is running"
                if norm(v) not in unsaved:
                    return ""
                # a VI that LabVIEW compiled when it loaded it stays on that list, even after a save
                recompiled = place is app and not _ask(app, edited, {"path": str(v)}, "edited")[0]
                return "recompiled" if recompiled else "has unsaved changes"
            found = []
            for place in (app, *(p.Application for p in app.AllProjects or ())):
                place._FlagAsMethod("GetVIReference")
                for name in place.ExportedVIs or ():
                    for v in want.get(name.rpartition(":")[2].lower(), ()):
                        with contextlib.suppress(Fail):  # another file of that name is the one in memory
                            ref = _open(place, v)
                            if norm(ref.Path) == norm(v):
                                found.append((v, ref, state(place, ref, v)))
            return found
        return [(v, ref, why if why != "recompiled" else "has unsaved changes" if self._moved(v) else "") for v, ref, why in self.call(go)]

    def _moved(self, vi):
        """Is an object or wire of the VI in memory elsewhere than in its file? LabVIEW does not count a move by a script
        as an edit, so this looks for itself."""
        copy = vi.with_name(f"{vi.stem}.lv-saved.vi")
        try:
            shutil.copyfile(vi, copy)
            s, at = _layout(self, copy)
            return self.geometry(vi, list(at)) != at
        finally:
            self.call(lambda app: None)  # LabVIEW has let go of the copy
            _drop(copy)

    def reload(self, found):
        def go(app):
            # twice: the first load compiles, which LabVIEW counts as an unsaved change, the second takes it from the cache
            for v, ref, _ in found * 2:
                try:
                    ref.Revert()
                except Exception as e:
                    raise Fail(f"LabVIEW did not reload {v.name}: {_why(e)}") from None
        self.call(go)


def _helper(name, **places):
    """One of the VIs in helpers/, composed when it is first needed. `places` fill the @NAME@s in its text."""
    src = HERE / "helpers" / f"{name}.xml"
    vi = CACHE / (name + ("-" + hashlib.sha1(repr(places).encode()).hexdigest()[:8] if places else "") + ".vi")
    if not vi.exists() or vi.stat().st_mtime < src.stat().st_mtime:
        CACHE.mkdir(parents=True, exist_ok=True)
        text = src.read_text(encoding="utf8")
        for k, x in places.items():
            text = text.replace(f"@{k}@", escape(x, {'"': "&quot;"}))
        compose(from_compact(text, vi), vi)
    return vi


def _ask(app, helper, inputs, *outputs):
    h = _open(app, helper)
    for k, x in inputs.items():
        h.SetControlValue(k, x)
    h.Run(False)
    return [h.GetControlValue(k) for k in outputs]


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
    import html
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


def cmd_read(paths, opt):
    for p in map(win, paths):
        text = to_compact(read_full(p), p)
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
    import lvheap
    import worker
    lvheap.run_pylabview = worker._inproc_pylabview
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
    import lvheap
    el = lvheap.Bundle(aixml2vi._extract_callee(str(vi))).main.find("LVSR/Section/Instrument")
    return el is not None and el.get("Type") == "Global"


def _swap(lv, draft, v):
    """Put the draft in place. When that breaks a VI that calls this one, put the old file back."""
    callers = [c for c in _callers(v) if lv.errors(c) is None]
    reload = lambda: lv.before and lv.reload(lv.in_memory([v]))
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
    os.replace(draft, v)
    if lv and lv.before:
        lv.reload(lv.in_memory([v]))
        lv.call(lambda app: _open(app, v).ExecState and None)  # compiled now, else it has unsaved changes when the user opens it


def cmd_write(paths, opt):
    if len(paths) % 2 or not paths:
        raise Fail("usage: lv write X.xml X.vi [Y.xml Y.vi ...] [--replace] [--no-check]")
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
                new = from_compact(x.read_text(encoding="utf8"), v)
                how, swap, notes = "new", False, []
                if v.exists():
                    if lv:
                        lv.busy(v)
                    old = read_full(v)
                    changed = _only_constants(old, new)
                    if changed == []:
                        print(f"{v.name}: no change")
                        continue
                    if changed and patch_constants(v, changed, new, draft):
                        how = f"{len(changed)} constant(s) changed in place, layout kept"
                    elif _is_global(v):
                        raise Fail("a global VI cannot be rebuilt, its users would lose their links. Change it in LabVIEW.")
                    else:
                        how, swap = "diagram rebuilt", True
                        if not lvtext.PI.search(new):
                            new = _trailers(old, new)
                if not draft.exists():
                    laid, notes = compose(new, draft, v if swap else None)
                    unlinked, relinked = _relink(lv, new, draft)
                    notes += unlinked + _lost(new, draft, relinked)
                    how += f", {laid}" if swap else ""
                state = "NOT checked in LabVIEW"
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
                    if how == "new" or swap:
                        notes += _overlaps(lv, draft, v if swap else None)
                if lv and swap:
                    if n := _swap(lv, draft, v):
                        state += f", and so are its {n} caller(s)" if "accepts" in state else ""
                else:
                    _put(lv, draft, v)
                print(f"{v.name}: {how}, {state} ({time.perf_counter() - t:.1f} s)", *notes, sep="\n  note: ")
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
            out = [f"#{u} now sticks out of its structure. Make room with space, or move it back"
                   for u in lvlayout.outside(draft, [x["uid"] for name, x in steps if name == "move"])] + _overlaps(lv, draft)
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
        raise Fail("usage: lv see X.vi [--diagram | --under UID] [-o FILE.png]")
    vi, uid = win(paths[0]), opt.get("--under")
    what = "diagram" if opt.get("--diagram") or uid else "panel"
    to = win(opt["-o"]) if "-o" in opt else CACHE / "see" / f"{vi.stem}.{uid or what}.png"
    if uid:
        return _see_piece(vi, uid, to)
    with LabVIEW_() as lv:
        lv.see(vi, **{what: to})
    print(to)


def _see_piece(vi, uid, to):
    """Picture a copy of the VI that has the wanted frames on show, and cut the piece out."""
    import lvlayout
    from PIL import Image
    copy = vi.with_name(f"{vi.stem}.lv-see.vi")
    try:
        shutil.copyfile(vi, copy)
        box, drawn, wires, structure = lvlayout.show(copy, uid)
        _new_size(copy)
        with LabVIEW_() as lv:
            lv.see(copy, diagram=to)
            joints = [a[4] for a in lv.geometry(copy, wires).values()] if wires else []
            lv.call(lambda app: None)  # LabVIEW has let go of the copy
    finally:
        _drop(copy)
    # the picture starts where the first object or wire does, a wire is drawn with 3 px around it
    top = min([r[0] for r in drawn] + [y - 3 for j in joints for y in j[1::8]])
    left = min([r[1] for r in drawn] + [x - 3 for j in joints for x in j[0::8]])
    edge = 12 if structure else 90
    with Image.open(to) as im:
        crop = (max(0, box[1] - left - edge), max(0, box[0] - top - edge), min(im.width, box[3] - left + edge), min(im.height, box[2] - top + edge))
        if crop[0] >= crop[2] or crop[1] >= crop[3]:
            print("note: the piece was not found in the picture, this is the whole diagram")
        else:
            im.crop(crop).save(to)
    print(to)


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
        raise Fail("usage: lv diff A.vi B.vi, lv diff X.vi (what changed since the last commit), or lv diff REV:X.vi X.vi")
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
        raise Fail("usage: lv merge BASE.vi OURS.vi THEIRS.vi [-o M.vi], or lv merge X.vi while git has X.vi in conflict")
    with _versions(*args) as (here, base, ours, theirs):
        v = win(opt["-o"]) if "-o" in opt else here
        if here.read_bytes() != ours.read_bytes() and v == here:
            raise Fail(f"{v} is not the version of ours any more. -o M.vi writes the merge elsewhere.")
        b, o, t = map(read_full, (base, ours, theirs))
        # A side that changed nothing: the file of the other side is the merge, with its look and layout.
        whole = ours if not lvmerge.changes(b, t) else theirs if not lvmerge.changes(b, o) else None
        text, clashes = lvmerge.merge(b, o, t)
        text = text.replace(f'_name="{escape(ours.name)}"', f'_name="{escape(v.name)}"', 1)  # ours may be a copy out of git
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


def main(argv):
    sys.stdout.reconfigure(encoding="utf8")
    if not argv or argv[0] in ("-h", "--help") or f"cmd_{argv[0]}" not in globals():
        print(__doc__.strip())
        return 0 if argv and argv[0] in ("-h", "--help") else 2
    opt, args, rest = {}, [], argv[1:]
    while rest:
        a = rest.pop(0)
        if a in ("-o", "--under", "--seconds", "--png", "--data", "--probe"):
            if not rest:
                print(f"{a} needs a value")
                return 2
            if a == "--probe":
                opt.setdefault(a, []).append(rest.pop(0))
            else:
                opt[a] = rest.pop(0)
        elif a.startswith("--"):
            opt[a] = True
        else:
            args.append(a)
    try:
        return globals()[f"cmd_{argv[0]}"](args, opt) or 0
    except (Fail, ValueError, OSError, ET.ParseError) as e:
        print(e)
        return 1


if __name__ == "__main__":
    sys.stdout.flush()
    code = main(sys.argv[1:])
    sys.stdout.flush()
    os._exit(code)
