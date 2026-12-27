"""Edit a VI: put in a new text, or move what is on its diagram. An edit touches as little of the file as it can, and a VI
that LabVIEW refuses never takes the place of the old one."""
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import lvfile
import lvdiagram
import lvlayout
import lvtext
import lvwire
from lvfile import CannotRepack, Fail, opened
from lvsession import Session
from lvswap import Replacement
from lvtext import Compact, Full


def write(lv: Session | None, text: Compact, v: Path, relayout: bool = False) -> tuple[str, list[str]]:
    """Make the VI `v` what the text says: (what was done and what LabVIEW says to it, notes). Constants and comments
    that changed are patched into the file. Other code changes where it lies when lvgraft can do that. Anything else
    rebuilds the diagram, in the old layout unless `relayout`, and so does every edit without `lv`: nothing checks
    the result then. Raises Fail, and the VI is as it was, when the text does not work."""
    t = time.perf_counter()
    with Replacement(v, lv) as r:
        was = v.read_bytes() if v.exists() else None
        old = Full("") if was is None else lvfile.read(v, was)
        have = set(re.findall(r'\buid="(\d+)"', old))
        # near= and below= stay on the comments for now: those can go in without a rebuild
        asked, wishes, there = _wishes(lvtext.from_compact(text, v), have)
        new, more, _ = _wishes(_numbered(asked), have, comments=True)
        if pushy := [u for u, w in more.items() if w[2]]:
            raise Fail(f'push= on comment {pushy[0]}: push is for code. A comment goes to a free spot beside its near=.')
        wishes |= more
        for u, (which, to, push) in wishes.items():
            if to is not None and (not re.search(rf'\buid="{re.escape(to)}"', new) or to == u):
                raise Fail(f'{which}="{to}" on element {u}: no element {to} in the text. Take the uid from lv read.')
            if push not in (None, "right", "down"):
                raise Fail(f'push="{push}" on element {u}: it is push="right" or push="down".')
            if push == "right" and which == "below":
                raise Fail(f'below="{to}" with push="right" on element {u}: near="{to}" push="right" puts it at the right of '
                           f'#{to}, below="{to}" push="down" under it.')
        stay = [f"near=, below= or push= on #{u} did nothing: it was on the diagram already and stays there. "
                'lv layout "move UID X,Y" moves an old object.' for u in there]
        how, swap, notes, done, grafted = "new", False, [], None, False
        if v.exists():
            edit = _only_comments(old, asked)
            if edit and not any(edit):
                return "no change", stay
            if done := edit and _in_place(lv, r, was, edit, new):
                how, notes = done
            elif _is_global(v):
                raise Fail("a global VI cannot be rebuilt, its users would lose their links. Change it in LabVIEW.")
            elif done := _grafted(lv, r, old, asked, new, wishes) if edit is None and lv and not relayout else None:
                (how, notes), grafted = done, True
                if how == "no change":
                    return how, stay
            else:
                how, swap = "diagram rebuilt", True
                if not lvtext.settings(new):
                    new = _trailers(old, new)
        if not done:
            import lvkeep                                     # only a rebuild needs it: 2 ms of every other edit
            laid, notes = lvkeep.compose(new, r.draft, v, wishes, relayout) if swap else lvfile.compose(new, r.draft)
            unlinked, relinked = _relink(lv, new, r.draft)
            if lv and swap and re.search(r'<Call\b[^>]*\btarget="[^"]*\.vim"', new):
                _settle(lv, r)
            notes += unlinked + _lost(new, r.draft, relinked)
            how += f", {laid}" if swap else ""
        state, clear = "NOT checked in LabVIEW", ""
        if lv:
            state = "LabVIEW accepts it"
            if errors := lv.errors(r.draft):
                before = (lv.errors(v) or []) if v.exists() else []
                fresh = [e for e in errors if e not in before]
                if fresh:
                    raise Fail("LabVIEW says it is broken, nothing written:\n  " + "\n  ".join(fresh)
                               + ("\n  (it was broken before too, these lines are new)" if before else ""))
                state = "STILL BROKEN as before, no new errors: " + "; ".join(errors)
            else:
                lv.errors(r.draft)                    # a file with a bad object opens once, then no more: this raises
            if how == "new":
                _tidy(lv, r, "<?lvmcp window" in new)
            if how == "new" or swap or grafted:       # said when clean too, so that nobody lists the layout to see
                over = _overlaps(lv, r.draft, v if swap or grafted else None)
                cut, before = _outside(r.draft, v if swap or grafted else None)
                over += cut
                notes += over + before
                clear = "" if over else ", no new overlaps" if swap or grafted else ", no overlaps"
        if n := r.put(rebuilt=swap):
            state += f", and so are its {n} caller(s)" if "accepts" in state else ""
        return f"{how}, {state}{clear} ({time.perf_counter() - t:.1f} s)", [*notes, *stay]


