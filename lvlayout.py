"""Where things are on a block diagram, read from and written into the VI file. No LabVIEW here.

A wire is named as in the text: by its source, `uid` or `uid.output`. Points are absolute diagram pixels.
"""
import xml.etree.ElementTree as ET
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

import lvdiagram
import lvwire
from lvdiagram import Box, Geometry
from lvfile import Fail, opened

OVER = lvwire.THICK    # pixels that two things may share before it counts as an overlap: a wire's own line is over that
BORDER = 8             # pixels that an object may lie on its structure's border: that is as wide as the border, nothing is cut off


@dataclass
class Wire:
    uid: int
    name: str
    sinks: list[str]


@dataclass
class Scene:
    """The elements of the text with the uids that LabVIEW knows them by on the diagram."""
    root: ET.Element
    diagram: int                                    # uid of the root diagram
    terminal: dict[str, int] = field(default_factory=dict)    # uid of a control -> uid of its terminal
    wires: list[Wire] = field(default_factory=list)

    def uids(self) -> list[int]:
        """Everything on the diagram that has a place."""
        return [*(int(u) for e in self.root.iter() if (u := e.get("uid") or "").isdigit()), *self.terminal.values(), *(w.uid for w in self.wires)]


def scene(vi: Path) -> Scene:
    with opened(vi) as f:
        return scene_of(f.reader(), vi)


def scene_of(r, vi: Path) -> Scene:
    """The same for a VI that is open already, `r` is its Parts.reader()."""
    import vi2aixml
    bd = r.b.bd
    if bd is None:
        raise Fail(f"{vi.name} has no block diagram")
    s = Scene(r.read(), int(bd.find("root").get("uid")))
    owner = {u: o for u, o in r.term_owner.items() if o is not vi2aixml.IGNORED}
    fp = {t.get("uid") for t in bd.iter("SL__arrayElement") if t.get("class") == "fPTerm"}
    s.terminal = {o[0].get("uid"): int(u) for u, o in owner.items() if u in fp}
    for d in r.diags:
        for sig in d.find("signalList") if d.find("signalList") is not None else ():
            ends = [t.get("uid") for t in sig.find("termList")]
            if net := next((r.term_net[u] for u in ends if u in r.term_net), None):
                s.wires.append(Wire(int(sig.get("uid")), net, [owner[u][0].get("uid") for u in ends if u in owner and owner[u][2]]))
    count = {}
    for w in s.wires:
        count.setdefault(w.name.partition(".")[0], []).append(w)
    for uid, ws in count.items():
        if len(ws) == 1:
            ws[0].name = uid
    return s


def set_tables(vi: Path, tables: dict[int, str]) -> None:
    """Write wire tables, by signal uid, into the VI."""
    with opened(vi) as f:
        for s in f.diagram.iter("SL__arrayElement"):
            if s.get("class") == "signal" and int(s.get("uid")) in tables:
                s.find("compressedWireTable").text = tables[int(s.get("uid"))]
        f.save()


@dataclass
class Room:
    """One diagram: what is on it, as (uid, name, box), and its wires."""
    walls: Box | None                               # the box of its structure, None for the whole diagram
    things: list[tuple[str, str, Box]] = field(default_factory=list)
    wires: list[tuple[Wire, set[str]]] = field(default_factory=list)  # (Wire, the uids of its ends and of the structures around them)
    diagram: str = ""                               # the uid of the diagram in the heap


def _name(e):
    return "Comment" if e.tag == "FreeLabel" else e.get("_name") or e.get("target") or e.tag


