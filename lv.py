"""lv: read, write, check and run LabVIEW VIs from a shell. Nothing stays running.

  lv read  X.vi... [--outline] [--under UID] [-o FILE]   VI -> compact AIXML
  lv write X.xml X.vi [Y.xml Y.vi ...] [--replace] [--no-check]
  lv check X.vi|DIR...                                   does LabVIEW accept it, and if not, why
  lv run   X.vi ["control=json" ...] [--timeout S]       run it, print the indicators as JSON
  lv find  TEXT...                                       terminals of a node, path and pane of a subVI
  lv diff  A.vi B.vi

read, find and diff never need LabVIEW. write, check and run start it and quit it again; a LabVIEW the user
already has open is used as it is and is left open.
"""
import contextlib
import difflib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import queue
import time
import traceback
import xml.etree.ElementTree as ET
from pathlib import Path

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


def compose(full_xml, vi):
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "in.xml"
        src.write_text(full_xml, encoding="utf8")
        code, so, se = _engine("aixml2vi", [str(src), str(vi)])
    if code or not vi.exists():
        lines = [l for l in se.splitlines() if l.strip()]
        why = [l for l in lines if "UNSUPPORTED" in l] or lines[-4:] or ["unknown reason"]
        raise Fail("cannot compose: " + "\n".join(why))
    _new_size(vi)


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
    full = lambda m: 'ctl="' + os.path.normpath(vi.parent / m[1].replace(r"\5C", "\\")).replace("\\", r"\5C") + '"'
    return re.sub(r'ctl="([^"]+)"', full, lvtext.unpack(text))


# ---- LabVIEW, on demand ---------------------------------------------------------------------------------------------

def _labview_pids():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq LabVIEW.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True).stdout
    return {int(m) for m in re.findall(r'^"LabVIEW\.exe","(\d+)"', out, re.M | re.I)}


class LabVIEW_:
    """One LabVIEW over ActiveX, on its own thread so that a hang has a deadline. It starts in the background as
    soon as the object exists, quits when the block ends, and never kills a LabVIEW it did not start."""

    def __enter__(self):
        self.before = _labview_pids()
        self.jobs = queue.Queue()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        return self

    def _loop(self):
        base = HERE / "vendor" / "pywin32"
        sys.path[:0] = [str(base / "win32"), str(base / "win32" / "lib"), str(base)]
        os.add_dll_directory(str(base / "pywin32_system32"))
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        app = err = None
        try:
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
        while (job := self.jobs.get()) is not None:
            fn, box, done = job
            try:
                if err:
                    raise Fail(f"LabVIEW did not start: {err}")
                box.append(fn(app))
            except Exception as e:
                box.append(e)
            done.set()
        del app
        pythoncom.CoUninitialize()

    def call(self, fn, timeout=90):
        box, done = [], threading.Event()
        self.jobs.put((fn, box, done))
        if not done.wait(timeout):
            ours = _labview_pids() - self.before
            for pid in ours:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
            raise Fail(f"LabVIEW gave no answer in {timeout} s" + (", stopped it. " if ours else ". It is the user's own, left running. ")
                       + "It is usually behind a dialog: open LabVIEW by hand once and look (licence wizard, missing VI search).")
        if isinstance(box[0], Exception):
            raise box[0]
        return box[0]

    def __exit__(self, *_):
        self.jobs.put(None)
        self.thread.join(20)

    def errors(self, vi):
        """None when LabVIEW would run the VI, else the lines of its Error List."""
        helper = CACHE / "errors.vi"
        if not helper.exists() or helper.stat().st_mtime < (HERE / "helpers" / "errors.xml").stat().st_mtime:
            CACHE.mkdir(parents=True, exist_ok=True)
            compose((HERE / "helpers" / "errors.xml").read_text(encoding="utf8"), helper)

        def ask(app):
            if _open(app, vi).ExecState != 0:
                return None
            h = _open(app, helper)
            h.SetControlValue("path", str(vi))
            h.Run(False)
            names, notes = ([_unxml(v) for v in re.findall(r"<Val>(.*?)</Val>", h.GetControlValue(k), re.S)] for k in ("errors", "details"))
            return list(dict.fromkeys(names)) or [h.GetControlValue("source") or "broken, LabVIEW lists no reason"]
        return self.call(ask)

    def run(self, vi, values, outputs, timeout):
        def go(app):
            v = _open(app, vi)
            for k, x in values.items():
                v.SetControlValue(k, x)
            v.Run(False)
            return {k: v.GetControlValue(k) for k in outputs}
        return self.call(go, timeout)