def layout(v: Path, ops: list[str], png: Path | None = None) -> list[str]:
    """Do the layout operations (see _steps) on the VI, with a picture of the result in `png`: notes on what now lies on or
    outside of what. Raises Fail, and the VI is as it was, when one cannot be done or the code would change."""
    s = lvlayout.scene(v)
    steps, through = _steps(s, ops)
    with Session() as lv, Replacement(v, lv) as r:
        before = lv.errors(v)
        shutil.copyfile(v, r.draft)
        spaced = [w.uid for w in s.wires] if any(name == "space" for name, _ in steps) else []
        old = lv.geometry(v, spaced) if spaced else {}
        if steps:
            lv.arrange(r.draft, steps)
        want = {}
        if through or spaced:
            at = lv.geometry(r.draft, spaced or [w.uid for w, _ in through])
            want = _undetour(lv, r.draft, old, at, {*spaced} - {w.uid for w, _ in through})
            for w, corners in through:
                lines = lvwire.paths(at[w.uid].joints)
                try:
                    want[w.uid] = lvwire.table(lines[0][0], [l[-1] for l in lines], corners)
                except ValueError as e:
                    raise Fail(f"route {w.name}: {e}. Nothing written.") from None
        if want:
            r.take(r.trial())
            lvlayout.set_tables(r.draft, want)
        if _code(r.draft) != _code(v):
            raise Fail("nothing written: LabVIEW updates the code of this older VI when it saves it. Save it in LabVIEW once, then try again")
        if (after := lv.errors(r.draft)) and not before:
            raise Fail("LabVIEW says it is broken, nothing written:\n  " + "\n  ".join(after))
        if png:
            lv.see(r.draft, diagram=png)
        out = [f"{x}. Make room with space, or move it back" for x in _outside(r.draft, v)[0]] + _overlaps(lv, r.draft)
        r.put()
    return out


def _undetour(lv, draft: Path, old, at, wires) -> dict[int, str]:
    """LabVIEW's make-space sends some wires round. For those of `wires`, which lay as `old` and now lie as `at`, the
    table that makes each straight again, {uid: table}. One that has no such table LabVIEW routes anew, here."""
    want, again = {}, []
    for u in wires:
        if bad := lvwire.detour(old[u].joints, at[u].joints):
            try:
                want[u] = lvwire.table(*bad)
            except ValueError:
                again.append(("route", {"uid": u}))
    if again:
        lv.arrange(draft, again)
    return want


def _make_room(lv, r: Replacement, steps) -> None:
    """Run the space steps of lv layout on the draft, and make the wires straight that LabVIEW sent round for them."""
    wires = [w.uid for w in lvlayout.scene(r.draft).wires]
    old = lv.geometry(r.draft, wires)
    lv.arrange(r.draft, steps)
    if want := _undetour(lv, r.draft, old, lv.geometry(r.draft, wires), wires):
        r.take(r.trial())
        lvlayout.set_tables(r.draft, want)


def _steps(s, ops):
    """Layout operations as steps for LabVIEW, and the wires to lay through given points: (Wire, corners)."""
    steps, through = [], []
    point = lambda x: [int(n) for n in x.split(",")]
    by_name = {w.name: w for w in s.wires}
    known = lvtext.elements(s.root)
    for op in ops:
        try:
            what, *a = op.split()
            if what in ("move", "panel") and a[0] not in known:
                raise Fail(f"no element with uid {a[0]}. Take it from lv read.")
            if what == "space":
                (x, y), (dx, dy) = map(point, a)
                steps.append(("space", {"uid": s.diagram, "to": [x, y, x + dx, y + dy]}))
            elif what == "move":
                (x, y), uid = point(a[1]), s.terminal.get(a[0], int(a[0]))
                steps.append(("move", {"uid": uid, "to": [x, y]}))
            elif what == "panel":
                if a[0] not in s.terminal:
                    raise Fail(f"{a[0]} is not a control or indicator")
                x, y = point(a[1])
                steps.append(("move", {"uid": int(a[0]), "to": [x, y]}))
            elif what == "route":
                if (m := re.fullmatch(r"\s*route\s+(.+?)((?:\s+-?\d+(?:,-?\d+)?)*)\s*", op)) is None:  # "43.error out 300"
                    raise ValueError
                name, to = m.groups()
                if name not in by_name:  # quoted for a shell once too often
                    name = name.replace("\\ ", " ").strip("'\"")
                w, to = by_name.get(name) or by_name.get(name.partition(".")[0]), to.split()
                if not w:
                    raise Fail(f"no wire starts at '{name}'. lv layout X.vi lists them.")
                if to:
                    through.append((w, int(to[0]) if "," not in to[0] else [tuple(point(p)) for p in to]))
                else:
                    steps.append(("route", {"uid": w.uid}))
            elif what == "clean":
                steps.append(("clean", {}))
            else:
                raise ValueError
        except (ValueError, IndexError, AttributeError):
            raise Fail(f"cannot read '{op}'. Operations: space X,Y DX,DY | move UID X,Y | panel UID X,Y | route WIRE [X | X,Y ...] | clean") from None
    return steps, through


