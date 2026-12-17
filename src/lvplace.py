"""Where LabVIEW draws the objects of a VI, worked out from the VI file. No LabVIEW here.

LabVIEW takes a second to tell this and ten to start. What its answer follows from is in the file, except for how much
of its 32 x 32 cell each function fills, and where in a terminal the wire ends. `bench/places.py` learned those from
LabVIEW, into places.json, and compares this module with LabVIEW. What is not in there, or not sure for another reason, is
left over, and LabVIEW is asked.
"""
import functools
import json
import struct
import zlib
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple

import lvdiagram
import lvlayout
import lvskip
import lvwire
from lvdiagram import Box, Geometry, Placed, rect
from lvfile import SRC, opened
from lvwire import Point

# the part of a constant that LabVIEW gives the place of, by what it is called in each kind: the box with the value
VALUE = "9", "21", "120", "8006"
LEARNED = SRC / "places.json"                                 # written by bench/places.py


class Learned(NamedTuple):
    """What bench/places.py saw without one exception."""
    prims: dict[str, list[int]]                               # primResID -> [x, y, width, height] of what is drawn, in its cell
    ends: dict[str, list[int]]                                # kind of terminal -> [down, right] from its middle to the wire


@functools.cache
def learned() -> Learned:
    return Learned(**json.loads(LEARNED.read_text(encoding="utf8")))


def diagram(bd: ET.Element) -> lvdiagram.Heap:
    """The diagram as `places` needs it: the inner side of a right shift register counts as a terminal too. The writer does
    without those, and would route some wires another way with them."""
    heap = lvdiagram.Heap(bd)
    heap.geo.tunnel |= {d.get("uid"): d for d in bd.iter("rsrDCO") if d.get("class") and d.find("termBounds") is not None}
    return heap


def _value(ddo, kinds=VALUE) -> Box | None:
    """The part of a constant with the value, in the pixels of the constant."""
    parts = {p.findtext("partID"): rect(p) for p in ddo.findall("partsList/*") if p.find("bounds") is not None}
    value = next((parts[k] for k in kinds if k in parts), None)
    if ddo.get("class") == "bDFixed" and value:               # LabVIEW sizes it anew when the frame is not even around it
        box = rect(ddo)
        return value if value.top + value.bottom == box.bottom - box.top and value.left + value.right == box.right - box.left else None
    return value


