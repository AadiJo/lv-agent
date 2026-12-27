"""A picture of a piece of a block diagram, with a red box around what matters in it."""
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Collection
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import lvdiagram
import lvlayout
from frame_images import ALL_FRAMES_DRAWN
from lvfile import opened, working_copy
from lvsession import Session

if TYPE_CHECKING:
    from PIL import Image                                     # slow to load

type Box = tuple[int, int, int, int]                          # top, left, bottom, right

RED, GREEN = (224, 49, 49), (47, 158, 68)


class Photo(NamedTuple):
    """A picture of a whole diagram, and where things are in it."""
    im: "Image.Image"
    top: int                                                  # the place on the diagram of the picture's first pixel
    left: int
    found: dict[str, tuple[Box, bool]]                        # uid -> (its rectangle on the diagram, is it a structure)
    drawn: list[Box]                                          # the rectangles of all that the root diagram draws
    notes: list[str]

    def around(self, uids: Collection[str]) -> Box | None:
        """The piece of the diagram that shows these objects. None when none of them is in the picture."""
        # around a structure a little, around a small object enough to see what it is wired to
        edges = [(box, 12 if structure else 90) for u, (box, structure) in self.found.items() if u in uids]
        if not edges:
            return None
        bottom, right = self.top + self.im.height, self.left + self.im.width
        box = (max(self.top, min(b[0] - e for b, e in edges)), max(self.left, min(b[1] - e for b, e in edges)),
               min(bottom, max(b[2] + e for b, e in edges)), min(right, max(b[3] + e for b, e in edges)))
        if box[0] >= box[2] or box[1] >= box[3]:
            return None
        # an object that the edge would cut a little off comes in whole
        cut = [r for r in self.drawn if lvdiagram.hits(r, box) and max(box[0] - r[0], box[1] - r[1], r[2] - box[2], r[3] - box[3]) <= 48]
        return (max(self.top, min([box[0]] + [r[0] - 6 for r in cut])), max(self.left, min([box[1]] + [r[1] - 6 for r in cut])),
                min(bottom, max([box[2]] + [r[2] + 6 for r in cut])), min(right, max([box[3]] + [r[3] + 6 for r in cut])))

    def cut(self, box: Box) -> "Image.Image":
        """This piece of the diagram, white where it reaches past the picture."""
        from PIL import Image
        out = Image.new("RGB", (box[3] - box[1], box[2] - box[0]), "white")
        out.paste(self.im, (self.left - box[1], self.top - box[0]))
        return out


def photo(lv: Session, vi: Path, uids: Collection[str], marks: Collection[str], color=RED) -> Photo:
    """Picture the diagram with a box around each of `marks`. The picture is of a copy, in which the structures show the
    frames that hold `uids` and `marks`."""
    from PIL import Image, ImageOps
    notes = []
    with working_copy(vi, "see") as copy, tempfile.TemporaryDirectory() as tmp:
        found, hidden, drawn, unseen, wires, unprinted = _show(copy, list(dict.fromkeys([*uids, *marks])))
        if unprinted:
            notes.append(f"LabVIEW leaves these comments out of a printed picture: {', '.join('#' + u for u in unprinted)}. lv read shows their words.")
        if not drawn and not wires:
            return Photo(Image.new("RGB", (0, 0)), 0, 0, found, drawn, notes)     # LabVIEW prints nothing for an empty diagram
        if hidden:
            notes.append(f"not in this picture, they lie in another frame of a structure: {', '.join('#' + u for u in hidden)}. Take a picture of each: lv see {vi.name} --under UID --mark UID")
        lv.see(copy, diagram=Path(tmp, "d.png"))
        joints = [a.joints for a in lv.geometry(copy, wires).values()] if wires else []
        lv.release()
        with Image.open(Path(tmp, "d.png")) as png:
            im = png.convert("RGB")
    # the picture starts where the first object or wire does, a wire is drawn with 3 px around it. Comments that
    # LabVIEW does not print take room in the picture of one VI and none in another: the picture's size tells which
    wire = [(y - 3, x - 3, y + 3, x + 3) for j in joints for x, y in zip(j[0::8], j[1::8])]
    span = lambda rs, k: max(r[k + 2] for r in rs) - min(r[k] for r in rs)
    base = min((drawn + wire, drawn + wire + unseen), key=lambda rs: abs(span(rs, 0) - im.height) + abs(span(rs, 1) - im.width))
    rim = 10 if marks else 0                                  # room for the box around an object at the edge
    top, left = min(r[0] for r in base) - rim, min(r[1] for r in base) - rim
    im = ImageOps.expand(im, rim, "white")
    _sketch(im, [(u, found[u][0][1] - left - 6, found[u][0][0] - top - 6, found[u][0][3] - left + 5, found[u][0][2] - top + 5)
                 for u in marks if u in found], color)
    return Photo(im, top, left, found, drawn, notes)


