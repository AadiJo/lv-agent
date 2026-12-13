"""Where things are on a block diagram, read from and written into the VI file. No LabVIEW here.

A wire is named as in the text: by its source, `uid` or `uid.output`. Points are absolute diagram pixels.
"""
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import lvheap
import lvkeep

N, S, W, E = (0, -1), (0, 1), (-1, 0), (1, 0)
START = {N: 1, W: 2, S: 4, E: 8}
OVER = 2        # pixels that two things may share before it counts as an overlap
BORDER = 8      # pixels that an object may lie on its structure's border: that is as wide as the border, nothing is cut off


@dataclass
class Wire:
    uid: int
    name: str
    sinks: list


@dataclass
class Scene:
    """The elements of the text with the uids that LabVIEW knows them by on the diagram."""
    root: ET.Element
    diagram: int                                    # uid of the root diagram
    terminal: dict = field(default_factory=dict)    # uid of a control -> uid of its terminal
    wires: list = field(default_factory=list)


def scene(vi):
    import vi2aixml
    with tempfile.TemporaryDirectory() as tmp:
        r = vi2aixml.Reader(lvheap.extract(str(vi), tmp), vi_path=str(vi))
        s = Scene(r.read(), int(r.b.bd.find("root").get("uid")))
    owner = {u: o for u, o in r.term_owner.items() if o is not vi2aixml.IGNORED}
    fp = {t.get("uid") for t in r.b.bd.iter("SL__arrayElement") if t.get("class") == "fPTerm"}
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


def paths(joints):
    """Corners of a wire from its source to each end, out of the numbers of LabVIEW's Joints[]: x, y, kind, links and
    the index of the next joint up, down, left and right. A later path starts at the branch point it leaves from."""
    js = [joints[i:i + 8] for i in range(0, len(joints), 8)]
    if not js:
        return []
    out, seen = [], set()

    def go(i, line):
        seen.add(i)
        line.append(tuple(js[i][:2]))
        rest = [n for n in js[i][4:] if n >= 0 and n not in seen]
        ends = not rest or i and js[i][2]                     # a wire can run on through a terminal
        if ends:
            out.append(line)
        for k, n in enumerate(rest):
            go(n, line if k == 0 and not ends else [tuple(js[i][:2])])
    go(0, [])
    return [[p for k, p in enumerate(l) if k in (0, len(l) - 1) or not _straight(l[k - 1], p, l[k + 1])] for l in out]


def _straight(a, b, c):
    return a[0] == b[0] == c[0] or a[1] == b[1] == c[1]


def through(src, corners, end):
    """The right-angled line from src through the corners to end. It leaves and arrives level where it can."""
    line = [src]
    for p in corners:
        if p[0] != line[-1][0] and p[1] != line[-1][1]:
            line.append((p[0], line[-1][1]))
        line.append(p)
    a, b = line[-1], end
    if a[0] != b[0] and a[1] != b[1]:
        if len(line) > 1 and line[-2][0] == a[0]:  # it came vertically: level, vertical, level
            mid = (a[0] + b[0]) // 2
            line += [(mid, a[1]), (mid, b[1])]
        else:
            line.append((a[0], b[1]))
    line.append(b)
    line = [p for k, p in enumerate(line) if k == 0 or p != line[k - 1]]
    k = 1
    while k < len(line) - 1:
        if _straight(*line[k - 1:k + 2]):
            del line[k]
        else:
            k += 1
    return line


def two_ended(line):
    """The wire table of one line: joints, first direction, then a direction and a length per middle segment."""
    size = lambda a, b: abs(a[0] - b[0]) + abs(a[1] - b[1])
    num = lambda v: f"{v:02X}" if v < 255 else f"FF{v:04X}"
    steps = list(zip(line, line[1:]))
    way = [((b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1])) for a, b in steps]
    return (f"{len(line):02X}{START[way[0]]:02X}" + "".join("01" if d in (N, W) else "00" for d in way[1:])
            + "".join(num(size(*s)) for s in steps[:-1]))


def table(src, ends, corners):
    """The wire table from src to its ends. One number: the column of the vertical part, any wire. Points: one end only."""
    import wire_tree
    if len(ends) == 1:
        if isinstance(corners, int):
            corners = [(corners, src[1]), (corners, ends[0][1])]
        return two_ended(through(src, corners, ends[0]))
    if not isinstance(corners, int):
        raise ValueError("a wire with several ends takes one number, the x of its vertical part")
    t = wire_tree.encode([(y - src[1], x - src[0]) for x, y in ends], corners - src[0])
    if not t:
        left, right = src[0] + 1, min(x for x, _ in ends) - 1
        raise ValueError(f"x={corners} does not work, " + (f"it can be {left} to {right}" if left <= right else "an end lies left of the source. Use the automatic route"))
    return t