def rooms(heap: lvdiagram.Heap, s: Scene, at: Geometry) -> Collection[Room]:
    """`heap`, `s` and `at` are the diagram, the scene and LabVIEW's geometry of one VI."""
    names = {e.get("uid"): e for e in s.root.iter() if e.get("uid")}
    up = {c: e for e in s.root.iter() for c in e}
    holder = {d.get("uid"): e.get("uid") for e in heap.full.values() for d in e.findall("diagramList/*")}
    out = {}

    def room(uid):
        d = heap.home[uid][0].get("uid")
        if d not in out:
            got = at.get(int(holder.get(d, -1)))
            out[d] = Room(got.box if got and got.width else None, diagram=d)
        return out[d]

    for u, e in names.items():
        h = heap.full.get(str(s.terminal.get(u, u)))
        if h is None or h.find("bounds") is None or h.get("class") == "diag":
            continue                                          # a tunnel or a frame, part of its structure
        x, y, w, t = at[int(h.get("uid"))][:4]
        if u in s.terminal:                                   # LabVIEW counts the name in, whichever side it is on
            top, left, bottom, right = lvdiagram.rect(h)
            t, w = bottom - top, right - left
        what = _name(e)
        things = room(h.get("uid")).things
        things.append((u, f"{what} #{u}", Box(y, x, y + t, x + w)))
        label = h.find("label")
        if e.tag != "FreeLabel" and label is not None and label.find("bounds") is not None and not int(label.findtext("objFlags") or 0) & 8:
            a, b, c, d = lvdiagram.rect(label)
            things.append((u, f"the label of {what} #{u}", Box(y + a, x + b, y + c, x + d)))

    def whole(u):
        e = names.get(u)
        while e is not None:
            yield e.get("uid")
            e = up.get(e)
    for w in s.wires:
        room(str(w.uid)).wires.append((w, {o for u in (w.name.partition(".")[0], *w.sinks) for o in whole(u)}))
    return out.values()


def overlaps(found: Collection[Room], at: Geometry) -> dict[tuple[str, str], str]:
    """What lies on top of what: wires that run behind an object they are not wired to, objects that cover each other.
    Returns (the two) -> the sentence."""
    out = {}
    for room in found:
        for k, (u, name, box) in enumerate(room.things):
            for u2, name2, box2 in room.things[:k]:
                if u != u2 and lvdiagram.hits(box, box2, -OVER):
                    out.setdefault((u, u2), f"{name} covers {name2}")
            for w, ends in room.wires:
                if u not in ends and any(lvdiagram.hits(box, p, -OVER) for p in lvwire.pieces(at[w.uid].joints)):
                    out.setdefault((w.name, u), f"wire {w.name} runs behind {name}")
    return out


def free_comments(found: Collection[Room], s: Scene, at: Geometry) -> dict[str, tuple[int, int]]:
    """Where to put the comments that lie on something, uid -> (x, y): above all the code, or in a structure at the
    nearest free spot. One that fits nowhere is left out."""
    comments, out = {e.get("uid") for e in s.root.iter("FreeLabel")}, {}
    for room in found:
        busy = [t[2] for t in room.things if t[0] not in comments]
        busy += [p for w, _ in room.wires for p in lvwire.pieces(at[w.uid].joints)]
        for u, _, box in room.things:
            if u not in comments:
                continue
            h, w = box[2] - box[0], box[3] - box[1]
            if any(lvdiagram.hits(box, b) for b in busy):
                if room.walls:
                    t, l, b, r = room.walls
                    spots = [(y, x) for y in range(t + 24, b - h - 12, 6) for x in range(l + 12, r - w - 12, 6)]
                    spots.sort(key=lambda p: abs(p[0] - box[0]) + abs(p[1] - box[1]))
                else:
                    spots = [(min(b[0] for b in busy) - h - 12, min(b[1] for b in busy))]
                spot = next(((y, x) for y, x in spots if not any(lvdiagram.hits((y, x, y + h, x + w), b, 4) for b in busy)), None)
                if not spot:
                    continue
                out[u] = spot[1], spot[0]
                box = lvdiagram.Box(spot[0], spot[1], spot[0] + h, spot[1] + w)
            busy.append(box)
    return out


