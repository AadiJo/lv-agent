"""Change the code on a diagram where it lies. LabVIEW deletes the objects and wires that the new text does not have,
moves the new objects in from a VI built for that, and draws the new wires. What the edit does not name keeps its uid,
its place and the path of its wires, which a rebuild of the diagram cannot promise: that gives every tunnel and shift
register a new uid, and it needs the composer to know every object of the VI.

This does a part of all edits: nodes, calls and constants that come or go, structures that go, and any other wiring
between what is there. graft() raises Fail for the rest, and lvedit.write then rebuilds the diagram."""
import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import lvdiagram
import lvfile
import lvlayout
import lvmerge
import lvtext
import lvwire
from lvdiagram import Box
from lvfile import Fail, opened
from lvsession import Session
from lvswap import Replacement
from lvtext import Full, join, pairs

type Key = tuple[str, int]                # (name of a terminal, which of that name on its element)
type Slot = tuple[str, str, Key]          # (uid of the element, "i" for an end that reads or "o", the terminal)
type Wishes = dict[str, tuple[str | None, str | None, str | None]]   # see lvedit._wishes

WIRES = frozenset(("inputs", "outputs", "selectin", "maxin", "timeoutin", "count", "maxout", "selectout"))
MADE = ("Node", "Call", "Constant")       # what can come
REACH = 240                               # how far from where it belongs a new object may go to lie free


class _No(Fail):
    """This edit is not one for here. With LV_DEBUG the line that raises it says why."""


class NoRoom(Fail):
    """A structure has no free spot for a new object. Nothing is changed yet: the caller can make room at `x`, `y` of
    the whole diagram and call graft() again. `ways` are the (dx, dy) of room to try, one a call, the likelier first."""

    def __init__(self, structure: str, diagram: int, x: int, y: int, ways: list[tuple[int, int]]):
        super().__init__(f"no free spot in #{structure}")
        self.structure, self.diagram, self.x, self.y, self.ways = structure, diagram, x, y, ways


def _keyed(found: list[tuple[str, str | None]]) -> list[tuple[Key, str]]:
    seen, out = Counter[str](), []
    for name, ref in found:
        out.append(((name, seen[name]), ref or ""))
        seen[name] += 1
    return out


def ins(e: ET.Element) -> list[tuple[Key, str]]:
    """The ends of an element that read a wire: [(terminal, the wire or "")]. One that the text has an attribute for
    has the name the reader gives it."""
    hidden = [("#" + k, e.get(k)) for k in ("selectin", "maxin", "timeoutin") if k in e.attrib]
    if "." in e.get("cond", ""):          # "true" otherwise
        hidden.append(("#cond", e.get("cond")))
    return _keyed(pairs(e.get("inputs")) + hidden)


def outs(e: ET.Element) -> list[tuple[Key, str]]:
    """The ends that feed a wire, the same way."""
    return _keyed(pairs(e.get("outputs")) + [("#" + k, e.get(k)) for k in ("count", "maxout", "selectout") if k in e.attrib])


class Ends:
    """The terminals and wires of a VI as LabVIEW numbers them, by what the text calls them."""

    def __init__(self, vi: Path) -> None:
        import vi2aixml
        with opened(vi) as f:
            r = f.reader()
            self.scene = lvlayout.scene_of(r, vi)
            self.root = self.scene.root
            found: dict[tuple[str, str], list[tuple[int, str, str]]] = {}
            for t in dict.fromkeys([*r.term_owner.order, *r.term_owner]):
                o = r.term_owner.get(t)
                if isinstance(o, tuple) and t.isdigit() and o[0].get("uid"):
                    found.setdefault((o[0].get("uid"), "i" if o[2] else "o"), []).append((int(t), vi2aixml.escape(o[1]), r.term_net.get(t) or ""))
            self.term: dict[Slot, int] = {}
            self.sure = True              # False: a wire of the text has no terminal here, so nothing can be said
            for u, e in lvtext.elements(self.root).items():
                for side, slots in (("i", ins(e)), ("o", outs(e))):
                    free = found.get((u, side), [])
                    for key, ref in slots:
                        if hit := next((c for c in free if c[1:] == (key[0], ref)), None):
                            free.remove(hit)
                            self.term[u, side, key] = hit[0]
                        elif ref:
                            self.sure = False
            slot = {t: s for s, t in self.term.items()}
            # wire -> its (source, sink) pairs. Without one that the text does not show whole: that one stays as it is.
            self.wires: dict[int, list[tuple[int, int]]] = {}
            for d in r.diags:
                for sig in d.find("signalList") if d.find("signalList") is not None else ():
                    ends = [int(t.get("uid")) for t in sig.find("termList")]
                    feeds = [t for t in ends if t in slot and slot[t][1] == "o"]
                    if len(feeds) == 1 and all(t in slot for t in ends):
                        self.wires[int(sig.get("uid"))] = [(feeds[0], t) for t in ends if t != feeds[0]]