def _only_constants(old: Full, new: Full):
    """The constants whose value changed, when nothing else did. None otherwise."""
    a, b = ([e for e in ET.fromstring(lvtext.pack(t)).iter()] for t in (old, new))
    if len(a) != len(b):
        return None
    changed = []
    for x, y in zip(a, b):
        if (x.tag, (x.text or "").strip()) != (y.tag, (y.text or "").strip()):
            return None
        if x.attrib != y.attrib:
            if x.tag != "Constant" or {k: v for k, v in x.items() if k != "value"} != {k: v for k, v in y.items() if k != "value"}:
                return None
            changed.append(y)
    return changed


def _patch_constants(vi: Path, was: bytes, changed, new: Full, out: Path) -> bool:
    """Write the VI, whose file holds `was`, to `out` with new constant values and touch nothing else, so the layout
    stays as drawn: viconst puts the new bytes straight into the file. False, and nothing is written, when one of them
    cannot be found or encoded, or does not read back as asked; the caller then rebuilds."""
    import aixml2vi
    import viconst
    full = lvtext.elements(lvtext.parse(new))
    asked = {}
    for c in changed:
        e = full[c.get("uid")]
        try:
            t = aixml2vi.type_tree(e.get("type"), label=e.get("_name") or None, constant=True)
            asked[int(e.get("uid"))] = (t, e.get("value"), bytes.fromhex(aixml2vi.const_value(t, e.get("value"))))
        except Exception:
            return False
    done = viconst.set_values(was, {u: b for u, (_, _, b) in asked.items()})
    if done is None:
        return False
    data, old = done
    if not all(_reads_back(t, old[u], b, v) for u, (t, v, b) in asked.items()):
        values = {u: e.get("value") for u, e in lvtext.elements(lvtext.parse(lvfile.read(vi, data))).items()}
        if any(values.get(c.get("uid")) != full[c.get("uid")].get("value") for c in changed):
            return False
    out.write_bytes(lvfile.padded(data))
    return True


def _reads_back(t, old: bytes, new: bytes, value: str) -> bool:
    """Does the type that a constant's text gives, `t`, read the bytes the constant held and write them back the same,
    and read its new bytes as `value`? Then it is the type the file keeps for it, and the file reads as asked without
    reading the whole VI again. False sends the caller to that slow check."""
    import aixml2vi
    import vi2aixml
    try:
        held = vi2aixml.decode_value(t, old.hex().upper())
        return (held is not None and bytes.fromhex(aixml2vi.const_value(t, held)) == old
                and vi2aixml.decode_value(t, new.hex().upper()) == value)
    except Exception:
        return False


TAG = re.compile(r'<(\w+)((?:\s+[\w:.-]+="[^"]*")*)\s*/?>')
WISH = re.compile(r'\s+(near|below|push)="([^"]*)"')


def _wishes(text: Full, have, comments=False):
    """Take near="UID", below="UID" and push="right" or "down" off the elements that are not comments, or with
    `comments` off the comments: (the text, {uid: ("near", "below" or None, UID or None, the push or None)} for those
    of them that the old VI, which has the uids `have`, does not hold, the uids of those that it holds).
    One on an object that is there already says nothing: lv layout moves those."""
    found, there = {}, []

    def tag(m):
        said = dict(WISH.findall(m[2]))
        if (m[1] == "FreeLabel") != comments or not said:
            return m[0]
        uid = re.search(r'\buid="([^"]*)"', m[2])
        which = next((k for k in ("below", "near") if k in said), None)
        if uid and uid[1] not in have:
            found[uid[1]] = which, said.get(which), said.get("push")
        elif uid:
            there.append(uid[1])
        else:
            raise Fail(f'<{m[1]}> with {" ".join(f"{k}=" for k in said)} needs a uid of its own, one that lv read does not show.')
        return m[0].replace(m[2], WISH.sub("", m[2]))
    return Full(TAG.sub(tag, text)), found, there