def controls(s: Scene) -> list[ET.Element]:
    """The elements on the front panel."""
    return [e for e in s.root.iter() if e.tag in ("Control", "Indicator") and (e.get("uid") or "").isdigit()]


def panel(s: Scene, at: Geometry) -> tuple[dict[str, tuple[int, int]], tuple[int, int]]:
    """A front panel in columns, for a new VI: controls, then indicators, then graphs and other big ones, in the order of
    the text, the error clusters in a row below. `at` is for controls that were all moved to (0, 0): LabVIEW puts the box
    with the value there, so the label and an array's index lie at negative places. The boxes line up.
    Returns (uid -> (x, y), the width and height of it all)."""
    edge, dx, dy, tall = 16, 24, 14, 560
    inputs, outputs, big, errors, spots, boxes = [], [], [], [], {}, []
    for e in controls(s):
        left, top, w, h = at[int(e.get("uid"))][:4]
        error = e.get("_name").lower().startswith("error ") and e.get("type", "").startswith(("cluster", "$"))
        (errors if error else big if w * h > 40000 else inputs if e.tag == "Control" else outputs).append((e, -left, -top, w, h))

    def put(c, x, y):
        e, left, top, w, h = c
        spots[e.get("uid")] = x, y + top
        boxes.append((y, x - left, y + h, x - left + w))

    def stack(column, x, right):
        """Columns of at most `tall` from x on, the first at least up to `right`. Returns where the next may start."""
        x, y = x + max([c[1] for c in column], default=0), edge
        for c in column:
            if y > edge and y + c[4] > tall:
                x, y = right + dx + max(c[1] for c in column), edge
            put(c, x, y)
            y, right = y + c[4] + dy, max(right, boxes[-1][3])
        return right + dx

    x, row = edge, []
    for tag, column in ("Control", inputs), ("Indicator", outputs):
        ours = [c for c in errors if c[0].tag == tag]
        if column or ours:
            start = x + max([c[1] for c in column], default=0)
            row += [(c, start + k * (c[3] + dx)) for k, c in enumerate(ours)]
            x = stack(column, x, max([at + c[3] for c, at in row], default=x))
    stack(big, x, x)
    y = max([b[2] + dy for b in boxes for c, left in row if b[1] < left + c[3] and b[3] > left], default=edge)
    for c, left in row:
        put(c, left, y)
    return spots, (max([b[3] for b in boxes], default=0) + edge, max([b[2] for b in boxes], default=0) + edge)


def outside(heap: lvdiagram.Heap, s: Scene) -> dict[str, tuple[str, bool]]:
    """The objects that are not, or not all, inside the box of the structure that holds them, so that the diagram cuts
    them off. `heap` and `s` are the diagram and the scene of one VI. Returns uid -> (the sentence, nothing of it can be seen)."""
    out = {}
    holder = {d.get("uid"): e for e in heap.full.values() if e.find("bounds") is not None for d in e.findall("diagramList/*")}
    names = {e.get("uid"): _name(e) for e in s.root.iter() if e.get("uid")}
    for u, name in names.items():
        h = heap.full.get(str(s.terminal.get(u, u)))
        if h is None or h.find("bounds") is None or h.get("class") == "diag":
            continue                                          # a tunnel or a frame, part of its structure
        around = holder.get(heap.home[h.get("uid")][0].get("uid"))
        if around is None:
            continue
        box, (top, left, bottom, right) = lvdiagram.rect(h), lvdiagram.rect(around)
        walls = 0, 0, bottom - top, right - left
        if any((v - w) * d > BORDER for v, w, d in zip(box, walls, (-1, -1, 1, 1))):
            hidden = not lvdiagram.hits(box, walls)
            where = f"{names.get(around.get('uid'), 'structure')} #{around.get('uid')}"
            out[u] = f"{name} #{u} {'lies outside' if hidden else 'sticks out of'} {where}" + (", so nobody can see it" if hidden else ""), hidden
    return out