def _code(root: ET.Element) -> dict[str, ET.Element]:
    """uid -> element, without the comments. Raises _No for a uid that two elements have."""
    if any(n > 1 for n in Counter(e.get("uid") for e in root.iter() if e.get("uid")).values()):
        raise _No
    return {u: e for u, e in lvtext.elements(root).items() if e.tag != "FreeLabel"}


def _same(a: ET.Element, b: ET.Element) -> bool:
    """Is `b` the object `a`, whatever is wired to it?"""
    def plain(e):
        wire = "." in e.get("cond", "")
        return (e.tag, {k: v for k, v in e.attrib.items() if k not in WIRES and not (k == "cond" and wire)}, wire, (e.text or "").strip(),
                *(sorted(k for k, _ in _keyed(pairs(e.get(side)))) for side in ("inputs", "outputs")))
    return plain(a) == plain(b)


def _loose(root: ET.Element) -> list:
    """What has no uid, and so cannot be told apart: it has to be the same in both texts. Not the reader's remarks."""
    return sorted((p.get("uid") or "", e.tag, sorted(e.attrib.items()), (e.text or "").strip())
                  for p in root.iter() for e in p if not e.get("uid") and e.tag != "FreeLabel" and isinstance(e.tag, str))


def graft(lv: Session, r: Replacement, old: Full, new: Full, wishes: Wishes,
          relink: Callable[[Session, Full, Path], tuple[list[str], set[str]]]) -> tuple[Full, list[str], list[str], dict[str, str]]:
    """Make the code of the draft `r.draft`, which reads as the text `old`, that of `new`, in LabVIEW and without
    a rebuild. Comments and the VI's description are not its business. `wishes` are where the author wants new objects, `relink` is
    lvedit._relink. Returns (the new text with the uids LabVIEW gave the new objects, what was done, notes, {uid in
    the text: that uid}). Raises NoRoom, with the draft as it was, when a structure is full, and another Fail when
    this cannot do the edit: the draft may then be half done and is for the bin.
    The caller checks that the draft reads as the text it gets."""
    was = Ends(r.draft)
    had, wanted = lvtext.parse(old), lvtext.parse(new)        # not was.root: lvfile.read adds to what the reader gives
    told = lvtext.settings(new)
    if not was.sure or told and sorted(told) != sorted(lvtext.settings(old)) or any(w[2] for w in wishes.values()):
        raise _No
    before, now = _code(had), _code(wanted)
    kept = {u for u in before.keys() & now.keys() if _same(before[u], now[u])}
    fresh = [u for u in now if u not in kept]
    tops = [u for u in before if u not in kept and (before[u].get("uid_parent") in kept or before[u].get("uid_parent") == "root")]
    home = lambda e: e.get("uid_parent") == "root" or e.get("uid_parent") in kept
    made = lambda e: e.tag in MADE and e.get("_name") != "Feedback Node" and not (e.get("target") or "").endswith(".vim")
    attrs = lambda root: {k: v for k, v in root.attrib.items() if k not in ("_name", "description")}   # the caller's, like the comments
    for what, ok in (("the VI's own attributes", attrs(had) == attrs(wanted)), ("what has no uid", _loose(had) == _loose(wanted)),
                     ("an object moves to another structure", all(home(now[u]) for u in kept)),
                     ("a new object of a kind not made here", all(home(now[u]) and made(now[u]) and not len(now[u]) for u in fresh)),
                     # a new label or type: a rebuild gives that to the constant there is, a new one here would not have its size and look
                     ("a constant changes more than its value", not any(u in before and before[u].tag == now[u].tag == "Constant" for u in fresh)),
                     ("an object of a kind not removed here", all(before[u].tag == "Structure" or made(before[u]) for u in tops))):
        if not ok:
            raise _No(what)
    for a, b in [(had, wanted)] + [(before[u], now[u]) for u in kept]:   # frames and tunnels count by their order
        if [c.get("uid") for c in a if c.get("uid") in kept] != [c.get("uid") for c in b if c.get("uid") in kept]:
            raise _No

    def source(ref: str) -> Slot:
        """The end that a wire of the new text comes from."""
        u, _, name = ref.partition(".")
        ends = outs(now[u]) if u in now else []
        hits = [k for k, x in ends if x == ref] or [k for k, _ in ends if k[0] == name]
        if len(hits) != 1:
            raise _No
        return u, "o", hits[0]

    def terminal(slot: Slot, ends: Ends = was, uid: dict[str, str] = {}) -> int:
        if (t := ends.term.get((uid.get(slot[0], slot[0]), *slot[1:]))) is None:
            raise _No
        return t
    want = [(source(ref), (u, "i", key)) for u, e in now.items() for key, ref in ins(e) if ref]
    old_ends = lambda p: p[0][0] in kept and p[1][0] in kept
    stay = dict.fromkeys((terminal(a), terminal(b)) for a, b in want if old_ends((a, b)))
    cut = [w for w, ends in was.wires.items() if any(p not in stay for p in ends)]
    have = {p for w, ends in was.wires.items() if w not in cut for p in ends}
    draw = [p for p in stay if p not in have]
    later = [p for p in want if not old_ends(p)]
    if not (cut or tops or fresh or draw):
        return new, [], [], {}

    heap = lvdiagram.Heap.of(r.draft)
    donor, moves, notes = None, [], []
    if fresh:
        donor, ids, sizes, notes = _donor(lv, r, [now[u] for u in fresh], old, relink)
        feeds = {u: [a[0] for a, b in want if b[0] == u] for u in fresh}
        eats = {u: [b[0] for a, b in want if a[0] == u] for u in fresh}
        spots = _spots(lv, r.draft, was, heap, {u: (now[u].get("uid_parent"), sizes[n]) for n, u in enumerate(fresh)}, wishes, feeds, eats, set(tops), set(cut))
        moves = [(ids[n], *spots[u]) for n, u in enumerate(fresh)]
    lv.edit(r.draft, [*cut, *map(int, tops)], () if fresh else draw, donor, moves)
    uid = {}
    if fresh:
        got = Ends(r.draft)
        born = sorted((e for u, e in _code(got.root).items() if u not in kept), key=lambda e: int(e.get("uid")))
        kind = lambda e, parent: (e.tag, e.get("_name") if e.tag == "Node" else None, parent)
        for u in fresh:                   # LabVIEW numbers them as they come
            twin = next((e for e in born if kind(e, e.get("uid_parent")) == kind(now[u], now[u].get("uid_parent"))), None)
            if twin is None:
                raise _No
            born.remove(twin)
            uid[u] = twin.get("uid")
        if born:
            raise _No
        lv.edit(r.draft, wires=[*draw, *((terminal(a, got, uid), terminal(b, got, uid)) for a, b in later)])
        notes += [f"{now[u].get('_name') or now[u].get('target') or now[u].tag} {u} is #{n} on the diagram" for u, n in uid.items() if u != n]
    told = lvmerge.rename(wanted, told or lvtext.settings(old), uid)
    count = lambda n, what: [f"{n} {what}"] if n else []
    did = (count(len(fresh), "object(s) added") + count(len(tops), "object(s) removed")
           + count(len(draw) + len(later), "wire end(s) joined") + count(len(cut), "wire(s) removed"))
    return lvtext.spell(wanted, told), did, notes, uid