def _numbered(text: Full) -> Full:
    """Give each comment without a uid one that is free: the checks after a rebuild find an object by its uid."""
    top = max([int(u) for u in re.findall(r'\buid="(\d+)"', text)] + [0])
    count = iter(range(top + 1, top + 1 + text.count("<FreeLabel")))
    return Full(re.sub(r"<FreeLabel\b(?![^>]*\buid=)", lambda m: f'<FreeLabel uid="{next(count)}"', text))


def comments_of(text: Full) -> tuple[Full, list[ET.Element]]:
    """(the document without its comments, the comments). Each comment has its uid_parent."""
    root = lvtext.parse(text)
    found = [(p, e) for p in root.iter() for e in p.findall("FreeLabel")]
    for p, e in found:
        p.remove(e)
    return lvtext.spell(root), [e for _, e in found]


def _only_comments(old: Full, new: Full):
    """(constants with a new value, comments added, comments with new words, uids of comments removed) when the edit
    is nothing but that. None otherwise, and for a comment with an arrow that comes, goes or moves."""
    (a, was), (b, now) = comments_of(old), comments_of(new)
    constants = _only_constants(a, b)
    edit = None if constants is None else _comment_edit(was, now)
    return None if constants is None or edit is None else (constants, *edit)


def _comment_edit(was: list[ET.Element], now: list[ET.Element]) -> tuple[list[ET.Element], list[ET.Element], list[str]] | None:
    """(comments added, comments with new words, uids of comments removed) between the comments of two texts. None
    for a comment with an arrow that comes, goes or moves."""
    left: dict[str | None, ET.Element] = {e.get("uid"): e for e in was}
    added, reworded = [], []
    for e in now:
        o = left.pop(e.get("uid"), None)
        if o is None:
            if e.get("about"):
                return None
            added.append(e)
        elif e.get("near") is None and (o.get("uid_parent"), o.get("about")) != (e.get("uid_parent"), e.get("about")):
            return None
        elif o.get("comment") != e.get("comment"):
            reworded.append(e)
    if any(o.get("about") for o in left.values()):
        return None
    return added, reworded, [u for u in left if u]


def _comment_size(comment):
    """(height, width) of the box LabVIEW needs for the text: it does not grow a box that is too small."""
    import aixml2vi
    lines = aixml2vi.unescape(comment or "").split("\n")
    return 16 * len(lines) + 2, 6 * max(len(l) for l in lines) + 10


