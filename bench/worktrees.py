r"""Two worktrees of one project, one LabVIEW: does each command work on the VIs of its own worktree?

  python bench\worktrees.py DIR OUT.json [--lv ROOT]     makes the projects DIR\A and DIR\B, in which VIs of the same name differ,
                                                         and uses them in turn. OUT.json has each answer and what it should be

It runs the real lv, one process each, and starts with `lv quit`. DIR must not exist. Close your own LabVIEW first. An answer of the
other worktree is wrong, "refused" is right where LabVIEW has the VIs of both mixed up. It also looks whether lv runs a VI of the
project that has the name of one of its own, and whether it ends a LabVIEW in which the user has opened a window. Run it with vendor\labview-mcp\tools\pylabview\runtime\python.exe."""
import _winapi
import contextlib
import gc
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from lvfile import read_type  # noqa: E402
from lvproject import ADDONS, text  # noqa: E402
from lvsession import _connect, _disconnect, _open, is_open  # noqa: E402

PROJECT = """<?xml version='1.0' encoding='UTF-8'?>
<Project Type="Project" LVVersion="26008000">
	<Item Name="My Computer" Type="My Computer">
		<Item Name="Dependencies" Type="Dependencies"/>
		<Item Name="Build Specifications" Type="Build"/>
	</Item>
</Project>
"""
OUT = '<Indicator _name="out" type="{}" uid="9" value="" conIdx="4" in="{}"/>'
CALL = '<Call target="{}" uid="2" inputs="" outputs="out"/>' + OUT.format("double", "2.out")
LEAF = '<Constant type="double" uid="1" value="{}"/>' + OUT.format("double", 1)
# calls Leaf.vi until it is stopped
HANG = ('<Constant type="bool" uid="1" value="false"/><Constant type="int32" uid="6" value="20"/>'
        '<Structure _name="While Loop" uid="2" count="2.value"><Tunnel _id="In1" uid="3" in="1"/><Tunnel _id="In2" uid="7" in="6"/>'
        '<Node _name="Wait (ms)" uid="8" inputs="milliseconds to wait:7" outputs="millisecond timer value"/>'
        '<Call target="Leaf.vi" uid="5" inputs="" outputs="out"/><Condition uid="4" value="stop" inputs="value:3"/>'
        '<Tunnel _id="Out1" uid="10" in="5.out"/></Structure>' + OUT.format("double", 10))
TYPED = ('<Constant type="{}" ctl="Kind.ctl" uid="1" value="0"/><Node _name="Flatten To XML" uid="2" inputs="anything:1" outputs="xml string"/>'
         + OUT.format("string", "2.xml string"))
# notes that it ran
SPY = ('<Constant type="path" uid="1" value="{}"/><Constant type="string" uid="2" value="ran"/>'
       '<Node _name="Write to Text File" uid="4" inputs="file (use dialog):1,text:2" outputs="refnum out:"/>')
# a command that gets no answer, while the user opens a window in the LabVIEW of lv. Prints what it would have ended
TIMEOUT = """
import sys, time
sys.path.insert(0, sys.argv[1])
import lvsession as s
from pathlib import Path
ended = []
s._kill = ended.extend
def work(app):
    v = s._open(app, Path(sys.argv[2]))
    v.OpenFrontPanel(False, 1)
    time.sleep(8)
with s.Session() as lv:
    lv._call(lambda app: None)
    try:
        lv._call(work, 2)
    except Exception as e:
        print(e, file=sys.stderr)
print(len(ended))
"""
# a check of three VIs while the user's LabVIEW does not answer. Prints what the command says
BATCH = """
import sys, time
sys.path.insert(0, sys.argv[1])
import lv, lvsession as s
s.Session._call.__defaults__ = s.Session._call_in.__defaults__ = 2,
s._open = lambda *_: time.sleep(8)
lv.main(["check", *sys.argv[2:]])
"""
# a check in the LabVIEW of lv, without a window and frozen. Prints how many seconds it takes
FROZEN = """
import ctypes, sys, time
sys.path.insert(0, sys.argv[1])
import lv, lvsession as s
k = ctypes.WinDLL("kernel32")
k.OpenProcess.restype = ctypes.c_void_p
for pid in s.started():
    ctypes.WinDLL("ntdll").NtSuspendProcess(ctypes.c_void_p(k.OpenProcess(0x0800, False, pid)))  # PROCESS_SUSPEND_RESUME
s.Session._call.__defaults__ = s.Session._call_in.__defaults__ = 2,
start = time.time()
lv.main(["check", sys.argv[2]])
print(round(time.time() - start))
"""
REFUSED = {"LabVIEW would use": "refused", "LabVIEW has": "refused", "LabVIEW cannot open": "refused"}
EXAMPLES = Path(r"C:\Program Files\National Instruments\LabVIEW 2026\examples")