def _donor(lv, r, fresh: list[ET.Element], old: Full, relink) -> tuple[Path, list[int], list[tuple[int, int]], list[str]]:
    """Build a VI with nothing but the new objects, not wired: (the VI, the uid of each there, the (height, width) of
    each, notes). It lies beside the VI, so that a call in it finds its subVI the same way."""
    donor = r.trial()
    root, links = ET.Element("VI", {"_name": donor.name}), []
    for n, e in enumerate(fresh, 1):
        c = ET.SubElement(root, e.tag, e.attrib | {"uid": str(n), "uid_parent": "root"})
        c.text = e.text
        for side in ("inputs", "outputs"):
            if e.get(side):
                c.set(side, join((name, "") for name, _ in pairs(e.get(side))))
        # the object replaces one of the same uid: where that one's subVI is, as lvedit._trailers keeps it for a rebuild
        links += [re.sub(r'\buid="\d+"', f'uid="{n}"', p) for p in lvtext.settings(old) if re.search(rf'\buid="{e.get("uid")}"', p)]
    text = lvtext.spell(root, links)
    try:
        left = lvfile.compose(text, donor)[1]
    except lvfile.Unsupported:
        raise _No from None
    notes, linked = relink(lv, text, donor)
    if left:
        raise _No
    ids = list(range(1, len(fresh) + 1))
    if linked:                            # LabVIEW made each of those anew, with a uid of its own
        there = lvtext.elements(lvtext.parse(lvfile.read(donor)))
        spare = [e for u, e in there.items() if u not in map(str, ids)]
        for u in linked - there.keys():
            e = root[int(u) - 1]
            twin = next((x for x in spare if (x.tag, x.get("_name"), x.get("type")) == (e.tag, e.get("_name"), e.get("type"))), None)
            if twin is None:
                raise _No
            spare.remove(twin)
            ids[int(u) - 1] = int(twin.get("uid"))
    at = lv.geometry(donor, ids)
    return donor, ids, [(at[u].height or 32, at[u].width or 32) for u in ids], notes