def _spots(lv, vi, added):
    """Where each new comment goes: [(element, uid of its diagram in the heap, (top, left) in that diagram, x, y on
    the whole diagram, what it is beside, a note or None)]. One with near="UID" goes to the nearest free spot beside
    that object, in the diagram of that object; when that is a frame too small for it, beside the structure. One
    without goes above all the code, or in a structure to the first free spot.
    None when a diagram is empty or has no room: the caller then rebuilds, and that grows the structure."""
    from collections import Counter
    s, at = lv.layout(vi)
    heap = lvdiagram.Heap.of(vi)
    known = lambda u: heap.full.get(str(s.terminal.get(u, u)))
    rooms = {r.diagram: r for r in lvlayout.rooms(heap, s, at)}
    holder = {d.get("uid"): e.get("uid") for e in heap.full.values() for d in e.findall("diagramList/*")}
    thing = lambda d, u: next((t[2] for t in rooms[d].things if t[0] == u), None) if d in rooms else None
    busy, start, out = {}, {}, []
    for el in added:
        if not (el.get("comment") or "").strip():
            raise Fail("a FreeLabel needs a comment=")
        below = el.get("below")
        near, parent, anchor, note = el.get("near") or below, heap.full.get(el.get("uid_parent")), None, None
        if near:
            if (k := known(near)) is None or heap.home.get(k.get("uid"), (None,))[0] is None:
                raise Fail(f'near="{near}": no element {near} on the diagram. Take the uid from lv read. '
                           "A comment beside code that is new too goes in the same write without a near=, then lv layout moves it.")
            d = heap.home[k.get("uid")][0].get("uid")
            anchor = thing(d, near)
            if not anchor:
                raise Fail(f'near="{near}": #{near} is a tunnel or a frame. Name a node, a constant, a terminal or a whole structure.')
        elif el.get("uid_parent") == "root":
            d = str(s.diagram)
        elif parent is not None and parent.get("class") == "diag":
            d = parent.get("uid")
        elif parent is not None and len(parent.findall("diagramList/*")) == 1:
            d = parent.find("diagramList/*").get("uid")
        else:
            raise Fail("a FreeLabel goes at the top level, in a loop, or in one frame of a case, event or sequence structure")
        h, w = _comment_size(el.get("comment"))
        while True:
            room = rooms.get(d)
            if not room:
                return None
            if d not in busy:
                busy[d] = [t[2] for t in room.things] + [p for wire, _ in room.wires for p in lvwire.pieces(at[wire.uid].joints)]
                # LabVIEW's pixels count from elsewhere than the heap's: an object that has both says by how much
                both = [o for u, name, _ in room.things if not name.startswith("the label of") and (o := known(u)) is not None]
                start[d] = Counter((at[int(o.get("uid"))].y - lvdiagram.rect(o).top, at[int(o.get("uid"))].x - lvdiagram.rect(o).left)
                                   for o in both).most_common(1)[0][0]
            walls = room.walls
            inside = lambda y, x: not walls or (walls[0] + 24 <= y and walls[1] + 12 <= x
                                                and y + h <= walls[2] - 12 and x + w <= walls[3] - 12)
            free = lambda y, x: not any(lvdiagram.hits((y, x, y + h, x + w), b, 4) for b in busy[d])
            if anchor:
                t, l, b, r = anchor
                steps = range(0, 246, 6)
                ys = sorted({v for k in steps for v in (t - h - 8 - k, b + 8 + k, t + k, t - k)})
                xs = sorted({v for k in steps for v in (l - w - 8 - k, r + 8 + k, l + k, l - k)})

                def far(p):                                   # the gap to the object, then how far out of line with it
                    dy, dx = max(t - p[0] - h, p[0] - b, 0), max(l - p[1] - w, p[1] - r, 0)
                    return dy + dx + (abs(p[1] - l) if dx == 0 else abs(p[0] - t)) / 2 + (p[0] > t) + (32768 if below and p[0] < b else 0)
                spots = sorted(((y, x) for y in ys for x in xs if inside(y, x) and not lvdiagram.hits((y, x, y + h, x + w), anchor, 8)), key=far)
                spot = next((p for p in spots if free(*p)), None)
                if not spots and d in holder and thing(heap.home[holder[d]][0].get("uid"), holder[d]):
                    note = f"the frame of #{el.get('near')} is too small for the comment, it is beside structure #{holder[d]}"
                    near, d = holder[d], heap.home[holder[d]][0].get("uid")
                    anchor = thing(d, near)
                    continue
                if not spot and spots:
                    spot, note = spots[0], f"no free spot within 240 px of #{near}: the comment lies on something. lv layout moves it."
            elif room.walls:
                spot = next(((y, x) for y in range(room.walls[0] + 24, room.walls[2], 6) for x in range(room.walls[1] + 12, room.walls[3], 6)
                             if inside(y, x) and free(y, x)), None)
            else:
                spot = min(b[0] for b in busy[d]) - h - 12, min(b[1] for b in busy[d])
            break
        if not spot:
            return None
        busy[d].append((*spot, spot[0] + h, spot[1] + w))
        out.append((el, d, (spot[0] - start[d][0], spot[1] - start[d][1]), spot[1], spot[0], near, note))
    return out


def _patch_comments(lv, vi, added, reworded, removed, out):
    """Add, reword and remove diagram comments in a copy of the VI and touch nothing else, so the layout stays as
    drawn. Returns (what it did, notes), or None when it cannot."""
    import aixml2vi
    import lvheap
    spots = _spots(lv, vi, added) if added else []
    if spots is None:
        return None
    did, notes, want = [], [n for *_, n in spots if n], {}
    with opened(vi) as f:
        heap = lvdiagram.Heap(f.diagram)
        plane = {c: z for z in f.diagram.iter("zPlaneList") for c in z}
        uid = f.last_uid()
        text = lambda e: '"%s"' % lvheap.lv_text(aixml2vi.unescape(e.get("comment")))
        for e in reworded:
            lab = heap.full.get(e.get("uid"))
            if lab is None or lab.find("textRec/text") is None or lab.find("bounds") is None:
                return None
            t, l, b, r = lvdiagram.rect(lab)
            lab.find("textRec/text").text = text(e)
            if b > t and r > l:                               # any other box LabVIEW sizes to its text when it loads
                h, w = _comment_size(e.get("comment"))
                lvdiagram.put(lab, (t, l, t + h, l + w))
            want[e.get("uid")] = e.get("comment")
        for u in removed:
            lab = heap.full.get(u)
            if lab is None or lab not in plane or lab.find("attachment") is not None:
                return None
            plane[lab].remove(lab)
            plane[lab].set("elements", str(len(plane[lab])))
            want[u] = None
        for e, d, (top, left), x, y, near, _ in spots:
            z = heap.full[d].find("zPlaneList")
            if z is None:
                return None
            uid += 1
            h, w = _comment_size(e.get("comment"))
            lab = ET.Element("SL__arrayElement", {"class": "label", "uid": str(uid)})
            ET.SubElement(lab, "objFlags").text = aixml2vi.Composer.LABEL_FLAGS
            ET.SubElement(lab, "howGrow").text = "240"
            ET.SubElement(lab, "bounds").text = lvheap.fmt_bounds((top, left, top + h, left + w))
            ET.SubElement(ET.SubElement(lab, "image", {"class": "Image"}), "ImageResID").text = "-619"
            ET.SubElement(lab, "bgColor").text = aixml2vi.Composer.LABEL_COLOUR
            rec = ET.SubElement(lab, "textRec", {"class": "textHair"})
            ET.SubElement(rec, "mode").text = aixml2vi.Composer.LABEL_MODE
            ET.SubElement(rec, "text").text = text(e)
            ET.SubElement(rec, "bgColor").text = aixml2vi.Composer.LABEL_COLOUR
            z.insert(0, lab)                                  # z-order runs newest first
            z.set("elements", str(len(z)))
            want[str(uid)] = e.get("comment")
            did.append(f"comment #{uid} added" + (f" near #{near}" if near else "") + f" at {x},{y}")
        try:
            data = f.packed()
        except CannotRepack:
            return None
    got = {e.get("uid"): e.get("comment") for e in comments_of(lvfile.read(vi, data))[1]}
    if any(got.get(u) != c for u, c in want.items()):
        return None
    out.write_bytes(data)
    did += [f"{len(n)} comment(s) {what}" for n, what in ((reworded, "reworded"), (removed, "removed")) if n]
    return ", ".join(did), notes