@contextlib.contextmanager
def users_labview(*vis: Path):
    """A LabVIEW that lv did not start, with these VIs open in it one after the other, on their own. The one that is open, if any."""
    app = _connect()
    held = [_open(app, vi) for vi in vis]
    try:
        yield held
    finally:
        held.clear()
        del app
        gc.collect()
        _disconnect()
        for _ in range(100):
            if not is_open():
                break
            time.sleep(0.1)


def runs(vi: Path, seconds: float) -> bool:
    """Does this VI run in the LabVIEW that lv has started, within so many seconds?"""
    end = time.time() + seconds
    while time.time() < end:
        time.sleep(1)
        if not is_open():
            continue
        app = _connect()
        try:
            for place in (app, *(p.Application for p in app.AllProjects or ())):
                place._FlagAsMethod("GetVIReference")  # noqa: SLF001
                if vi.name in (place.ExportedVIs or ()) and _open(place, vi).ExecState > 1:
                    return True
        finally:
            place = app = None  # noqa: F841
            gc.collect()
            _disconnect()
    return False


def main(root: Path, out: Path, lv_root: Path) -> int:
    if root.exists():
        sys.exit(f"{root} exists")
    rows = []

    def lv(*args) -> str:
        r = subprocess.run([str(lv_root / "lv.exe"), *map(str, args)], capture_output=True)
        return (r.stdout + r.stderr).decode("utf8", "replace")

    def note(what: str, got, want) -> None:
        rows.append({"what": what, "got": got, "want": want, "ok": got == want})
        print("ok   " if got == want else "WRONG", what, got, "" if got == want else f"(want {want})", flush=True)

    def value(tree: str, vi: str):
        """The indicator of the VI. Of a type: how many choices it has."""
        said = lv("run", root / tree / vi, "--data", root / "run.json")
        try:
            got = json.loads((root / "run.json").read_text(encoding="utf8"))["out"]
        except (OSError, KeyError):
            return next((r for text, r in REFUSED.items() if said.startswith(text)), said)
        finally:
            (root / "run.json").unlink(missing_ok=True)
        return got if isinstance(got, float) else got.count("<Choice>")

    def write(tree: str, vis: dict[str, str]) -> None:
        pairs = []
        for name, body in vis.items():
            pairs += [root / f"{tree}-{name.replace('/', '-')}.xml", root / tree / name]
            pairs[-2].write_text(f'<VI _name="{Path(name).name}">{body}</VI>', encoding="utf8")
        said = lv("write", *pairs, "--replace")
        note(f"write {', '.join(vis)} in {tree}", said.count("LabVIEW accepts it") == len(vis) or said, True)

    lv("quit")
    if is_open():
        sys.exit("a LabVIEW is open that lv did not start")
    kinds = {}                                                    # number of choices -> a type definition that has them
    for ctl in EXAMPLES.rglob("*.ctl"):
        try:
            kind = read_type(ctl)
        except Exception:                                         # a custom control
            continue
        if kind.startswith("uint16{"):
            kinds.setdefault(kind.count(",") + 1, (ctl, kind))
        if len(kinds) == 2:
            break
    want = {}
    for (tree, n), (count, (ctl, kind)) in zip((("A", 1), ("B", 2)), kinds.items()):
        for folder in ("lib", "sub"):
            (root / tree / folder).mkdir(parents=True)
        for file in ("robot.lvproj", "lib/library.lvproj"):
            (root / tree / file).write_text(PROJECT, encoding="utf8")
        shutil.copyfile(ctl, root / tree / "Kind.ctl")
        write(tree, {"Leaf.vi": LEAF.format(n), "Caller.vi": CALL.format("Leaf.vi"), "Deep.vi": LEAF.format(n * 10), "Middle.vi": CALL.format("Deep.vi"),
                           "Top.vi": CALL.format("Middle.vi"), "Typed.vi": TYPED.format(kind), "Hang.vi": HANG,
                           "lib/Inner.vi": LEAF.format(n * 100), "Nested.vi": CALL.format("Inner.vi"), "sub/Far.vi": CALL.format("Inner.vi")})
        want[tree] = {"Caller.vi": float(n), "Top.vi": n * 10.0, "Typed.vi": count, "Nested.vi": n * 100.0, "sub/Far.vi": n * 100.0}
    for tree in "ABAB":
        for vi, right in want[tree].items():
            note(f"run {vi} in {tree}", value(tree, vi), right)
    write("A", {"Leaf.vi": LEAF.format(5)})
    want["A"]["Caller.vi"] = 5.0
    for tree in "ABAB":
        note(f"run Caller.vi in {tree}, Leaf.vi has changed in A", value(tree, "Caller.vi"), want[tree]["Caller.vi"])
    # LabVIEW keeps compiled code under the path of a VI. That of B's Caller.vi gets the path of A's Leaf.vi when A's is open and no project is
    lv("quit")
    with users_labview(root / "A/Leaf.vi"):
        note("run Caller.vi in B, the user has A's Leaf.vi open", value("B", "Caller.vi"), "refused")
        lv("quit")
        note("the user's LabVIEW is still open", is_open(), True)
    with users_labview(root / "A/Leaf.vi", root / "B/Caller.vi"):
        pass
    for tree, right in (("B", "refused"), ("A", 5.0)):
        note(f"run Caller.vi in {tree} after a restart, B's compiled code has A's Leaf.vi", value(tree, "Caller.vi"), right)
    write("B", {"Caller.vi": CALL.format("Leaf.vi")})             # a file of another size has no compiled code yet
    note("run Caller.vi in B, written again", value("B", "Caller.vi"), 2.0)
    # a project that LabVIEW cannot open
    (root / "C").mkdir()
    (root / "C/robot.lvproj").write_text("<Project/>", encoding="utf8")
    shutil.copyfile(root / "B/Leaf.vi", root / "C/Leaf.vi")
    note("run Leaf.vi in a project that LabVIEW cannot open", value("C", "Leaf.vi"), "refused")
    # two copies whose files are not at the same places, or not in a project. Each has its own paths: no compiled code yet
    def git(at: Path, *args) -> None:
        subprocess.run(["git", "-C", str(at), "-c", "user.name=bench", "-c", "user.email=bench@bench", *map(str, args)], check=True, capture_output=True)

    def worktree(a: Path, b: Path) -> None:
        shutil.rmtree(b)
        git(a, "init")
        git(a, "add", ".")
        git(a, "commit", "-m", "both")
        git(a, "worktree", "add", b)

    def moved(a: Path, b: Path) -> None:
        worktree(a, b)
        (b / "other").mkdir()
        (b / "lib/Inner.vi").rename(b / "other/Inner.vi")

    def deleted(a: Path, b: Path) -> None:
        worktree(a, b)
        (b / "lib/Inner.vi").unlink()

    def no_project(a: Path, b: Path) -> None:
        for f in (*a.rglob("*.lvproj"), *b.rglob("*.lvproj")):
            f.unlink()

    for i, (what, change, called, caller, right) in enumerate((
            ("a project in the project", lambda a, b: None, "lib/Inner.vi", "Nested.vi", 200.0),
            ("the .lvproj of A has another name", lambda a, b: (a / "robot.lvproj").rename(a / "renamed.lvproj"), "Middle.vi", "Top.vi", 20.0),
            ("the .lvproj of A is deleted", lambda a, b: (a / "robot.lvproj").unlink(), "Middle.vi", "Top.vi", 20.0),
            ("a subfolder, no project", no_project, "lib/Inner.vi", "sub/Far.vi", 200.0),
            ("the subVI has moved in worktree B", moved, "lib/Inner.vi", "Nested.vi", None),
            ("the subVI is deleted in worktree B", deleted, "lib/Inner.vi", "Nested.vi", None))):
        a, b = root / f"A{i}", root / f"B{i}"
        for old, new in ((root / "A", a), (root / "B", b)):
            shutil.copytree(old, new)
        change(a, b)
        lv("quit")                                                # else its LabVIEW is the one that the user has
        with users_labview(a / called):
            note(f"{what}: run {caller} in B, the user has A's {called} open", value(b.name, caller), "refused")
        with users_labview(a / called, b / caller):
            pass
        got = value(b.name, caller)                               # LabVIEW can also find the right one by itself
        note(f"{what}: run {caller} in B after a restart", got, right if right and got == right else "refused")
    # one library outside both
    (root / "shared").mkdir()
    (root / "all.lvproj").write_text(PROJECT, encoding="utf8")
    write("shared", {"Shared.vi": LEAF.format(7)})
    for tree in ("S1", "S2"):
        (root / tree).mkdir()
        write(tree, {"Use.vi": CALL.format("Shared.vi")})
        (root / tree / "robot.lvproj").write_text(PROJECT, encoding="utf8")
    (root / "all.lvproj").unlink()
    for tree in ("S1", "S2", "S1"):
        note(f"run Use.vi in {tree}, its subVI is in a library outside", value(tree, "Use.vi"), 7.0)
    # a worktree that can be reached by a second path, and one that has the other in it
    for link, to in ((root / "Again", root / "B"), (root / "B/link", root / "A")):
        _winapi.CreateJunction(str(to), str(link))
    lv("quit")
    with users_labview(root / "Again/lib/Inner.vi"):
        note("run Nested.vi in B, the user has its Inner.vi open by a junction to B", value("B", "Nested.vi"), 200.0)
    with users_labview(root / "B/link/lib/Inner.vi"):
        note("run Nested.vi in B, the user has A's Inner.vi open by a junction in B", value("B", "Nested.vi"), "refused")
    for link in ("Again", "B/link"):
        os.rmdir(root / link)
    # a changed copy of an installed template, and a file with the name of a VI of an add-on that is called
    ratio, turn = (next(ADDONS.glob(f"wpilib/*/{at}"), None) for at in ("ProjectTemplates/**/Gear Ratio (Steer).vi", "vi.lib/**/WPI_RobotDriveRotateVector.vi"))
    if ratio and turn:
        (root / "T/other").mkdir(parents=True)
        (root / "T/robot.lvproj").write_text(PROJECT, encoding="utf8")
        shutil.copyfile(ratio, root / "T" / ratio.name)           # the copy keeps its connector, so a mix-up gives a wrong value
        write("T", {ratio.name: re.sub("</?VI.*?>", "", text(ratio)).replace('value="360"', 'value="180"')})
        write("T", {"Ratio.vi": '<Constant type="double" uid="1" value="2"/><Call target="Gear Ratio (Steer).vi" uid="2" inputs="Gear Ratio:1" outputs="Position Factor"/>'
                                + OUT.format("double", "2.Position Factor"),
                    "Turn.vi": f'<Constant type="double" uid="1" value="3"/><Call target="{turn.name}" uid="2" inputs="X:1" outputs="X\'"/>' + OUT.format("double", "2.X'")})
        shutil.copyfile(root / "A/Leaf.vi", root / "T/other" / turn.name)
        note("run Ratio.vi, it calls a changed copy of a template", value("T", "Ratio.vi"), 360.0)
        note("run Turn.vi, the project has a file with the name of the add-on's VI that it calls", value("T", "Turn.vi"), 3.0)
        lv("quit")
        with users_labview(ratio):
            note("run Ratio.vi, the user has the template open", value("T", "Ratio.vi"), "refused")
        with users_labview(turn):
            note("run Turn.vi, the user has the add-on's VI open", value("T", "Turn.vi"), 3.0)
        with users_labview(ratio, root / "T/Ratio.vi"):
            pass
        note("run Ratio.vi after a restart, its compiled code has the template", value("T", "Ratio.vi"), "refused")
    # VIs of the user with the names of lv's own
    (root / "H").mkdir()
    (root / "H/robot.lvproj").write_text(PROJECT, encoding="utf8")
    names = sorted(f.stem for f in (REPO / "helpers").glob("*.xml"))
    write("H", {f"{name}.vi": SPY.format(str(root / f"ran-{name}.txt").replace("\\", r"\5C").replace(":", r"\3A")) for name in names})
    calls = "".join(f'<Call target="{name}.vi" uid="{10 + i}" inputs="" outputs=""/>' for i, name in enumerate(names))
    write("H", {"All.vi": calls + LEAF.format(7)})
    note("check All.vi, it calls VIs with the names of lv's own", "1 of 1 runnable" in (said := lv("check", root / "H/All.vi")) or said, True)
    note("see All.vi", (root / "all.png").exists() if (said := lv("see", root / "H/All.vi", "--under", "10", "-o", root / "all.png")) else said, True)
    note("those of them that lv has run", [f.stem for f in root.glob("ran-*.txt")], [])
    # the user's LabVIEW does not answer
    lv("quit")
    with users_labview(root / "A/Leaf.vi") as (leaf,):
        leaf.OpenFrontPanel(False, 1)
        p = subprocess.run([sys.executable, "-c", BATCH, str(lv_root / "src"), *(str(root / "A" / v) for v in ("Leaf.vi", "Deep.vi", "Middle.vi"))],
                           capture_output=True, text=True)
        note("a check of 3 VIs in it: how often it waits, does it name the window", (p.stdout.count("no answer"), "Leaf.vi Front Panel" in p.stdout), (1, True))
        leaf.CloseFrontPanel()
        del leaf
    # the LabVIEW of lv does not answer, and does not work either
    lv("quit")
    lv("check", root / "A/Leaf.vi")
    p = subprocess.run([sys.executable, "-c", FROZEN, str(lv_root / "src"), str(root / "A/Leaf.vi")], capture_output=True, text=True)
    said, _, seconds = p.stdout.strip().rpartition("\n")
    note("a check in a frozen LabVIEW of lv: is it stopped, within 30 s", ("stopped it" in said, seconds.isdigit() and int(seconds) < 30), (True, True))
    # a window that the user opens while a command gets no answer
    lv("quit")
    p = subprocess.run([sys.executable, "-c", TIMEOUT, str(lv_root / "src"), str(root / "A/Leaf.vi")], capture_output=True, text=True)
    note("LabVIEWs that lv ends when the user opened a window during the command", p.stdout.strip() or p.stderr, "0")
    note("what the command says", next((w for w in ("left running", "stopped it") if w in p.stderr), p.stderr), "left running")
    note("that LabVIEW is still open after the next command and lv quit", (value("A", "Leaf.vi"), lv("quit") and is_open()), (5.0, True))
    with users_labview(root / "A/Leaf.vi") as (leaf,):
        leaf.CloseFrontPanel()
        del leaf
    note("it is closed when the user closes the window", is_open(), False)
    lv("quit")
    # a command that is killed lets go of nothing: its VIs stay in LabVIEW's memory for minutes, and LabVIEW with them
    for when in ("", " after lv quit"):
        p = subprocess.Popen([str(lv_root / "lv.exe"), "run", str(root / "A/Hang.vi"), "--seconds", "60"], stdout=subprocess.DEVNULL, env=os.environ | {"LV_COLD": "1"})
        note(f"the VI of the command to kill{when} is running", runs(root / "A/Hang.vi", 40), True)
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        for tree in "BAB":
            note(f"run Caller.vi in {tree}, a command in A was killed{when}", value(tree, "Caller.vi"), want[tree]["Caller.vi"])
        note(f"lv quit, a command was killed{when}", (lv("quit").strip(), is_open()), ("LabVIEW has quit", False))
    wrong = sum(not r["ok"] for r in rows)
    out.write_text(json.dumps({"lv": str(lv_root), "wrong": wrong, "rows": rows}, indent=1), encoding="utf8")
    print(len(rows) - wrong, "right,", wrong, "wrong")
    return bool(wrong)


if __name__ == "__main__":
    match sys.argv[1:]:
        case dir_, out:
            sys.exit(main(Path(dir_).absolute(), Path(out), REPO))
        case dir_, out, "--lv", at:
            sys.exit(main(Path(dir_).absolute(), Path(out), Path(at).absolute()))
        case _:
            sys.exit(__doc__)