def _open(app, vi):
    try:
        v = app.GetVIReference(str(vi), "", False, 0)
    except Exception as e:
        info = getattr(e, "excepinfo", None)
        raise Fail(f"LabVIEW cannot load {vi.name}: {info[2] if info else e}") from None
    v._FlagAsMethod("Run", "SetControlValue", "GetControlValue")
    return v


def _unxml(s):
    import html
    return html.unescape(s).strip()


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
    old = v.with_name(f"{v.stem}.lv-old")
    os.replace(v, old)
    try:
        os.replace(draft, v)
        broken = {c.name: e for c in callers if (e := lv.errors(c))}
        if broken:
            raise Fail("it would break its callers, nothing written:\n  " + "\n  ".join(f"{n}: {'; '.join(e[:3])}" for n, e in broken.items()))
    except BaseException:
        os.replace(old, v)
        raise
    old.unlink()
    return len(callers)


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
                how, swap = "new", False
                if v.exists():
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
                        how, swap = "diagram rebuilt, auto layout", True
                        if not lvtext.PI.search(new):
                            new = _trailers(old, new)
                if not draft.exists():
                    compose(new, draft)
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
                if lv and swap:
                    if n := _swap(lv, draft, v):
                        state += f", and so are its {n} caller(s)" if "accepts" in state else ""
                else:
                    os.replace(draft, v)
                print(f"{v.name}: {how}, {state} ({time.perf_counter() - t:.1f} s)")
            except (Fail, ValueError, OSError, ET.ParseError) as e:
                bad = 1
                print(f"{v.name}: {e}")
            finally:
                draft.unlink(missing_ok=True)
    return bad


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


def cmd_run(args, opt):
    vi = win(args[0])
    root = ET.fromstring(lvtext.PI.sub("", read_full(vi)))
    plain = lambda s: re.sub(r"\\([0-9A-F]{2})", lambda m: chr(int(m[1], 16)), s)
    controls, outputs = ([plain(e.get("_name")) for e in root.iter(t)] for t in ("Control", "Indicator"))
    values = {}
    for a in args[1:]:
        k, eq, x = a.partition("=")
        if not eq or k not in controls:
            raise Fail(f"no control '{k}'. Controls: {', '.join(controls) or 'none'}")
        try:
            values[k] = json.loads(x)
        except ValueError:
            values[k] = x
    with LabVIEW_() as lv:
        if e := lv.errors(vi):
            raise Fail("broken, not run:\n  " + "\n  ".join(e))
        print(json.dumps(lv.run(vi, values, outputs, float(opt.get("--timeout", 30))), indent=1, default=str, ensure_ascii=False))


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


def cmd_diff(paths, opt):
    a, b = (to_compact(read_full(win(p)), win(p)).splitlines() for p in paths)
    print("\n".join(difflib.unified_diff(a, b, *paths, n=1, lineterm="")) or "same diagram and panel")


def main(argv):
    sys.stdout.reconfigure(encoding="utf8")
    if not argv or argv[0] in ("-h", "--help") or f"cmd_{argv[0]}" not in globals():
        print(__doc__.strip())
        return 0 if argv and argv[0] in ("-h", "--help") else 2
    opt, args, rest = {}, [], argv[1:]
    while rest:
        a = rest.pop(0)
        if a in ("-o", "--under", "--timeout"):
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
