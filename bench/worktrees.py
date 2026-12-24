r"""Two worktrees of one project, one LabVIEW: does each command work on the VIs of its own worktree?

  python bench\worktrees.py DIR OUT.json [--lv ROOT]     makes the projects DIR\A and DIR\B, in which VIs of the same name differ,
                                                         and uses them in turn. OUT.json has each answer and what it should be

It runs the real lv, one process each, and starts with `lv quit`. DIR must not exist. Close your own LabVIEW first: lv opens VIs on their
own in it. Run it with vendor\labview-mcp\tools\pylabview\runtime\python.exe."""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from lvfile import read_type  # noqa: E402
from lvsession import is_open  # noqa: E402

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
EXAMPLES = Path(r"C:\Program Files\National Instruments\LabVIEW 2026\examples")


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
            return said
        finally:
            (root / "run.json").unlink(missing_ok=True)
        return got if isinstance(got, float) else got.count("<Choice>")

    def write(tree: str, name: str, body: str) -> None:
        x = root / f"{tree}-{name}.xml"
        x.write_text(f'<VI _name="{name}">{body}</VI>', encoding="utf8")
        said = lv("write", x, root / tree / name, "--replace")
        note(f"write {name} in {tree}", "LabVIEW accepts it" in said or said, True)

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
        (root / tree).mkdir(parents=True)
        (root / tree / "robot.lvproj").write_text(PROJECT, encoding="utf8")
        shutil.copyfile(ctl, root / tree / "Kind.ctl")
        for name, body in {"Leaf.vi": LEAF.format(n), "Caller.vi": CALL.format("Leaf.vi"), "Deep.vi": LEAF.format(n * 10), "Middle.vi": CALL.format("Deep.vi"),
                           "Top.vi": CALL.format("Middle.vi"), "Typed.vi": TYPED.format(kind), "Hang.vi": HANG}.items():
            write(tree, name, body)
        want[tree] = {"Caller.vi": float(n), "Top.vi": n * 10.0, "Typed.vi": count}
    for tree in "ABAB":
        for vi, right in want[tree].items():
            note(f"run {vi} in {tree}", value(tree, vi), right)
    write("A", "Leaf.vi", LEAF.format(5))
    want["A"]["Caller.vi"] = 5.0
    for tree in "ABAB":
        note(f"run Caller.vi in {tree}, Leaf.vi has changed in A", value(tree, "Caller.vi"), want[tree]["Caller.vi"])
    # a command that is killed lets go of nothing: its VIs stay in LabVIEW's memory for minutes
    p = subprocess.Popen([str(lv_root / "lv.exe"), "run", str(root / "A/Hang.vi"), "--seconds", "60"], stdout=subprocess.DEVNULL, env=os.environ | {"LV_COLD": "1"})
    time.sleep(4)
    note("the command to kill is running", p.poll(), None)
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    for tree in "BB":
        note(f"run Caller.vi in {tree}, a command in A was killed", value(tree, "Caller.vi"), want[tree]["Caller.vi"])
    lv("quit")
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
