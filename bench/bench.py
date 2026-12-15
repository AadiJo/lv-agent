r"""Times every lv command and checks that a faster lv still gives the same results.

  python bench.py corpus  DIR                    copy the corpus: LabVIEW 2026's own examples and this repo's, as one project
  python bench.py files   DIR OUT.json [options] no LabVIEW: read, layout, rebuild and write again every VI, hash each result
  python bench.py cli     DIR OUT.json [options] the commands an agent runs, one process each: time, output, VIs, pictures
  python bench.py compare OLD.json NEW.json      the differences in results, and a table of the times

Options: --lv ROOT   the lv-agent folder to measure (default: the one this file is in)
         --step N    files: every Nth VI only      --runs N   cli: repeat N times, the median counts (3)
         --no-labview   cli: only the commands that work on files
         --first        cli: delete what lv keeps of VIs it has read (bundles, install.json) before each command

Run it with vendor\labview-mcp\tools\pylabview\runtime\python.exe. DIR must be a scratch folder: `cli` writes VIs there and
opens them in LabVIEW. With LabVIEW open, `cli` gives warm times, without one each command starts its own.
"""
import ctypes
import hashlib
import json
import os
import re
import shutil
import statistics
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
                                          '\t<Item Name="My Computer" Type="My Computer"/>\n</Project>\n', encoding="utf8")
    print(len(list(project.rglob("*.vi"))), "VIs in", project)


# ---- files: every VI through the parser, the layout code, the packer and the composer --------------------------------

def _one(vi):
    """What lv makes of one VI. A step that fails gives its message: that has to stay the same too."""
    import lv
    import lvheap
    import lvlayout
    lv._engine("lvtext", [])                                  # sets the in-process pylabview, as lv itself does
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
        """The VI's bytes without the padding that _new_size puts after the end."""
        with tempfile.TemporaryDirectory() as tmp:
            lv._new_size = lambda vi: None
            new = Path(tmp) / "a" / "b" / "c" / vi.name       # the composer looks for callees two folders up: not among the
            new.parent.mkdir(parents=True)                    # copies of the other workers
            said = lv.compose(full, new, old)
            return repr(said).encode() + new.read_bytes()

    with tempfile.TemporaryDirectory() as tmp:
        step("extract", lambda: extract(tmp)[1])
    full = step("read", lambda: lv.read_full(vi))
    if full:
        step("text", lambda: lv.to_compact(full, vi))
        s = step("scene", lambda: lvlayout.scene(vi))
        out["scene"] = out["scene"] if s is None else sha(repr((s.diagram, sorted(s.terminal.items()), s.wires)))
        if s:
            step("outside", lambda: sorted(lvlayout.outside(vi, s).items()))
        step("write new", lambda: compose(full))
        step("write over", lambda: compose(full, vi))
    step("rebuild", rebuild)
    return out, times


def _vis(root, every):
    return sorted(p for p in (root / "project").rglob("*") if p.suffix.lower() in (".vi", ".vim") and p.parent.name != "bench")[::every]


def worker(root, out, lv_root, every, k, n):
    """The k-th of n processes of `files`."""
    sys.path.insert(0, str(lv_root))
    import random
    import lv  # noqa: F401  it puts the engine on the path
    random.getrandbits = lambda bits: 0                       # the composer's two random ids
    out.write_text(json.dumps({str(v.relative_to(root)): _one(v) for v in _vis(root, every)[k::n]}), encoding="utf8")


def files(root, out, lv_root, every):
    t, n = time.perf_counter(), min(16, os.cpu_count() // 2)
    parts = [out.with_suffix(f".{k}") for k in range(n)]
    with tempfile.TemporaryDirectory() as cache:              # empty: "extract" is a first read, the steps after it are not
        env = {**os.environ, "LABVIEWMCP_CACHE_DIR": cache}
        jobs = [subprocess.Popen([str(_python(lv_root)), __file__, "worker", str(root), str(p), str(k), str(n), "--lv", str(lv_root), "--step", str(every)], env=env)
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
    yield "grep first run", ["grep", "Multiply", project, "--files"], []
    yield "grep again", ["grep", "Multiply", project, "--files"], []
    yield "find node", ["find", "Multiply"], []
    yield "find VI", ["find", "Simple Error Handler.vi"], []
    yield "diff files", ["diff", scale, work / "changed.vi"], []
    yield "diff big", ["diff", big, work / "big2.vi"], []
    if not labview:
        return
    yield "write new", ["write", x, work / "new.vi"], [work / "new.vi"]
    _tool(lv_root, "read", work / "new.vi", "-o", edit)
    edit.write_text(edit.read_text(encoding="utf8").replace('uid="3" value="2"', 'uid="3" value="3"'), encoding="utf8")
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
    yield "big: layout list", ["layout", big], []
    yield "big: see --diagram", ["see", big, "--diagram", "-o", work / "bigd.png"], [work / "bigd.png"]
    yield "big: write in place", ["write", work / "bigedit.xml", big, "--replace"], [big]


def _tool(lv_root, *args, env=None):
    t = time.perf_counter()
    r = subprocess.run([str(_python(lv_root)), str(lv_root / "lv.py"), *map(str, args)], capture_output=True, env=env)
    return time.perf_counter() - t, r.returncode, (r.stdout + r.stderr).decode("utf8", "replace")


def _result(f, lv_root):
    """A file as something that two runs can share: a VI by its text, as LabVIEW writes dates into it, a PNG by its pixels."""
    if not f.exists():
        return "not there"
    if f.suffix == ".png":
        from PIL import Image
        im = Image.open(f).convert("RGB")
        return f"{im.size} {sha(im.tobytes())}"
    if f.suffix == ".vi":
        return sha(_tool(lv_root, "read", f)[2])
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
            _tool(lv_root, "write", work / a, work / b, "--no-check")
        big = _tool(lv_root, "read", work / "big.vi", "-o", work / "bigedit.xml")
        assert big[1] == 0, big[2]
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
            took, code, said = _tool(lv_root, *args, env=env)
            times.setdefault(name, []).append(took)
            got = {"exit": code, "said": re.sub(r"\d+\.\d+ s\b", "N s", said.replace(str(root), "ROOT")), **{f.name: _result(f, lv_root) for f in made}}
            if n == 0:
                res[name] = got
            elif got != res[name]:
                res[name].setdefault("varies", []).append(got)
            print(f"{took:7.2f} s  {name}{'' if code == 0 else f'  exit {code}'}", flush=True)
    out.write_text(json.dumps({"kind": "cli", "labview": labview, "results": res, "times": times}, indent=1), encoding="utf8")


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
        case ["compare", old, new]:
            return compare(old, new)
    print(__doc__)
    return 2


if __name__ == "__main__":
    ctypes.windll.kernel32.SetErrorMode(1)
    sys.stdout.reconfigure(encoding="utf8")
    sys.exit(main(sys.argv[1:]))
