r"""Times every lv command and checks that a faster lv still gives the same results.

  python bench.py corpus  DIR                    copy the corpus: LabVIEW 2026's own examples and this repo's, as one project
  python bench.py files   DIR OUT.json [options] no LabVIEW: read, layout, rebuild and write again every VI, hash each result
  python bench.py cli     DIR OUT.json [options] the commands an agent runs, one process each: time, output, VIs, pictures,
                                                 and what must not happen: edits that are refused, merges that clash
  python bench.py edits   DIR OUT.json [options] one small code edit in every VI of DIR, a copy of a real project: how many
                                                 lv refuses, rebuilds or edits in place, and which uids each keeps
  python bench.py compare OLD.json NEW.json      the differences in results, and a table of the times

Options: --lv ROOT   the lv-agent folder to measure (default: the one this file is in)
         --step N    files: every Nth VI only      --runs N   cli: repeat N times, the median counts (3)
         --no-labview   cli: only the commands that work on files
         --first        cli: delete what lv keeps of VIs it has read (bundles, install.json) before each command

Run it with vendor\labview-mcp\tools\pylabview\runtime\python.exe. DIR must be a scratch folder: `cli` and `edits` write VIs there
and open them in LabVIEW. `cli` gives warm times while a LabVIEW is open, also the one that lv keeps: `lv quit` before a command gives its cold time.
"""
import ctypes
import hashlib
import json
import os
import re
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
EXAMPLES = Path(r"C:\Program Files\National Instruments\LabVIEW 2026\examples")
KINDS = (".vi", ".ctl", ".vim", ".vit", ".lvclass", ".lvlib")


def sha(data):
    return hashlib.sha256(data.encode("utf8", "surrogatepass") if isinstance(data, str) else data).hexdigest()[:16]


def _python(lv_root):
    """The runtime of the measured tool: it brings its own pylabview, whatever is on the path."""
    return lv_root / r"vendor\labview-mcp\tools\pylabview\runtime\python.exe"


def corpus(root):
    project = root / "project"
    for f in EXAMPLES.rglob("*"):
        if f.suffix.lower() in KINDS:
            to = project / f.relative_to(EXAMPLES)
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, to)
    (project / "bench.lvproj").write_text('<?xml version="1.0" encoding="UTF-8"?>\n<Project Type="Project" LVVersion="26008000">\n'
                                          '\t<Item Name="My Computer" Type="My Computer">\n\t\t<Item Name="Dependencies" Type="Dependencies"/>\n\t\t<Item Name="Build Specifications" Type="Build"/>\n\t</Item>\n</Project>\n', encoding="utf8")
    print(len(list(project.rglob("*.vi"))), "VIs in", project)


def _resource(vi):
    """The VI's bytes without the padding after the end of the resource file, which depends on the time. The header names
    the place and the size of the last part, the map of the resources."""
    data = vi.read_bytes()
    return data[:sum(struct.unpack(">II", data[16:24]))]


# ---- files: every VI through the parser, the layout code, the packer and the composer --------------------------------

