r"""Where LabVIEW draws things, and whether lvplace says the same.

  python bench\places.py ask TRUTH.json VI_DIR_OR_LIST.json...     LabVIEW's own places of all objects in these VIs. It opens LabVIEW
  python bench\places.py learn TRUTH.json...             writes places.json: what these answers show without one exception
  python bench\places.py check OUT.json TRUTH.json...    each object that lvplace puts somewhere else. No LabVIEW

Check with other VIs than it learned from. Run it with vendor\labview-mcp\tools\pylabview\runtime\python.exe."""
import functools
import itertools
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import lvfile       # noqa: E402  first: it sets the path to the engine
import lvdiagram    # noqa: E402
import lvlayout     # noqa: E402
import lvplace      # noqa: E402
import lvtext       # noqa: E402
from lvdiagram import Placed, rect   # noqa: E402

Truth = dict[str, dict[str, list]]                            # VI -> uid -> [x, y, width, height, joints]


def ask(out: Path, where: list[str]) -> None:
    from lvsession import Session
    truth: Truth = {}
    vis = [v for w in map(Path, where) for v in (sorted(w.rglob("*.vi")) if w.is_dir() else json.loads(w.read_text()) if w.suffix == ".json" else [w])]
    with Session() as lv:
        for vi in map(Path, vis):
            try:
                scene = lvlayout.scene(vi)
                if len(lvtext.elements(scene.root)) <= 700:   # LabVIEW takes minutes for more
                    truth[str(vi)] = {str(uid): list(at) for uid, at in lv.layout(vi, scene)[1].items()}
            except Exception as e:
                print("not asked:", vi, str(e)[:100])
    out.write_text(json.dumps(truth), encoding="utf8")


def read(files: list[str]) -> Iterator[tuple[str, dict[str, list], lvdiagram.Heap]]:
    for file in files:
        for vi, at in json.loads(Path(file).read_text(encoding="utf8")).items():
            with lvfile.opened(Path(vi)) as f:
                yield vi, at, lvplace.diagram(f.diagram)


def learn(files: list[str]) -> None:
    prims, ends, wires = defaultdict(set), defaultdict(Counter), []
    for _, at, heap in read(files):
        for uid, (x, y, width, height, joints) in at.items():
            e = heap.full.get(uid)
            if e is None or uid not in heap.home:
                continue
            down, right = heap.home[uid][1]
            if e.get("class") == "prim" and width and not lvplace.shown(e, "label"):
                box = rect(e)
                prims[e.findtext("primResID")].add((x - right - box.left, y - down - box.top, width, height))
            spots = [(joints[k + 1] - down, joints[k] - right) for k in range(0, len(joints), 8) if joints[k + 2]]
            found = [lvplace.end(heap, t.get("uid")) for t in e.findall("termList/*")] if spots else []
            if len(found) < 2 or None in found:
                continue
            wires.append((found, spots))
    usual: dict[str, tuple[int, int]] = {}
    for _ in range(3):                                        # which end is which gets clear with what is usual for its kind
        ends.clear()
        for found, spots in wires:
            far = lambda pair: abs(pair[1][0] - pair[0][0][0] - usual.get(pair[0][1], (0, 0))[0]) + abs(pair[1][1] - pair[0][0][1] - usual.get(pair[0][1], (0, 0))[1])
            left, free = list(found), list(spots)
            while left and free:
                one, spot = min(itertools.product(left, free), key=far)
                left.remove(one)
                free.remove(spot)
                ends[one[1]][spot[0] - one[0][0], spot[1] - one[0][1]] += 1
        usual = {kind: seen.most_common(1)[0][0] for kind, seen in ends.items()}
    sure = {kind: list(*seen) for kind, seen in ends.items() if kind and len(seen) == 1}
    # a function has one distance for all its terminals. Those that nothing was wired to in these VIs have it too
    whole = defaultdict(set)
    for kind, seen in ends.items():
        if kind[:1].isdigit():
            whole[kind.partition("/")[0]].update(seen)
    sure = {k: v for k, v in sure.items() if len(whole[k.partition("/")[0]]) != 1} | {k: list(*v) for k, v in whole.items() if len(v) == 1}
    number = lambda item: (not item[0][:1].isdigit(), item[0].zfill(12))
    parts = {"prims": {k: list(*v) for k, v in prims.items() if len(v) == 1}, "ends": sure}
    lines = [f'"{name}": {{\n' + ",\n".join(f'{json.dumps(k)}: {json.dumps(v)}' for k, v in sorted(part.items(), key=number)) + "\n}"
             for name, part in parts.items()]
    (lvfile.HERE / "places.json").write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf8", newline="\n")
    print({k: len(v) for k, v in parts.items()}, "with more than one answer:", [k for k, v in prims.items() if len(v) > 1],
          {k: dict(v) for k, v in ends.items() if len(v) > 1})


def check(out: Path, files: list[str]) -> int:
    seen, wrong, asks = defaultdict(Counter), [], 0
    for vi, at, heap in read(files):
        with lvfile.opened(Path(vi)) as f:
            mine, _ = lvplace.places(Path(vi), heap, map(int, at), lambda: f.panel, functools.cache(lambda: f.reader().call_paths))
        missing = 0
        for uid, (*box, joints) in at.items():
            e = heap.full.get(uid)
            kind = "panel" if e is None else e.get("class") or "panel"
            if kind == "diag":                                # lvplace has no place for a frame: nothing needs it
                continue
            got: Placed | None = mine.get(int(uid))
            same = got and (list(got.joints) == joints if joints else [*got[:4]] == box)
            seen[kind]["not told" if got is None else "same" if same else "wrong"] += 1
            missing += got is None
            if got and not same:
                wrong.append([vi, uid, kind, "LabVIEW", joints or box, "lvplace", got.joints or got[:4]])
        asks += missing > 0
    total = sum(seen.values(), Counter())
    out.write_text(json.dumps({"total": total, "VIs LabVIEW is asked about": asks, "by kind": seen, "wrong": wrong}, indent=1), encoding="utf8")
    print(dict(total), "VIs LabVIEW is asked about:", asks)
    return bool(wrong)


if __name__ == "__main__":
    match sys.argv[1:]:
        case "ask", out, *where if where:
            ask(Path(out), where)
        case "learn", *files if files:
            learn(files)
        case "check", out, *files if files:
            sys.exit(check(Path(out), files))
        case _:
            sys.exit(__doc__)