def _overshoots(lines):
    """Whether a wire from left to right runs past its last end, or back past its source."""
    left, right = lines[0][0][0], [l[-1][0] for l in lines]
    xs = [x for l in lines for x, _ in l]
    return left < min(right) and (max(xs) > max(right) or min(xs) < left)


def detour(before, after):
    """LabVIEW's make-space sends some wires past their target and back. For such a wire, its source, its ends and the
    column that keeps the old distance from the vertical part to the first end. None for a wire that is fine."""
    old, new = paths(before), paths(after)
    if not (old and new and _overshoots(new)) or _overshoots(old):
        return None
    src, ends = new[0][0], [l[-1] for l in new]
    end, near = old[0][-1][0], min(x for x, _ in ends)
    col = next((x for (x, _), (x2, _) in reversed(list(zip(old[0], old[0][1:]))) if x == x2), (old[0][0][0] + end) // 2)
    return src, ends, min(max(ends[0][0] - (end - col), src[0] + 1), near - 1)


def set_tables(vi, tables):
    """Write wire tables, by signal uid, into the VI."""
    with tempfile.TemporaryDirectory() as tmp:
        main = lvheap.extract(str(vi), tmp)
        heap = main[:-4] + "_BDHb.xml"
        tree = ET.parse(heap)
        for s in tree.getroot().iter("SL__arrayElement"):
            if s.get("class") == "signal" and int(s.get("uid")) in tables:
                s.find("compressedWireTable").text = tables[int(s.get("uid"))]
        tree.write(heap, encoding="utf-8", xml_declaration=True)
        lvheap.rebuild(main, str(vi))


@dataclass
class Room:
    """One diagram: what is on it, as (uid, name, box), and its wires. Boxes are as in lvkeep: (top, left, bottom, right)."""
    walls: tuple | None                             # the box of its structure, None for the whole diagram
    things: list = field(default_factory=list)
    wires: list = field(default_factory=list)       # (Wire, the uids of its ends and of the structures around them)
    diagram: str = ""                               # the uid of the diagram in the heap


def _name(e):
    return "Comment" if e.tag == "FreeLabel" else e.get("_name") or e.get("target") or e.tag


def rooms(vi, s, at):
    """`s` and `at` are the scene and LabVIEW's geometry of the VI."""
    heap = _heap(vi)
    names = {e.get("uid"): e for e in s.root.iter() if e.get("uid")}
    up = {c: e for e in s.root.iter() for c in e}
    box = lambda x, y, w, h: (y, x, y + h, x + w)
    holder = {d.get("uid"): e.get("uid") for e in heap.full.values() for d in e.findall("diagramList/*")}
    out = {}

    def room(uid):
        d = heap.home[uid][0].get("uid")
        if d not in out:
            got = at.get(int(holder.get(d, -1)), (0, 0, 0, 0))
            out[d] = Room(box(*got[:4]) if got[2] else None, diagram=d)
        return out[d]

    for u, e in names.items():
        h = heap.full.get(str(s.terminal.get(u, u)))
        if h is None or h.find("bounds") is None or h.get("class") == "diag":
            continue                                          # a tunnel or a frame, part of its structure
        x, y, w, t = at[int(h.get("uid"))][:4]
        if u in s.terminal:                                   # LabVIEW counts the name in, whichever side it is on
            t, w = lvheap.size_of(h)
        what = _name(e)
        things = room(h.get("uid")).things
        things.append((u, f"{what} #{u}", box(x, y, w, t)))
        label = h.find("label")
        if e.tag != "FreeLabel" and label is not None and label.find("bounds") is not None and not int(label.findtext("objFlags") or 0) & 8:
            a, b, c, d = lvkeep.rect(label)
            things.append((u, f"the label of {what} #{u}", (y + a, x + b, y + c, x + d)))

    def whole(u):
        e = names.get(u)
        while e is not None:
            yield e.get("uid")
            e = up.get(e)
    for w in s.wires:
        room(str(w.uid)).wires.append((w, {o for u in (w.name.partition(".")[0], *w.sinks) for o in whole(u)}))
    return out.values()


def overlaps(found, at):
    """What lies on top of what: wires that run behind an object they are not wired to, objects that cover each other.
    Returns (the two) -> the sentence."""
    out = {}
    for room in found:
        for k, (u, name, box) in enumerate(room.things):
            for u2, name2, box2 in room.things[:k]:
                if u != u2 and lvkeep.hits(box, box2, -OVER):
                    out.setdefault((u, u2), f"{name} covers {name2}")
            for w, ends in room.wires:
                if u not in ends and any(lvkeep.hits(box, p, -OVER) for p in _pieces(at[w.uid][4])):
                    out.setdefault((w.name, u), f"wire {w.name} runs behind {name}")
    return out


def free_comments(found, s, at):
    """Where to put the comments that lie on something, uid -> (x, y): above all the code, or in a structure at the
    nearest free spot. One that fits nowhere is left out."""
    comments, out = {e.get("uid") for e in s.root.iter("FreeLabel")}, {}
    for room in found:
        busy = [t[2] for t in room.things if t[0] not in comments]
        busy += [p for w, _ in room.wires for p in _pieces(at[w.uid][4])]
        for u, _, box in room.things:
            if u not in comments:
                continue
            h, w = box[2] - box[0], box[3] - box[1]
            if any(lvkeep.hits(box, b) for b in busy):
                if room.walls:
                    t, l, b, r = room.walls
                    spots = [(y, x) for y in range(t + 24, b - h - 12, 6) for x in range(l + 12, r - w - 12, 6)]
                    spots.sort(key=lambda p: abs(p[0] - box[0]) + abs(p[1] - box[1]))
                else:
                    spots = [(min(b[0] for b in busy) - h - 12, min(b[1] for b in busy))]
                spot = next(((y, x) for y, x in spots if not any(lvkeep.hits((y, x, y + h, x + w), b, 4) for b in busy)), None)
                if not spot:
                    continue
                out[u] = spot[1], spot[0]
                box = (*spot, spot[0] + h, spot[1] + w)
            busy.append(box)
    return out


def _pieces(joints):
    """The straight pieces of a wire as rectangles, as thick as `hits` needs to see them at all."""
    for line in paths(joints):
        for (x, y), (x2, y2) in zip(line, line[1:]):
            yield min(y, y2) - OVER, min(x, x2) - OVER, max(y, y2) + OVER, max(x, x2) + OVER


def _heap(vi):
    with tempfile.TemporaryDirectory() as tmp:
        return lvkeep.Heap(ET.parse(lvheap.extract(str(vi), tmp)[:-4] + "_BDHb.xml").getroot())


def controls(s):
    """The elements on the front panel."""
    return [e for e in s.root.iter() if e.tag in ("Control", "Indicator") and (e.get("uid") or "").isdigit()]


def panel(s, at):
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


def outside(vi, s):
    """The objects that are not, or not all, inside the box of the structure that holds them, so that the diagram cuts
    them off. `s` is the scene of the VI. Returns uid -> (the sentence, nothing of it can be seen)."""
    heap, out = _heap(vi), {}
    holder = {d.get("uid"): e for e in heap.full.values() if e.find("bounds") is not None for d in e.findall("diagramList/*")}
    names = {e.get("uid"): _name(e) for e in s.root.iter() if e.get("uid")}
    for u, name in names.items():
        h = heap.full.get(str(s.terminal.get(u, u)))
        if h is None or h.find("bounds") is None or h.get("class") == "diag":
            continue                                          # a tunnel or a frame, part of its structure
        around = holder.get(heap.home[h.get("uid")][0].get("uid"))
        if around is None:
            continue
        box, (top, left, bottom, right) = lvkeep.rect(h), lvkeep.rect(around)
        walls = 0, 0, bottom - top, right - left
        if any((v - w) * d > BORDER for v, w, d in zip(box, walls, (-1, -1, 1, 1))):
            hidden = not lvkeep.hits(box, walls)
            where = f"{names.get(around.get('uid'), 'structure')} #{around.get('uid')}"
            out[u] = f"{name} #{u} {'lies outside' if hidden else 'sticks out of'} {where}" + (", so nobody can see it" if hidden else ""), hidden
    return out


# ---- a picture of one piece ----------------------------------------------------------------------------------------

def show(vi, uids):
    """Turn the case, sequence and event structures around the elements so that their frames are on show, in the file
    itself. Two elements in different frames of one structure cannot both show: the first one wins.
    Returns ({uid: (its rectangle, is it a structure)}, the uids that stay hidden, the rectangles of all that the
    root diagram draws, the rectangles of the comments that a printed picture leaves out but can leave room for,
    its wires, the uids of the asked comments that LabVIEW leaves out of a printed picture)."""
    s = scene(vi)
    with tempfile.TemporaryDirectory() as tmp:
        main = lvheap.extract(str(vi), tmp)
        path = main[:-4] + "_BDHb.xml"
        tree = ET.parse(path)
        heap = lvkeep.Heap(tree.getroot())
        up = {heap.full[c.get("uid")]: e for e in heap.full.values() for c in _under(e, heap.full)}
        found, hidden, front, unprinted = {}, [], {}, []
        for uid in uids:
            e = heap.full.get(str(s.terminal.get(str(uid), uid)))
            while e is not None and e.get("class") != "diag" and e.find("bounds") is None:
                e = up.get(e)                                 # a tunnel, a shift register: the structure it belongs to
            if e is None or e.get("class") == "diag" and int(e.get("uid")) == s.diagram:
                raise ValueError(f"no element {uid} on the diagram. Take the uid from lv read.")
            target, at, turn = e, e, {}
            while at in up:
                owner = up[at]
                frames = owner.find("diagramList")
                if at.get("class") == "diag" and frames is not None and owner.find("dIdx") is not None:
                    turn[owner] = str([f.get("uid") for f in frames].index(at.get("uid")))
                at = owner
            if any(front.get(o, k) != k for o, k in turn.items()):
                hidden.append(uid)
                continue
            front |= turn
            if target.get("class") == "diag":
                target = up[target]
            r, (y, x) = tuple(lvkeep.rect(target)), heap.home[target.get("uid")][1]
            if target.get("class") == "label" and r != _box(r):
                unprinted.append(uid)                         # a comment with an arrow handle and corners swapped
                continue
            found[uid] = (r[0] + y, r[1] + x, r[2] + y, r[3] + x), target.find("diagramList") is not None
        if any(o.findtext("dIdx") != k for o, k in front.items()):
            for o, k in front.items():
                o.find("dIdx").text = k
            tree.write(path, encoding="utf-8", xml_declaration=True)
            lvheap.rebuild(main, str(vi))
    wires = [int(w.get("uid")) for w in tree.getroot().findall("root/signalList/SL__arrayElement")]
    return found, hidden, *_drawn(heap, tree.getroot().find("root")), wires, unprinted


def _box(r):
    """LabVIEW leaves some comments with their corners swapped."""
    return min(r[0], r[2]), min(r[1], r[3]), max(r[0], r[2]), max(r[1], r[3])


def _under(e, full):
    """The elements with a uid right below e, where they are written out in full."""
    for c in e:
        if c.get("uid"):
            if full[c.get("uid")] is c:
                yield c
        else:
            yield from _under(c, full)


def _drawn(heap, root):
    """The rectangles of all that a printed picture of the diagram shows, and those of the comments with swapped
    corners: LabVIEW does not print these, but in some VIs it leaves room for them in the picture."""
    out, unseen = [], []

    def go(e, y, x):
        e = heap.full.get(e.get("uid"), e)
        label = e.get("class") == "label"
        if e.find("bounds") is None or label and int(e.findtext("objFlags") or 0) & 8:
            return                                            # a hidden label
        t, l, b, r = lvkeep.rect(e)
        if label and (t, l, b, r) != _box((t, l, b, r)):
            t, l, b, r = _box((t, l, b, r))
            unseen.append((y + t, x + l, y + b, x + r))
            return
        if e.get("class") != "sRN":
            y, x = y + t, x + l
            if e.get("class") not in ("attachment", "sequenceFrame"):  # LabVIEW leaves old numbers in these
                out.append((y, x, y + b - t, x + r - l))
        for c in e:
            if c.tag == "label" or c.get("class") == "label":
                go(c, y, x)
            for term in c if c.tag == "termList" else ():
                if term.get("class") == "fPTerm":
                    go(term, y, x)
                if (ddo := term.find("dco/ddo")) is not None:
                    go(ddo, y, x)
    for name in ("zPlaneList", "nodeList"):
        for e in root.find(name) if root.find(name) is not None else ():
            go(e, 0, 0)
    return out, unseen