def _in_place(lv, r, was, edit, new):
    """Make the draft from the VI, whose file holds `was`, with nothing but the changed constants and comments patched
    in. Returns (what was done, notes), or None when that cannot be done: the caller then rebuilds the diagram."""
    changed, added, reworded, removed = edit
    did, notes = [], []
    if changed:
        if not _patch_constants(r.vi, was, changed, new, r.draft):
            return None
        did.append(f"{len(changed)} constant(s) changed")
    if added or reworded or removed:
        with_comments = r.trial()
        done = lv and _patch_comments(lv, r.draft if changed else r.vi, added, reworded, removed, with_comments)
        if not done:
            return None
        r.take(with_comments)
        did, notes = did + [done[0]], done[1]
    return ", ".join(did) + " in place, layout kept", notes


def _small(old: Full, asked: Full) -> Full:
    """The old text with the new values of its constants: the part of an edit that _patch_constants does."""
    root, want = lvtext.parse(old), lvtext.elements(lvtext.parse(asked))
    apart = lambda e: {k: x for k, x in e.items() if k not in ("value", "outputs")}
    for u, e in lvtext.elements(root).items():
        if e.tag == "Constant" and u in want and want[u].tag == "Constant" and apart(e) == apart(want[u]):
            e.set("value", want[u].get("value", ""))
    return lvtext.spell(root, lvtext.settings(old))


def _grafted(lv: Session, r: Replacement, old: Full, asked: Full, new: Full, wishes) -> tuple[str, list[str]] | None:
    """Make the draft from the VI with the edit done on the diagram as it lies: new values of constants as
    _patch_constants writes them, then the rest of the code in LabVIEW, see lvgraft, then the VI's description and the
    comments, which may be beside that new code. Returns (what was done, notes), ("no change", []) for an edit that is none, or None when
    that cannot be done or does not come out as the text: there is no draft then, and the caller rebuilds the
    diagram."""
    import lvgraft
    import lvmerge
    try:
        first = _small(old, asked)
        changed = _only_constants(old, first)
        if changed and _patch_constants(r.vi, r.vi.read_bytes(), changed, first, r.draft):
            did = [f"{len(changed)} constant(s) changed"]
        elif changed == []:
            shutil.copyfile(r.vi, r.draft)
            did = []
        else:
            raise Fail("the constants")
        grew = []
        while True:
            try:
                text, done, notes, uid = lvgraft.graft(lv, r, first, new, wishes, _relink)
                break
            except lvgraft.NoRoom as full:                    # one way, then the other, then it is a rebuild
                if len(grew) == len(full.ways):
                    raise
                dx, dy = full.ways[len(grew)]
                _make_room(lv, r, [("space", {"uid": full.diagram, "to": [full.x, full.y, full.x + dx, full.y + dy]})])
                grew.append(f"no free spot for the new code in #{full.structure}: made {dx or dy} px of room {'to the right' if dx else 'down'} "
                            f"at {full.x},{full.y}, as Ctrl+drag does. What lay past that point moved on")
        notes = grew + notes
        target = lvtext.parse(asked)                          # its comments say where they go, by the uids of the text
        if (said := target.get("description", "")) != lvtext.parse(old).get("description", ""):
            lv.describe(r.draft, said)
            done = [*done, "description changed"]
        lvmerge.rename(target, [], uid)
        for c in target.iter("FreeLabel"):
            for k in ("near", "below", "about"):
                if c.get(k) in uid:
                    c.set(k, uid[c.get(k)])
        edit = _comment_edit(comments_of(lvfile.read(r.draft))[1], comments_of(lvtext.spell(target))[1])
        if edit is None:
            raise Fail("the comments")
        did += done
        if any(edit):
            with_comments = r.trial()
            if not (said := _patch_comments(lv, r.draft, *edit, with_comments)):
                raise Fail("the comments")
            r.take(with_comments)
            did, notes = [*did, said[0]], notes + said[1]
        if not did:
            return "no change", []
        code = lambda t: comments_of(t)[0]
        bad = [c for c in lvmerge.changes(code(text), code(lvfile.read(r.draft))) if re.match(LOST + r"|\+ (?!<)|~ .*: lies in |~ the VI: ", c)]
        # a rebuild says what is wrong with the text, if that is what breaks it, and it makes room in a structure
        bad += _outside(r.draft, r.vi)[0] or [e for e in lv.errors(r.draft) or [] if e not in (lv.errors(r.vi) or [])]
        if bad:
            raise Fail("\n".join(bad))
        return ", ".join(did) + " in place, layout kept", notes
    except Fail:
        if os.environ.get("LV_DEBUG"):
            import traceback
            traceback.print_exc()
    lvfile.drop(r.draft)
    r.take(r.trial())
    return None