def _spots(lv, vi: Path, ends: Ends, heap: lvdiagram.Heap, fresh: dict[str, tuple[str, tuple[int, int]]], wishes: Wishes,
           feeds: dict[str, list[str]], eats: dict[str, list[str]], going: set[str], cut: set[int]) -> dict[str, tuple[int, tuple[int, int]]]:
    """Where each new object goes: {uid: (uid of its diagram, (x, y) as LabVIEW counts them there)}. `fresh` has for each the element it goes
    into and its (height, width), `feeds` and `eats` what it is wired from and to, `going` and `cut` are the objects
    and wires that the edit removes. One with near= or below= goes beside that object, one that replaces an object
    where that was, another between what it is wired to, level with it, all of them to the nearest spot where nothing
    lies and no wire of an object placed before it will run. Raises NoRoom when a structure has no such spot."""
    s, at = lv.layout(vi, ends.scene)
    rooms = {room.diagram: room for room in lvlayout.rooms(heap, s, at)}
    holder = {d.get("uid"): e.get("uid") for e in heap.full.values() for d in e.findall("diagramList/*")}
    busy: dict[str, list[Box]] = {}
    placed: dict[str, Box] = {}

    def box(u: str) -> Box | None:
        got = at.get(int(s.terminal.get(u, u))) if u.isdigit() else None
        return placed.get(u) or (got.box if got else None)

    def diagram(parent: str) -> str:
        h = heap.full.get(parent)
        if parent == "root":
            return str(s.diagram)
        if h is None:
            raise _No
        inside = h.findall("diagramList/*")
        if h.get("class") != "diag" and len(inside) != 1:
            raise _No                     # a structure with frames: the text has to say which
        return parent if h.get("class") == "diag" else inside[0].get("uid")

    def origin(d: str) -> tuple[int, int]:
        """Where LabVIEW counts the positions in a diagram from: the inside of its structure."""
        if d not in holder:
            return 0, 0
        h, (y, x) = heap.full[holder[d]], heap.home[holder[d]][1]
        if h.find("contRect") is None:
            raise _No
        top, left = lvdiagram.rect(h, "contRect")[:2]
        return y + top, x + left

    out, todo = {}, list(fresh)
    while todo:
        ready = lambda u: (wishes.get(u) or (None, None))[1] not in todo and any(box(v) for v in feeds[u] + eats[u])
        u = next((u for u in todo if ready(u)), todo[0])
        todo.remove(u)
        (parent, (h, w)), wish = fresh[u], wishes.get(u) or (None, None, None)
        d = diagram(parent)
        if d not in busy:
            room = rooms.get(d)
            walls = at.get(int(holder[d])) if d in holder else None
            rooms[d] = room = room or lvlayout.Room(walls.box if walls and walls.width else None, diagram=d)
            busy[d] = ([b for v, _, b in room.things if v not in going]
                       + [p for wire, _ in room.wires if wire.uid not in cut for p in lvwire.pieces(at[wire.uid].joints)])
        walls = rooms[d].walls
        inside = lambda y, x: not walls or (walls[0] + 24 <= y and walls[1] + 12 <= x and y + h <= walls[2] - 12 and x + w <= walls[3] - 12)
        free = lambda y, x: not any(lvdiagram.hits(Box(y, x, y + h, x + w), b, 8) for b in busy[d])
        level = lambda b: (b.top + b.bottom - h) // 2
        a = box(wish[1]) if wish[1] else None
        left, right = [b for v in feeds[u] if (b := box(v))], [b for v in eats[u] if (b := box(v))]
        if a:
            y, x = (a.bottom + 16, a.left) if wish[0] == "below" else (level(a), a.right + 24)
        elif u in going and (a := box(u)):
            y, x = a.top, a.left
        elif left and right:
            y, x = (level(left[0]) + level(right[0])) // 2, (max(b.right for b in left) + min(b.left for b in right) - w) // 2
        elif left:
            y, x = level(left[0]), max(b.right for b in left) + 40
        elif right:
            y, x = level(right[0]), min(b.left for b in right) - w - 40
        elif walls:
            y, x = walls[0] + 24, walls[1] + 12
        else:
            y, x = max((b.bottom for b in busy[d]), default=40) + 24, min((b.left for b in busy[d]), default=40)
        steps = sorted(range(-REACH, REACH + 1, 8), key=abs)
        # as near as it goes, and below before above: what comes in level, from the code before it, is mostly the upper input
        spot = next(((y + dy, x + dx) for dy, dx in sorted(((dy, dx) for dy in steps for dx in steps), key=lambda p: (abs(p[0]) + abs(p[1]), -p[0]))
                     if inside(y + dy, x + dx) and free(y + dy, x + dx)), None)
        if not spot:
            if walls:
                low = walls[2] - walls[0] < h + 36                # no row of it takes the object: wider does not help
                raise NoRoom(holder[d], s.diagram, min(max(x, walls[1] + 12), walls[3] - 12), min(max(y, walls[0] + 24), walls[2] - 12),
                             sorted([(w + 48, 0), (0, h + 40)], reverse=low))
            spot = max((b.bottom for b in busy[d]), default=40) + 24, min((b.left for b in busy[d]), default=40)
        placed[u] = Box(spot[0], spot[1], spot[0] + h, spot[1] + w)
        busy[d].append(placed[u])
        # its wires are not drawn yet: keep the run of each free, so that the next new object does not go on one
        mid = lambda b: (b.top + b.bottom) // 2
        busy[d] += [Box(min(mid(a), mid(b)), a.right, max(mid(a), mid(b)) + 1, b.left)
                    for a, b in [(a, placed[u]) for a in left] + [(placed[u], b) for b in right] if a.right < b.left]
        y, x = origin(d)
        out[u] = int(d), (spot[1] - x, spot[0] - y)
    return out