def _one(vi):
    """What lv makes of one VI. A step that fails gives its message: that has to stay the same too."""
    import lvdiagram
    import lvfile
    import lvheap
    import lvkeep
    import lvlayout
    import lvtext
    out, times = {}, {}

    def step(name, do):
        t = time.perf_counter()
        try:
            got = do()
        except BaseException as e:
            got, out[name] = None, f"{type(e).__name__}: {re.sub(r"[A-Za-z]:[\\/][^ ']*", 'PATH', str(e))[-300:]}"
        else:
            out[name] = sha(got if isinstance(got, (bytes, str)) else repr(got))
        times[name] = time.perf_counter() - t
        return got

    def extract(tmp):
        main = Path(lvheap.extract(str(vi), tmp))
        return main, [(f.name, sha(f.read_bytes())) for f in sorted(Path(tmp).iterdir()) if f.is_file()]

    def rebuild():
        with tempfile.TemporaryDirectory() as tmp:
            main, _ = extract(tmp)
            lvheap.rebuild(str(main), tmp + r"\new.vi")
            return Path(tmp, "new.vi").read_bytes()

    def compose(full, old=None):
        with tempfile.TemporaryDirectory() as tmp:
            new = Path(tmp) / "a" / "b" / "c" / vi.name       # the composer looks for callees two folders up: not among the
            new.parent.mkdir(parents=True)                    # copies of the other workers
            said = lvkeep.compose(full, new, old) if old else lvfile.compose(full, new)
            return repr(said).encode() + _resource(new)

    with tempfile.TemporaryDirectory() as tmp:
        step("extract", lambda: extract(tmp)[1])
    full = step("read", lambda: lvfile.read(vi))
    if full:
        step("text", lambda: lvtext.to_compact(full, vi))
        s = step("scene", lambda: lvlayout.scene(vi))
        out["scene"] = out["scene"] if s is None else sha(repr((s.diagram, sorted(s.terminal.items()), s.wires)))
        if s:
            step("outside", lambda: sorted(lvlayout.outside(lvdiagram.Heap.of(vi), s).items()))
        step("write new", lambda: compose(full))
        step("write over", lambda: compose(full, vi))
    step("rebuild", rebuild)
    return out, times


def _vis(root, every):
    return sorted(p for p in (root / "project").rglob("*") if p.suffix.lower() in (".vi", ".vim") and p.parent.name != "bench")[::every]


def worker(root, out, lv_root, every, k, n):
    """The k-th of n processes of `files`."""
    sys.path.insert(0, str(lv_root / "src"))
    import random
    import lv  # noqa: F401  it puts the engine on the path
    random.getrandbits = lambda bits: 0                       # the composer's two random ids
    out.write_text(json.dumps({str(v.relative_to(root)): _one(v) for v in _vis(root, every)[k::n]}), encoding="utf8")


def files(root, out, lv_root, every):
    t, n = time.perf_counter(), min(16, os.cpu_count() // 2)
    parts = [out.with_suffix(f".{k}") for k in range(n)]
    # The workers are those of the measured tool, as only its own bench knows its functions: OUT.json is what versions share.
    with tempfile.TemporaryDirectory() as cache:              # empty: "extract" is a first read, the steps after it are not
        env = {**os.environ, "LABVIEWMCP_CACHE_DIR": cache}
        jobs = [subprocess.Popen([str(_python(lv_root)), str(lv_root / "bench/bench.py"), "worker", str(root), str(p), str(k), str(n), "--lv", str(lv_root), "--step", str(every)], env=env)
                for k, p in enumerate(parts)]
        if any([j.wait() for j in jobs]):
            raise SystemExit("a worker failed")
    res = {k: r for p in parts for k, r in json.loads(p.read_text(encoding="utf8")).items()}
    for p in parts:
        p.unlink()
    out.write_text(json.dumps({"kind": "files", "wall": time.perf_counter() - t, "results": {k: r for k, (r, _) in sorted(res.items())},
                               "times": {k: t for k, (_, t) in sorted(res.items())}}, indent=1), encoding="utf8")
    print(f"{len(res)} VIs in {time.perf_counter() - t:.1f} s")


# ---- cli: what an agent runs -----------------------------------------------------------------------------------------

BIG = r"Mathematics\Probability and Statistics\Display Continuous Probability Distributions.vi"


def script(work, project, labview, lv_root):
    """(name, arguments, files that the command makes or changes). What stands between two of them is not timed."""
    scale, big = work / "scale.vi", work / "big.vi"
    x, edit, rebuilt = work / "scale.xml", work / "edit.xml", work / "rebuilt.xml"
    yield "read small", ["read", scale], []
    yield "read small -o", ["read", scale, "-o", work / "out.xml"], [work / "out.xml"]
    yield "read big", ["read", big], []
    yield "read big --outline", ["read", big, "--outline"], []
    yield "read --under", ["read", scale, "--under", "4"], []
    yield "read no such file", ["read", work / "none.vi"], []
    yield "read, option misspelled", ["read", scale, "--outlin"], []
    yield "layout, no file", ["layout"], []
    yield "grep first run", ["grep", "Multiply", project, "--files"], []
    yield "grep again", ["grep", "Multiply", project, "--files"], []
    yield "grep lines", ["grep", "Multiply", work], []
    yield "find node", ["find", "Multiply"], []
    yield "find VI", ["find", "Simple Error Handler.vi"], []
    yield "diff files", ["diff", scale, work / "changed.vi"], []
    yield "diff big", ["diff", big, work / "big2.vi"], []
    yield "write --no-check", ["write", rebuilt, work / "unchecked.vi", "--no-check"], [work / "unchecked.vi"]
    if not labview:
        return
    yield "write new", ["write", x, work / "new.vi"], [work / "new.vi"]
    _prepare(lv_root, "read", work / "new.vi", "-o", edit)
    edit.write_text(edit.read_text(encoding="utf8").replace('uid="3" value="2"', 'uid="3" value="3"'), encoding="utf8")
    trap = work / "trap"                                      # lv called in a folder that has modules of the same names
    trap.mkdir()
    for f in (lv_root / "src").glob("lv?*.py"):
        (trap / f.name).write_text(f"raise SystemExit('{f.name} is from the current folder')", encoding="utf8")
    here = os.getcwd()
    os.chdir(trap)
    yield "write beside other code", ["write", rebuilt, work / "trapped.vi"], [work / "trapped.vi"]
    os.chdir(here)
    yield "write in place", ["write", edit, work / "new.vi", "--replace"], [work / "new.vi"]
    yield "write rebuild", ["write", rebuilt, work / "new.vi", "--replace"], [work / "new.vi"]
    yield "check", ["check", work / "new.vi"], []
    yield "run", ["run", work / "new.vi", "in=[1,2.5]"], []
    yield "run --probe", ["run", work / "new.vi", "in=[1,2.5]", "--probe", "7"], []
    yield "run --png", ["run", work / "new.vi", "in=[1,2.5]", "--png", work / "run.png"], [work / "run.png"]
    yield "see panel", ["see", work / "new.vi", "-o", work / "panel.png"], [work / "panel.png"]
    yield "see --diagram", ["see", work / "new.vi", "--diagram", "-o", work / "diagram.png"], [work / "diagram.png"]
    yield "see --under", ["see", work / "new.vi", "--under", "7", "--mark", "7", "-o", work / "under.png"], [work / "under.png"]
    yield "see --changed", ["see", work / "new.vi", "--changed", "-o", work / "diff.png"], [work / "diff.png"]
    yield "layout list", ["layout", work / "new.vi"], []
    yield "layout space", ["layout", work / "new.vi", "space 200,0 20,0"], [work / "new.vi"]
    yield "refresh", ["refresh", work / "new.vi"], []
    yield "merge", ["merge", scale, work / "changed.vi", scale, "-o", work / "merged.vi"], [work / "merged.vi"]
    yield from _placement(work, lv_root)
    yield from _refusals(work, lv_root)
    yield from _merges(work, lv_root)
    yield "big: layout list", ["layout", big], []
    yield "big: see --diagram", ["see", big, "--diagram", "-o", work / "bigd.png"], [work / "bigd.png"]
    yield "big: write in place", ["write", work / "bigedit.xml", big, "--replace"], [big]


def _edit(lv_root, work, name, *changes, of="laid.vi"):
    """A copy `name`.vi of a VI and its text with the changes, (pattern, replacement): (name.xml, name.vi). Tunnels have
    the uids that LabVIEW gave them, so a change that names one is a pattern."""
    x, v = work / f"{name}.xml", work / f"{name}.vi"
    shutil.copyfile(work / of, v)
    _prepare(lv_root, "read", v, "-o", x)
    text = x.read_text(encoding="utf8")
    for old, new in changes:
        text, n = re.subn(old, new, text)
        assert n == 1, f"{name}: {n} of {old!r} in {text}"
    x.write_text(text, encoding="utf8")
    return x, v


def _placement(work, lv_root):
    """Where new code and comments go, and the operations of lv layout."""
    shutil.copyfile(work / "new.vi", work / "laid.vi")
    _prepare(lv_root, "write", work / "scale.xml", work / "laid.vi", "--replace")
    node = '<Node _name="Increment" uid="41" {} inputs="x:7" outputs="x+1"/>'
    after = lambda where: (r'outputs="x\*y"/>', r"\g<0>" + node.format(where))
    out = ('mode="index" in="7"', 'mode="index" in="41"')
    said = '<FreeLabel comment="twice\\\\0Aas much" {}/>'
    for name, changes in {
        "near": [after('near="7"')], "below": [after('below="7"')],
        "push right": [after('near="7" push="right"'), out], "push down": [after('below="7" push="down"'), out],
        "comment near": [("</VI>", said.format('near="4"') + "</VI>")],
        "comment with code": [after('near="7"'), ("</VI>", said.format("") + "</VI>")],
        "new control": [("</VI>", '<Control _name="gain" type="double" uid="60" value="1"/></VI>')],
    }.items():
        x, v = _edit(lv_root, work, name, *changes)
        yield f"write {name}", ["write", x, v, "--replace"], [v]
    x, v = _edit(lv_root, work, "comment reworded", ("twice", "three times"), of="comment near.vi")
    yield "write comment reworded", ["write", x, v, "--replace"], [v]
    x, v = _edit(lv_root, work, "comment removed", (r"\s*<FreeLabel [^>]*>", ""), of="comment near.vi")
    yield "write comment removed", ["write", x, v, "--replace"], [v]
    x, v = _edit(lv_root, work, "node removed", (r'\s*<Node _name="Increment"[^>]*/>', ""), of="near.vi")
    yield "write node removed", ["write", x, v, "--replace"], [v]
    x, v = _edit(lv_root, work, "rewired", (r'inputs="(\w):(\d+),(\w):(\d+)"', r'inputs="\1:\4,\3:\2"'))
    yield "write rewired", ["write", x, v, "--replace"], [v]
    x, v = _edit(lv_root, work, "described", (r'description="Scales a list\."', 'description="Scales a list by two."'))
    yield "write description", ["write", x, v, "--replace"], [v]
    x, v = _edit(lv_root, work, "labeled", (r'<Constant type="double" uid="3"', '<Constant _name="factor" type="double" uid="3"'), after(""))
    yield "write constant gets a label", ["write", x, v, "--replace"], [v]
    x, v = _edit(lv_root, work, "relayout", after(""))
    yield "write --relayout", ["write", x, v, "--replace", "--relayout"], [v]
    x, v = _edit(lv_root, work, "unchanged")
    yield "write no change", ["write", x, v, "--replace"], [v]
    for name, *ops in (("move", "move 7 400,200"), ("route", "route 2 300"), ("panel", "panel 1 60,90"), ("clean", "clean"),
                       ("two", "space 0,0 40,40", "route 2")):
        v = work / f"layout {name}.vi"
        shutil.copyfile(work / "laid.vi", v)
        yield f"layout {name}", ["layout", v, *ops, "-o", v.with_suffix(".png")], [v, v.with_suffix(".png")]


def _refusals(work, lv_root):
    """Edits that must not go in: the VI stays as it was, and no working copy stays beside it."""
    x, v = _edit(lv_root, work, "broken", (r'(uid="7" inputs="\w:)\d+', r"\1"))
    yield "write broken", ["write", x, v, "--replace"], [v]
    yield "write without --replace", ["write", x, v], [v]
    x, v = _edit(lv_root, work, "unknown", ('_name="Multiply"', '_name="No Such Node"'))
    yield "write unknown node", ["write", x, v, "--replace"], [v]
    x, v = _edit(lv_root, work, "nowhere", (r'outputs="x\*y"/>', r'\g<0><Node _name="Increment" uid="41" near="999" inputs="x:7" outputs="x+1"/>'))
    yield "write near nothing", ["write", x, v, "--replace"], [v]
    yield "layout no such object", ["layout", v, "move 999 0,0"], [v]
    # a VI and one that calls it
    _edit(lv_root, work, "callee")
    (work / "caller.xml").write_text('''<VI _name="caller.vi">
 <Control _name="list" type="array{double}" uid="1" value="[]"/>
 <Control _name="error in" type="cluster{bool.status,int32.code,string.source}" uid="4" value="[false,0,]"/>
 <Call target="callee.vi" uid="2" inputs="in:1,error in:4" outputs="out,error out"/>
 <Indicator _name="scaled" type="array{double}" uid="3" value="[]" in="2.out"/>
 <Indicator _name="error out" type="cluster{bool.status,int32.code,string.source}" uid="5" value="[false,0,]" in="2.error out"/>
</VI>
''', encoding="utf8")
    yield "write caller", ["write", work / "caller.xml", work / "caller.vi"], [work / "caller.vi"]
    increment = (r'outputs="x\*y"/>', r'\g<0><Node _name="Increment" uid="41" inputs="x:7" outputs="x+1"/>')
    x, v = _edit(lv_root, work, "callee", increment)
    yield "write callee", ["write", x, v, "--replace"], [v, work / "caller.vi"]
    x, v = _edit(lv_root, work, "lee", increment)
    yield "write a name that ends another", ["write", x, v, "--replace"], [v]
    v = work / "callee.vi"
    shutil.copyfile(v, work / "callee.ok.vi")
    x, _ = _edit(lv_root, work, "callee", ('_name="in" type="array{double}"', '_name="in" type="array{string}"'),
                 (r'inputs="y:(\d+),x:\d+"', r'inputs="y:\1,x:\1"'), of="callee.ok.vi")
    yield "write breaks its caller", ["write", x, v, "--replace"], [v, work / "caller.vi"]
    yield "check folder", ["check", work / "caller.vi", v, work / "broken.vi"], []
    yield "write two, one bad", ["write", work / "unknown.xml", work / "bad.vi", work / "scale.xml", work / "good.vi"], [work / "bad.vi", work / "good.vi"]
    (work / "endless.xml").write_text('''<VI _name="endless.vi">
 <Constant type="bool" uid="1" value="false"/>
 <Structure _name="While Loop" uid="2" count="2.value">
  <Tunnel _id="In1" uid="3" in="1"/>
  <Condition uid="4" value="stop" inputs="value:3"/>
 </Structure>
</VI>
''', encoding="utf8")
    _prepare(lv_root, "write", work / "endless.xml", work / "endless.vi")
    yield "run endless", ["run", work / "endless.vi", "--seconds", "1"], []
    yield "run no such control", ["run", v, "gain=1"], []
    yield "run no such probe", ["run", v, "--probe", "999"], []


def _merges(work, lv_root):
    three, four, more = (_edit(lv_root, work, n, c) for n, c in (
        ("three", ('uid="3" value="2"', 'uid="3" value="3"')), ("four", ('uid="3" value="2"', 'uid="3" value="4"')),
        ("more", (r'outputs="x\*y"/>', r'\g<0><Node _name="Increment" uid="41" inputs="x:7" outputs="x+1"/>'))))
    for x, v in (three, four, more):
        _prepare(lv_root, "write", x, v, "--replace")
    base, (_, three), (_, four), (_, more) = work / "laid.vi", three, four, more
    yield "merge both", ["merge", base, three, more, "-o", work / "both.vi"], [work / "both.vi"]
    yield "merge conflict", ["merge", base, three, four, "-o", work / "clash.vi"], [work / "clash.vi", work / "clash.merge.xml"]
    git = lambda *a, **kw: subprocess.run(["git", "-C", str(work), *a], check=True, capture_output=True, **kw).stdout
    for name, theirs in (("git", more), ("git clash", four)):     # the state in which `git merge` leaves a binary file
        v = work / f"{name}.vi"
        shutil.copyfile(three, v)
        blobs = [git("hash-object", "-w", str(f)).decode().strip() for f in (base, three, theirs)]
        git("update-index", "--index-info", input="".join(f"100644 {b} {n}\t{v.name}\n" for n, b in enumerate(blobs, 1)).encode())
        yield f"merge from {name}", ["merge", v], [v, v.with_suffix(".merge.xml")]


def _tool(lv_root, *args, env=None):
    """(seconds, exit code, output) of one lv command, run as an agent runs it: through lv.exe where the lv measured has one."""
    exe = lv_root / "lv.exe"
    cmd = [str(exe)] if exe.exists() else [str(_python(lv_root)), str(lv_root / "src" / "lv.py")]
    t = time.perf_counter()
    r = subprocess.run([*cmd, *map(str, args)], capture_output=True, env=env)
    return time.perf_counter() - t, r.returncode, (r.stdout + r.stderr).decode("utf8", "replace")


def _prepare(lv_root, *args):
    """A command that only makes what the next step needs. The steps after a failed one would measure something else."""
    _, code, said = _tool(lv_root, *args)
    assert code == 0, f"lv {' '.join(map(str, args))}: exit {code}: {said}"


def _result(f, lv_root, labview):
    """A file as something that two runs can share: a PNG by its pixels, a VI by its text and by where everything is on it,
    as LabVIEW writes dates into it."""
    if not f.exists():
        return "not there"
    if f.suffix == ".png":
        from PIL import Image
        im = Image.open(f).convert("RGB")
        return f"{im.size} {sha(im.tobytes())}"
    if f.suffix == ".vi":
        return f"text {sha(_tool(lv_root, 'read', f)[2])}" + (f", layout {sha(_tool(lv_root, 'layout', f)[2])}" if labview else "")
    return sha(f.read_bytes())


def cli(root, out, lv_root, runs, labview, first):
    project, work = root / "project", root / "project" / "bench"
    cache = root / "cache"                                    # grep's texts: the first run has to be a first run
    res, times = {}, {}
    sys.path.insert(0, str(REPO / r"vendor\labview-mcp\tools\pylabview\runtime\app"))
    for n in range(runs):
        if work.exists():                                     # git's files are read-only
            shutil.rmtree(work, onexc=lambda do, f, _: (os.chmod(f, 0o600), do(f)))
        work.mkdir()
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        text = (REPO / "examples" / "scale.xml").read_text(encoding="utf8")
        edit = text.replace('uid="3" value="2"', 'uid="3" value="3"')
        (work / "scale.xml").write_text(text, encoding="utf8")
        (work / "edit.xml").write_text(edit, encoding="utf8")
        (work / "rebuilt.xml").write_text(edit.replace('in="7"/>\n </Structure>', 'in="41"/>\n  <Node _name="Increment" uid="41" inputs="x:7" outputs="x+1"/>\n </Structure>'), encoding="utf8")
        shutil.copyfile(project / BIG, work / "big.vi")
        shutil.copyfile(project / BIG, work / "big2.vi")
        for a, b in (("scale.xml", "scale.vi"), ("rebuilt.xml", "changed.vi")):
            _prepare(lv_root, "write", work / a, work / b, "--no-check")
        _prepare(lv_root, "read", work / "big.vi", "-o", work / "bigedit.xml")
        t = (work / "bigedit.xml").read_text(encoding="utf8")
        (work / "bigedit.xml").write_text(re.sub(r'(<Constant type="(?:double|int32)" uid="\d+" value=")[^"]*', r"\g<1>7", t, count=1), encoding="utf8")
        for f in ("scale.vi", "new.vi"):                      # the version that `see --changed` compares with
            if f == "scale.vi":
                shutil.copyfile(work / f, work / "new.vi")
            subprocess.run(["git", "-C", str(work), "add", f], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "-c", "user.name=bench", "-c", "user.email=bench@localhost", "commit", "-qm", "bench"], check=True)
        (work / "new.vi").unlink()
        shutil.rmtree(cache, ignore_errors=True)
        for name, args, made in script(work, project, labview, lv_root):
            env = {**os.environ, "LOCALAPPDATA": str(cache)} if args[0] == "grep" else None
            if first:
                kept = Path(os.environ["LOCALAPPDATA"], "lv-agent")
                shutil.rmtree(kept / "bundles", ignore_errors=True)
                (kept / "install.json").unlink(missing_ok=True)
            time.sleep(1)       # an agent takes longer between two commands: the Python that waits for the next is ready
            took, code, said = _tool(lv_root, *args, env=env)
            times.setdefault(name, []).append(took)
            got = {"exit": code, "said": re.sub(r"\d+\.\d+ s\b", "N s", said.replace(str(root), "ROOT")), **{f.name: _result(f, lv_root, labview) for f in made},
                   "left behind": sorted(f.name for f in work.iterdir() if ".lv-" in f.name or f.name.startswith("lv-"))}
            if n == 0:
                res[name] = got
            elif got != res[name]:
                res[name].setdefault("varies", []).append(got)
            print(f"{took:7.2f} s  {name}{'' if code == 0 else f'  exit {code}: {said.strip()[-300:]}'}", flush=True)
    out.write_text(json.dumps({"kind": "cli", "labview": labview, "results": res, "times": times}, indent=1), encoding="utf8")


# ---- edits ----------------------------------------------------------------------------------------------------------

ADDED = ' <Constant type="int32" uid="n1" value="7"/>\n <Node _name="Increment" uid="n2" inputs="x:n1" outputs="x+1"/>\n</VI>'


def edits(root, out, lv_root):
    """Adds a constant and a node that it feeds to every VI under root and writes it back. The result says of each VI
    whether lv took the edit and how, how long that was, and which of the uids it had are gone: other VIs' wires, probes
    and `lv diff` go by them."""
    res = {}
    uids = lambda text: set(re.findall(r' uid="(\d+)"', text))
    for vi in sorted(root.rglob("*.vi")):
        name, x = str(vi.relative_to(root)), vi.with_suffix(".bench.xml")
        _, code, was = _tool(lv_root, "read", vi)
        if code or "</VI>" not in was:
            res[name] = {"how": "not read", "said": was.strip()[-300:]}
        else:
            # as it came: a second \r in a line end would be a second line in a name that has two
            x.write_text(was[:was.rindex("</VI>")] + ADDED, encoding="utf8", newline="")
            took, code, said = _tool(lv_root, "write", x, vi, "--replace")
            now = _tool(lv_root, "read", vi)[2]
            how = "refused" if code else "in place" if "in place" in said else "rebuilt"
            res[name] = {"how": how, "s": round(took, 2), "said": said.strip()[-300:], "uids": len(uids(was)),
                         "uids gone": sorted(uids(was) - uids(now), key=int), "added": now.count('_name="Increment"') - was.count('_name="Increment"')}
            x.unlink()
        print(f"{res[name].get('s', 0):6.2f} s  {res[name]['how']:9} {name}", flush=True)
    out.write_text(json.dumps({"kind": "edits", "results": res}, indent=1), encoding="utf8")
    for how in ("in place", "rebuilt", "refused", "not read"):
        some = [r for r in res.values() if r["how"] == how]
        took = sorted(r["s"] for r in some if "s" in r)
        print(f"{len(some):4} {how}" + (f", median {statistics.median(took):.2f} s, slowest {took[-1]:.2f} s, "
                                        f"{sum(bool(r['uids gone']) for r in some)} with uids gone" if took and how != "refused" else ""))


# ---- compare ---------------------------------------------------------------------------------------------------------

def _plain(result):
    """A result without what the place of the tool and a moved line of its source change in an error message."""
    return {k: re.sub(r"\.py:\d+|(?<=No such file or director).*", "", v) if isinstance(v, str) else v for k, v in result.items()}


def compare(old, new):
    a, b = (json.loads(Path(p).read_text(encoding="utf8")) for p in (old, new))
    bad = 0
    for k in a["results"]:
        if k in b["results"] and _plain(a["results"][k]) != _plain(b["results"][k]):
            bad += 1
            x, y = a["results"][k], b["results"][k]
            print(f"DIFFERENT {k}:", *[f"  {f}: {str(x.get(f))[:1500]}\n   -> {str(y.get(f))[:1500]}" for f in {**x, **y} if x.get(f) != y.get(f)], sep="\n")
    same = len(a["results"].keys() & b["results"].keys()) - bad
    print(f"{same} results the same, {bad} different, {len(a['results'].keys() ^ b['results'].keys())} only in one of the two\n")
    if a["kind"] == "files":
        rows = {s: [sum(t.get(s, 0) for t in d["times"].values()) for d in (a, b)] for s in next(iter(a["times"].values()))}
        rows["the slowest read"] = [max(t.get("read", 0) for t in d["times"].values()) for d in (a, b)]
    else:
        rows = {k: [statistics.median(d["times"][k]) for d in (a, b)] for k in a["times"] if k in b["times"]}
    print("| | before, s | after, s | times faster |\n|---|---:|---:|---:|")
    for k, (x, y) in rows.items():
        print(f"| {k} | {x:.2f} | {y:.2f} | {x / y:.1f} |" if y else f"| {k} | {x:.2f} | {y:.2f} | |")
    return bool(bad)


def main(argv):
    opt = {"--lv": str(REPO), "--step": "1", "--runs": "3", "--no-labview": False, "--first": False}
    args = []
    while argv:
        a = argv.pop(0)
        if a in opt:
            opt[a] = True if opt[a] is False else argv.pop(0)
        else:
            args.append(a)
    lv_root = Path(opt["--lv"]).resolve()
    match args:
        case ["corpus", root]:
            return corpus(Path(root).resolve())
        case ["files", root, out]:
            return files(Path(root).resolve(), Path(out), lv_root, int(opt["--step"]))
        case ["worker", root, out, k, n]:
            return worker(Path(root), Path(out), lv_root, int(opt["--step"]), int(k), int(n))
        case ["cli", root, out]:
            return cli(Path(root).resolve(), Path(out), lv_root, int(opt["--runs"]), not opt["--no-labview"], opt["--first"])
        case ["edits", root, out]:
            return edits(Path(root).resolve(), Path(out), lv_root)
        case ["compare", old, new]:
            return compare(old, new)
    print(__doc__)
    return 2


if __name__ == "__main__":
    ctypes.windll.kernel32.SetErrorMode(1)
    sys.stdout.reconfigure(encoding="utf8")
    sys.exit(main(sys.argv[1:]))