def _middle(ddo) -> Point | None:
    """Where the wire of a constant starts, in the pixels of the constant: the middle of its value."""
    if ddo.get("class") != "typeDef":
        return (v := _value(ddo)) and ((v.top + v.bottom) // 2, (v.left + v.right) // 2)
    for inner in ddo.findall("partsList/*"):
        if inner.findtext("partID") == "8010" and inner.find("bounds") is not None:
            return (at := _middle(inner)) and (at[0] + rect(inner).top, at[1] + rect(inner).left)
    return None


def end(heap: lvdiagram.Heap, term: str) -> tuple[Point, str] | None:
    """(the middle of a terminal (y, x) in its diagram, its kind) with the kinds of `Learned.ends`. A constant has none: ""."""
    if not (found := heap.geo.rect(term)):
        return None
    (top, left, bottom, right), prim, at, kind, hot = found
    if kind.startswith("const:"):
        ddo = heap.geo.terms[term].find("dco/ddo")
        return (m := _middle(ddo)) and ((m[0] + top, m[1] + left), "")
    dx, dy = hot[:2] if hot else (0, 0)
    dco = heap.geo.terms[term].find("dco")
    if dco.get("class") is None and kind.startswith("node:"):  # the output of a row that has an input too
        kind += " out"
        if rect(heap.geo.tunnel[dco.get("uid")], "termBounds").left == 0:
            dx += right - left                                # it has the right half of the node, the file says the left one
        else:
            kind += f" {right - left}"
    return ((top + bottom) // 2 + dy, (left + right) // 2 + dx), f"{prim}/{at}" if prim else kind


def _hotpoint(heap, term) -> Point | None:
    if not (got := end(heap, term)):
        return None
    (y, x), kind = got
    off = [0, 0] if not kind else learned().ends.get(kind) or learned().ends.get(kind.partition("/")[0])
    return (y + off[0], x + off[1]) if off else None


@functools.cache
def icon(vi: str) -> Box | None:
    """What an icon fills of its cell: everything that is not white. None when there is no telling."""
    try:
        with open(vi, "rb", buffering=0) as f:
            have = {kind: data for kind, data in lvskip.blocks(f.read(), (b"ICON", b"icl8"))}
    except (OSError, ValueError, struct.error, zlib.error):
        return None
    if len(dots := have.get(b"icl8", b"")) < 1024:
        if len(have.get(b"ICON", b"")) < 128:
            return None
        dots = bytes(b >> k & 1 for b in have[b"ICON"][:128] for k in range(7, -1, -1))
    rows = [k for k in range(32) if any(dots[32 * k:32 * k + 32])]
    cols = [k for k in range(32) if any(dots[k:1024:32])]
    return Box(rows[0], cols[0], rows[-1] + 1, cols[-1] + 1) if rows else None


def shown(e, tag):
    """The box of the label or the selector of an object, relative to the object. None when it is hidden."""
    part = e.find(tag)
    return rect(part) if part is not None and part.find("bounds") is not None and not int(part.findtext("objFlags") or 0) & 8 else None


def _unmeasured(e) -> bool:
    """Does it show a text that lv wrote and LabVIEW has not measured yet? The composer makes a line 15 pixels high, LabVIEW
    17, and then moves what is around it."""
    texts = (p for p in (e.find("label"), *e.findall("partsList/*")) if p is not None and p.find("textRec") is not None)
    return any(p.find("bounds") is not None and not int(p.findtext("objFlags") or 0) & 8 and rect(p).bottom - rect(p).top in (15, 16)
               for p in texts)


class _Panel:
    def __init__(self, root):
        self.up = {c: e for e in root.iter() for c in e}
        self.full = {}
        for e in root.iter():
            if e.get("uid") and e.find("bounds") is not None:
                self.full.setdefault(e.get("uid"), e)

    def place(self, uid) -> Placed | None:
        e = self.full.get(uid)
        if e is None or _unmeasured(e):
            return None
        box, label, y, x, grouped = rect(e), shown(e, "label"), 0, 0, False
        while (e := self.up.get(e)) is not None:
            kind = e.get("class")
            if e.find("bounds") is None or kind in ("page", "splitter", "supC") or kind == "pane" and not grouped:
                continue                                      # it counts from the corner of its pane
            if kind not in ("tabControl", "grouper", "pane"):
                return None
            grouped |= kind == "grouper"
            y, x = y + rect(e).top, x + rect(e).left
        return _placed(Box(0, 0, box.bottom - box.top, box.right - box.left), y + box.top, x + box.left, label)


def _placed(box: Box, down: int, right: int, *parts: Box | None) -> Placed:
    """LabVIEW gives the corner of the object itself, and the size of it with its parts, as if it filled its cell from
    the corner."""
    all_ = Box(0, 0, box.bottom - box.top, box.right - box.left), *filter(None, parts)
    width, height = (max(b[k + 2] for b in all_) - min(b[k] for b in all_) for k in (1, 0))
    return Placed(box.left + right, box.top + down, width, height, [])


def layout(vi: Path) -> tuple[lvdiagram.Heap, lvlayout.Scene, Geometry]:
    """The diagram, what is on it, and where LabVIEW draws each object and wire of it. Frames have no place here."""
    with opened(vi) as f:
        reader = f.reader()
        s = lvlayout.scene_of(reader, vi)
        heap = diagram(f.diagram)
        at, left = places(vi, heap, s.uids(), lambda: f.panel, lambda: reader.call_paths)
    if left:
        from lvsession import Session
        with Session() as lv:
            at |= lv.geometry(vi, left)
    return heap, s, at


def places(vi: Path, heap: lvdiagram.Heap, uids: Iterable[int], front: Callable[[], ET.Element],
           calls: Callable[[], dict[str, str]]) -> tuple[Geometry, list[int]]:
    """`heap` is from `diagram`, `front` gives the heap of the panel, `calls` what each call on the diagram is linked to.
    Returns (where LabVIEW draws these as far as the file tells, those that only LabVIEW knows). A frame is in neither:
    what LabVIEW gives for one is the box around its contents, and nothing needs that."""
    import vi2aixml
    panel = functools.cache(lambda: _Panel(front()))

    def wire(e, dy, dx):
        ends = [(p[0] + dy, p[1] + dx) for t in e.findall("termList/*") if (p := _hotpoint(heap, t.get("uid")))]
        table = e.findtext("compressedWireTable")
        if table is None or len(ends) < 2 or len(ends) < len(e.findall("termList/*")):
            return None
        got = lvwire.joints(table, ends)
        return got and Placed(0, 0, 0, 0, got)

    def thing(uid):
        e = heap.full.get(uid)
        if e is None or e.find("bounds") is None and not e.get("class"):
            return panel().place(uid)
        if _unmeasured(e):
            return None
        dy, dx = heap.home[uid][1]
        kind = e.get("class")
        if kind == "signal":
            return wire(e, dy, dx)
        if kind == "term":
            return (at := heap.geo.rect(uid)) and _placed(Box(*at[0]), dy, dx)
        if kind in ("rSR", "lSR", "lTst"):
            own, d = heap.geo.tunnel.get(uid), e
            while d is not None and d.find("bounds") is None:
                d = heap.geo.parent.get(d)
            if own is None or d is None:
                return None
            dy, dx = heap.home[d.get("uid")][1]
            return _placed(rect(own, "termBounds"), dy + rect(d).top, dx + rect(d).left)
        if e.find("bounds") is None:
            return None
        box = rect(e)
        cell: Box | None = None
        if e.tag == "ddo":
            value = _value(e)
            if kind == "bDFixed" and value:               # a label moves it, by how much is not clear
                value = None if shown(e, "partsList/*[@class='label']") else Box(0, 0, 0, 0)
            return value and _placed(box, dy, dx)._replace(x=dx + box.left + value.left, y=dy + box.top + value.top)
        if kind == "prim":
            if known := learned().prims.get(e.findtext("primResID")):
                x, y, width, height = known
                cell = Box(y, x, y + height, x + width)
        elif kind in ("iUse", "polyIUse"):
            if box.bottom - box.top > 32:                  # an Express VI
                cell = Box(0, 0, box.bottom - box.top, box.right - box.left)
            elif box.bottom - box.top == box.right - box.left == 32:
                file = vi2aixml.link_file(calls().get(uid), str(vi))
                # LabVIEW makes the VIs of a channel itself, and draws them with another icon than their file has
                cell = icon(file) if file and "ChannelInstances" not in Path(file).parts else None
        elif kind != "timeLoop":                          # wider than the file says
            cell = Box(0, 0, box.bottom - box.top, box.right - box.left)
        label = shown(e, "label")
        if kind == "hiddenFBNode" and label:              # this one counts from the diagram
            label = Box(label.top - box.top, label.left - box.left, label.bottom - box.top, label.right - box.left)
        return cell and _placed(cell, dy + box.top, dx + box.left, label, shown(e, "instanceSelector"))
    out, left = {}, []
    for u in uids:
        if at := thing(str(u)):
            out[u] = at
        elif (e := heap.full.get(str(u))) is None or e.get("class") != "diag":
            left.append(u)
    return out, left