def _trailers(old: Full, new: Full) -> Full:
    """The settings AIXML has no element for (reentrancy, window, pane pattern, link paths), from the VI replaced."""
    root = lvtext.parse(new)
    uids = lvtext.elements(root)
    keep = [p for p in lvtext.settings(old) if not (m := re.search(r'\buid="(\d+)"', p)) or m[1] in uids]
    return lvtext.spell(root, keep)


def _relink(lv, wanted: Full, draft: Path):
    """Have LabVIEW put back the typedef links that the composer cannot write: a typedef in a typedef, an array, a
    member of a library. Returns (notes, uids that LabVIEW replaced by a linked object). The draft is read only when the
    text links a typedef somewhere: reading it back was a sixth of a rebuild."""
    import aixml2vi
    linked = [(u, e) for u, e in lvtext.elements(lvtext.parse(wanted)).items() if e.get("ctl")]
    if not linked:
        return [], set()
    have, jobs = lvtext.elements(lvtext.parse(lvfile.read(draft))), []
    for u, e in linked:
        if u in have and not have[u].get("ctl"):
            ctl = Path(e.get("ctl").replace(r"\5C", "\\"))
            defined = aixml2vi.ctl_typedef(str(ctl))[0]
            whole = defined is not None and defined.find("TypeDesc").get("Type") == "Array"
            kind = "constant" if e.tag == "Constant" else "element" if have[u].get("type", "").startswith("array") and not whole else "control"
            jobs.append((e, ctl, kind))
    if not jobs:
        return [], set()
    if not lv:
        return [f"{e.tag} {e.get('_name')} {e.get('uid')} is no longer linked to {ctl.name}: only LabVIEW can do that, write without --no-check" for e, ctl, _ in jobs], set()
    got = lv.link(draft, [(int(e.get("uid")), ctl, kind) for e, ctl, kind in jobs])
    return [f"{e.tag} {e.get('_name')} {e.get('uid')} is NOT linked to {ctl.name}: {code} {source.splitlines()[0]}"
            for (e, ctl, _), (failed, code, source) in zip(jobs, got) if failed], {e.get("uid") for e, _, _ in jobs}


def _settle(lv, r):
    """LabVIEW makes each call of a malleable VI (.vim) anew when it loads a diagram that was rebuilt, and gives it a
    uid of its own: the file and LabVIEW then know the call by different numbers, so lv layout finds no such object and
    LabVIEW's next save changes the text. Here LabVIEW saves the draft once, and the calls get the uids of the text
    back, in the heap and in the link table that names them. The draft stays as it was when that does not come out as
    the same code."""
    saved = r.trial()
    try:
        lv.arrange(saved, [])
        a, b = (list(lvtext.parse(lvfile.read(f)).iter()) for f in (r.draft, saved))
        back = {y.get("uid"): x.get("uid") for x, y in zip(a, b) if x.get("uid") != y.get("uid")}
        if len(a) != len(b) or not back or not all((u or "").isdigit() for pair in back.items() for u in pair):
            return
        with opened(saved) as f:
            objects = [e for e in f.diagram.iter() if e.get("uid")]
            if {e.get("uid") for e in objects} & set(back.values()):
                return
            for e in objects:
                e.set("uid", back.get(e.get("uid"), e.get("uid")))
            for link in f.main.iterfind(".//LIbd//Offset"):
                if u := back.get(str(int(link.text, 16))):
                    link.text = f"0x{int(u):04X}"
            f.save()
        if _code(saved) == _code(r.draft) and not lv.errors(saved):
            r.take(saved)
    except (Fail, ValueError, OSError):                       # the draft is good as it is, only its uids are not LabVIEW's
        if os.environ.get("LV_DEBUG"):
            import traceback
            traceback.print_exc()