def piece(vi: Path, uids: list[str], marks: list[str], to: Path) -> tuple[str | None, list[str]]:
    """Picture the piece of the diagram that holds `uids`, all of it when there are none, into `to`, with a red box around
    each of `marks`: (its size and what is marked, notes). None instead of the first when nothing can be shown."""
    with Session() as lv:
        shot = photo(lv, vi, uids, marks)
    notes, found, im = shot.notes, shot.found, shot.im
    if not found:
        return None, notes
    if box := shot.around(uids):
        im = shot.cut(box)
        marks = [u for u in marks if u in found and lvdiagram.hits(found[u][0], box)]
    elif any(u in found for u in uids):
        notes.append("the piece was not found in the picture, this is the whole diagram")
    to.parent.mkdir(parents=True, exist_ok=True)
    im.save(to)
    shown = [u for u in marks if u in found]
    if shown and max(im.size) > 1400:
        notes.append(f"the picture is {im.width}x{im.height} px and the marked objects are small in it. For a close look take one picture per object: lv see {vi.name} --under UID --mark UID")
    return f"({im.width}x{im.height} px" + (f", red box around {', '.join('#' + u for u in shown)})" if shown else ")"), notes


def _show(vi, uids):
    """Turn the case, sequence and event structures around the elements so that their frames are on show, in the file
    itself. Two elements in different frames of one structure cannot both show: the first one wins.
    Returns ({uid: (its rectangle, is it a structure)}, the uids that stay hidden, the rectangles of all that the
    root diagram draws, the rectangles of the comments that a printed picture leaves out but can leave room for,
    its wires, the uids of the asked comments that LabVIEW leaves out of a printed picture)."""
    s = lvlayout.scene(vi)
    with opened(vi) as f:
        diagram = f.diagram
        heap = lvdiagram.Heap(diagram)
        up = {heap.full[c.get("uid")]: e for e in heap.full.values() for c in _under(e, heap.full)}
        found, hidden, front, unprinted = {}, [], {}, []
        for uid in uids:
            e = heap.full.get(str(s.terminal.get(str(uid), uid)))
            # a tunnel, a shift register: the structure it belongs to. The sRN holds those of a frame and has no place
            while e is not None and e.get("class") != "diag" and (e.find("bounds") is None or e.get("class") == "sRN"):
                e = up.get(e)
            if e is None or e.get("class") == "diag" and int(e.get("uid")) == s.diagram:
                raise ValueError(f"no element {uid} on the diagram. Take the uid from lv read.")
            target, at, turn = e, e, {}
            while at in up:
                owner = up[at]
                frames = owner.find("diagramList")
                # one frame on show: a structure of more frames than one, but a flat sequence. A VI that shows the
                # first has no dIdx at all
                if at.get("class") == "diag" and frames is not None and len(frames) > 1 and owner.get("class") not in ALL_FRAMES_DRAWN:
                    turn[owner] = str([f.get("uid") for f in frames].index(at.get("uid")))
                at = owner
            if any(front.get(o, k) != k for o, k in turn.items()):
                hidden.append(uid)
                continue
            front |= turn
            if target.get("class") == "diag":
                target = up[target]
            r, (y, x) = lvdiagram.rect(target), heap.home[target.get("uid")][1]
            if target.get("class") == "label" and r != _box(r):
                unprinted.append(uid)                         # a comment with an arrow handle and corners swapped
                continue
            found[uid] = (r[0] + y, r[1] + x, r[2] + y, r[3] + x), target.find("diagramList") is not None
        if any((o.findtext("dIdx") or "0") != k for o, k in front.items()):
            for o, k in front.items():
                if (shown := o.find("dIdx")) is None:
                    shown = ET.Element("dIdx")
                    o.insert(list(o).index(o.find("diagramList")), shown)
                shown.text = k
            f.save()
    wires = [int(w.get("uid")) for w in diagram.findall("root/signalList/SL__arrayElement")]
    return found, hidden, *_drawn(heap, diagram.find("root")), wires, unprinted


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
        t, l, b, r = lvdiagram.rect(e)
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


def _sketch(im, boxes, color, big=4):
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
    im.paste(color, mask=ink.resize(im.size, Image.LANCZOS))