LOST = r"- (?!<|Event )|~ .*: (input .*|type|ctl|mode|concat) .* -> "    # lines of lvmerge.changes: the file lacks something


def _lost(wanted: Full, draft: Path, relinked=()):
    """Objects and wires of the text that the file does not have."""
    import lvmerge
    if re.search(r'\buid="[^"]*[^0-9"]', wanted):  # named by the author: the file has numbers, nothing to compare by
        return []
    said = [c.split(" ", 1)[1] for c in lvmerge.changes(wanted, lvfile.read(draft))
            if re.match(LOST, c)
            and not any(re.search(rf'(Control|Indicator|Constant)( "[^"]*")? {u}\b', c) for u in relinked)]
    return [f"NOT in the file: {c}" for c in said[:10]] + ([f"... and {len(said) - 10} more"] if len(said) > 10 else [])


def _is_global(vi):
    with opened(vi) as f:
        el = f.main.find("LVSR/Section/Instrument")
    return el is not None and el.get("Type") == "Global"


def _tidy(lv, r, sized):
    """Lay out a new VI: the diagram with LabVIEW's Clean Up Diagram, which knows nothing of comments, so those that end up
    on top of something move, and the front panel in columns, in a window of its size unless the text has one. The draft
    stays as it was if LabVIEW changed more than the layout."""
    tidy = r.trial()
    try:
        s = lvlayout.scene(tidy)
        lv.arrange(tidy, [("clean", {})] + [("move", {"uid": int(e.get("uid")), "to": [0, 0]}) for e in lvlayout.controls(s)])
        s, at = lv.layout(tidy, s)
        moves = lvlayout.free_comments(lvlayout.rooms(lvdiagram.Heap.of(tidy), s, at), s, at)
        spots, (width, height) = lvlayout.panel(s, at)
        if moves or spots:
            lv.arrange(tidy, [("move", {"uid": int(u), "to": [*to]}) for u, to in (moves | spots).items()])
        if spots and not sized:
            lv.panel_window(tidy, min(max(width, 320), 1400), min(max(height, 200), 800))
        if _code(tidy) == _code(r.draft) and not lv.errors(tidy):
            r.take(tidy)
    except Fail:                                              # the layout is a nicety, the code is not
        if os.environ.get("LV_DEBUG"):
            import traceback
            traceback.print_exc()


def _overlaps(lv, vi, old=None):
    """Notes on what lies on top of what on the diagram, without what did so in `old` already."""
    def look(f):
        s, at = lv.layout(f)
        return lvlayout.overlaps(lvlayout.rooms(lvdiagram.Heap.of(f), s, at), at)
    got = look(vi)
    if got and old:
        was = look(old)
        new = {k: x for k, x in got.items() if k not in was and k[::-1] not in was}
        gone = [k[1] for k in was if k not in got and k[::-1] not in got]
        got = {}
        for k, x in new.items():
            if k[1] in gone:                                  # the same overlap: a rebuilt wire can get another name
                gone.remove(k[1])
            else:
                got[k] = x
    said = list(got.values())
    return said[:10] + ([f"... and {len(said) - 10} more overlaps"] if len(said) > 10 else [])


def _outside(vi, old=None):
    """Notes on what the border of its structure cuts off: (what was not so in `old`, what `old` hid already). The second
    is told too, because a picture then shows a wire that leads to nothing and looks like the edit's fault."""
    look = lambda f: lvlayout.outside(lvdiagram.Heap.of(f), lvlayout.scene(f))
    got = look(vi)
    was = look(old) if got and old else {}
    worse = [x for u, (x, hidden) in got.items() if u not in was or hidden and not was[u][1]]
    return worse, [f"{x}. It was so before this edit" for u, (x, hidden) in got.items() if hidden and x not in worse]


def _code(vi: Path) -> str:
    """The VI as text without the name of the file."""
    return lvtext.to_compact(lvfile.read(vi), vi).partition(">")[2]
