"""Show code that does not exist yet: a proposed version of a VI, drawn by LabVIEW beside the one that is there. The VI
itself is only read. Everything is built in copies next to it, so that it finds its subVIs, and these are gone at the end.

A subVI that is still to be written is a <Placeholder>:

    <Placeholder _name="Check Freshness.vi" uid="13" icon="Take Map Packet.vi">
     <In _name="stamp" type="double" in="11"/>
     <Out _name="fresh?" type="bool"/>
    </Placeholder>

It becomes a call of an empty VI with this connector pane. The icon is that of the VI it names, one of the project or of
LabVIEW, and without `icon` the name itself. A dashed edge says that it is not there yet.

A <Change> says what one part of the proposal is for. The page shows the objects it names from close by:

    <Change title="Skip old poses" uids="13,20">A pose that is 200 ms old pulls the robot back.</Change>
"""
import contextlib
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import lvedit
import lvfile
import lvmerge
import lvpage
import lvproject
import lvsee
import lvskip
import lvtext
from lvfile import Fail, beside, drop
from lvsession import Session
from lvtext import Compact, Full

if TYPE_CHECKING:
    from PIL import Image                                     # slow to load

# conIdx of the 16-terminal pane that a new VI gets, from the first terminal on: the side, then the top or bottom edge
IN, OUT = (0, 5, 7, 9, 1, 2, 3), (4, 6, 8, 10, 14, 13, 12)
WHOLE = 1400, 800                                             # a diagram up to this size is shown whole, in px
RENUMBERED = re.compile(r" (\d+) is #(\d+) on the diagram$")   # a note of lv write
ERROR = {"error in": 11, "error out": 15}


class Mock(NamedTuple):
    after: Path                                               # the picture of the proposal
    before: Path | None                                       # the same piece of the VI as it is, None when it is new
    page: Path | None                                         # both on a page with a switch between them
    notes: list[str]


class Reason(NamedTuple):
    """A <Change>."""
    title: str
    why: str
    uids: list[str]


class Ready(NamedTuple):
    """A text that lv can write."""
    text: Compact
    names: dict[str, str]                                     # name of a file of ours -> the name the user gave it
    stands: list[lvpage.Stand]
    reasons: list[Reason]


def mock(text: Compact, vi: Path, to: Path) -> Mock:
    """Picture the VI `vi` as `text` says it should be, in `to`. When there is such a VI already both pictures show the
    same piece of the diagram, pixel for pixel, with red boxes around what goes or changes and green ones around what is
    new, and an .html beside them shows both. Raises Fail when LabVIEW does not accept the proposal."""
    trial = beside(vi, "mock")
    to.parent.mkdir(parents=True, exist_ok=True)
    with Session() as lv, _ready(text, vi) as ready:
        try:
            if vi.exists():
                shutil.copyfile(vi, trial)
            try:
                said, notes = lvedit.write(lv, ready.text, trial)
                # LabVIEW numbers new objects as they come. That is for us alone, the file goes away
                moved = {m[1]: m[2] for n in notes if (m := RENUMBERED.search(n))}
                notes = [n for n in notes if not RENUMBERED.search(n)]
                if "STILL BROKEN" in said:
                    notes.append("LabVIEW calls the VI broken, with and without the proposal: lv check lists why")
                if vi.exists():
                    made = _pair(lv, vi, trial, ready, moved, to)
                else:
                    lvsee.photo(lv, trial, [], []).im.save(to)
                    made = Mock(to, None, None, [])
                return made._replace(notes=[_said(n, ready.names) for n in notes + made.notes])
            except Fail as e:
                raise Fail(_said(str(e), ready.names)) from None
        finally:
            lv.release()
            drop(trial)


def _said(text: str, names: dict[str, str]) -> str:
    """A message with the names that the user knows."""
    for ours, theirs in names.items():
        text = text.replace(ours, theirs)
    return text


# ---- before and after ------------------------------------------------------------------------------------------------

def _pair(lv: Session, vi: Path, trial: Path, ready: Ready, moved: dict[str, str], after: Path) -> Mock:
    """`moved`: {uid in the text: uid in `trial`} where they differ."""
    old, new = lvfile.read(vi), lvfile.read(trial)
    asked = lvtext.from_compact(ready.text, trial)
    fresh = _changed(old, new, {moved.get(u, u) for u in lvmerge.changed(old, asked)[0]})
    stale = _changed(new, old, set(lvmerge.changed(asked, old)[0]))
    if not fresh and not stale:
        raise Fail("the diagram of the proposal is the same as the one that is there: nothing to show")
    known = set(re.findall(r'\buid="(\d+)"', old + ready.text))
    for r in ready.reasons:
        if lost := [u for u in r.uids if u not in known]:
            raise Fail(f'<Change title="{r.title}">: no element {lost[0]} in the text or in the VI')
    # both pictures show the same frames of each structure, those that the changes are in
    then = lvsee.photo(lv, vi, _homes(new, old, fresh) + _homes(old, old, stale), stale, lvsee.RED)
    now = lvsee.photo(lv, trial, _homes(new, new, fresh) + _homes(old, new, stale), fresh, lvsee.GREEN)
    notes = [n for n in dict.fromkeys(now.notes + then.notes) if not n.startswith("not in this picture")]
    if len(notes) < len(set(now.notes + then.notes)):
        notes.append("the proposal changes more than one frame of a structure and a picture shows only one of them. "
                     "Mock the changes of each frame on their own")

    whole = _union([(p.top, p.left, p.top + p.im.height, p.left + p.im.width) for p in (then, now)])
    if whole[3] - whole[1] > WHOLE[0] or whole[2] - whole[0] > WHOLE[1]:
        boxes = [b for b in (then.around(stale), now.around(fresh)) if b]
        if not boxes:
            raise Fail("nothing that the proposal changes can be shown in a picture")
        whole = _union(boxes)
    before = after.with_name(f"{after.stem}.before.png")
    then.cut(whole).save(before)
    now.cut(whole).save(after)

    changes = []
    for r in ready.reasons:
        near = [b for b in (then.around(r.uids), now.around([moved.get(u, u) for u in r.uids])) if b]
        if not near:
            notes.append(f'<Change title="{r.title}"> is not on the page: name the uid of an object that is new or different')
            continue
        b = _union(near)
        top, left = max(b[0], whole[0]) - whole[0], max(b[1], whole[1]) - whole[1]
        bottom, right = min(b[2], whole[2]) - whole[0], min(b[3], whole[3]) - whole[1]
        changes.append(lvpage.Change(r.title, r.why, (top, left, bottom, right)))
    page = after.with_suffix(".html")
    size = whole[3] - whole[1], whole[2] - whole[0]
    page.write_text(lvpage.page(vi.name, before, after, size, changes, ready.stands), encoding="utf8")
    return Mock(after, before, page, notes)


def _union(boxes: list[lvsee.Box]) -> lvsee.Box:
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


def _changed(old: Full, new: Full, asked: set[str]) -> list[str]:
    """The uids in `new` to draw a box around: what is new or different there. A rebuild of the diagram changes a little
    on objects that nobody touched, so what is only different counts when it is one of `asked`. One box says enough about a new structure
    and all that is in it, and none is needed around a loop because one of its tunnels is new."""
    uids, _ = lvmerge.changed(old, new)
    doc, had = lvmerge.Doc(new), lvmerge.Doc(old)
    lvmerge.align(doc, had)
    added = {u for u in uids if u not in had.el}

    def inside_new(u: str) -> bool:
        while (up := doc.up.get(u)) is not None:
            if (u := up.get("uid")) in added:
                return True
        return False
    told = [u for u in uids if (u in added or u in asked or lvmerge.moving(doc.el[u])) and not inside_new(u)]
    objects = [u for u in told if doc.el[u].tag not in ("Tunnel", "ShiftReg", "Left", "Right", *lvmerge.FRAME)]
    return objects or told


def _homes(there: Full, here: Full, uids: list[str]) -> list[str]:
    """The structures and frames of `here` in which the objects `uids` of `there` lie: their nearest ones that both have."""
    theirs, ours = lvmerge.Doc(there), lvmerge.Doc(here)
    now = lvmerge.align(theirs, ours)                         # the uid that both have now -> the one it has in `here`
    own = {u: now.get(u, u) for u in ours.el}
    homes = []
    for u in uids:
        while (up := theirs.up.get(u)) is not None and (u := up.get("uid")) not in ours.el:
            pass
        if u in own and u != "root" and up is not None:
            homes.append(own[u])
    return list(dict.fromkeys(homes))


# ---- placeholders ----------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def _ready(text: Compact, vi: Path) -> Iterator[Ready]:
    """Make a VI for each <Placeholder> and have the text call them. The files carry names of our own, so none can take
    the place of a VI of the user. They are gone at the end."""
    root = lvtext.parse(Full(text))
    root.set("_name", beside(vi, "mock").name)
    types = root.findall("Type")
    reasons = [Reason(e.get("title", ""), " ".join((e.text or "").split()), re.findall(r"\d+", e.get("uids", "")))
               for e in root.findall("Change")]
    if any(not r.title or not r.uids for r in reasons):
        raise Fail("a <Change> needs a title and the uids of what it changes")
    for e in root.findall("Change"):
        root.remove(e)
    made: dict[str, Path] = {}
    stands = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            for e in root.iter("Placeholder"):
                name = e.get("_name")
                if not name or not e.get("uid"):
                    raise Fail("a <Placeholder> needs a _name and a uid")
                if name not in made:                          # the same one twice: the first says what it looks like
                    file = beside(vi, f"new{len(made) + 1}")
                    made[name] = file
                    icon = Path(tmp, f"{len(made)}.png")
                    model = lvproject.named(e.attrib["icon"], vi.parent) if e.get("icon") else None
                    _dashed(_icon_of(model) if model else _name_tag(name)).save(icon)
                    stands.append(lvpage.Stand(name, icon.read_bytes(), model and model.name))
                    try:
                        lvfile.compose(lvtext.from_compact(_empty(name, file, e, types), file), file, icon=icon)
                    except Fail as why:
                        raise Fail(f"placeholder {name}: {why}") from None
                _call(e, made[name])
        yield Ready(Compact(ET.tostring(root, encoding="unicode")),
                    {beside(vi, "mock").name: vi.name, **{f.name: n for n, f in made.items()}}, stands, reasons)
    finally:
        for f in made.values():
            drop(f)


def _empty(name: str, file: Path, e: ET.Element, types: list[ET.Element]) -> Compact:
    """The text of a VI that has the terminals of this placeholder and does nothing."""
    vi = ET.Element("VI", _name=file.name, description=f"Stands for {name}, which is still to be written.")
    vi.extend(types)
    uid = 0
    for tag, kind, places in (("In", "Control", IN), ("Out", "Indicator", OUT)):
        free = iter(places)
        for t in e.findall(tag):
            if not t.get("_name") or not t.get("type"):
                raise Fail(f"placeholder {name}: each <{tag}> needs a _name and a type")
            at = ERROR.get(t.attrib["_name"]) or next(free, None)
            if at is None:
                raise Fail(f"placeholder {name}: more than {len(places)} <{tag}>. Bundle some in a cluster.")
            uid += 1
            kept = {k: v for k, v in t.attrib.items() if k in ("_name", "type", "ctl")}
            ET.SubElement(vi, kind, kept, uid=str(uid), conIdx=str(at))
    return Compact(ET.tostring(vi, encoding="unicode"))


def _call(e: ET.Element, file: Path) -> None:
    """Turn the placeholder into the call of its VI."""
    code = lambda s: s.replace(",", r"\2C").replace(":", r"\3A")
    e.set("inputs", ",".join(f"{code(t.attrib['_name'])}:{t.get('in', '')}" for t in e.findall("In")))
    e.set("outputs", ",".join(code(t.attrib["_name"]) for t in e.findall("Out")))
    e.set("target", file.name)
    e.tag = "Call"
    for k in ("_name", "icon"):
        e.attrib.pop(k, None)
    e[:] = []


# ---- icons -----------------------------------------------------------------------------------------------------------

def _icon_of(vi: Path) -> "Image.Image":
    """The icon of a VI."""
    from PIL import Image
    from pylabview.LVmisc import LABVIEW_COLOR_PALETTE_256
    have: dict[bytes, bytes] = {}
    for kind, data in lvskip.blocks(vi.read_bytes(), (b"ICON", b"icl8")):
        have.setdefault(kind, data)                           # those of the VIs inside it come later
    if len(dots := have.get(b"icl8", b"")) >= 1024:
        im = Image.frombytes("P", (32, 32), dots[:1024])
        im.putpalette(b"".join((c & 0xFFFFFF).to_bytes(3, "big") for c in LABVIEW_COLOR_PALETTE_256))
        return im.convert("RGB")
    if len(dots := have.get(b"ICON", b"")) >= 128:
        return Image.frombytes("1", (32, 32), bytes(~b & 0xFF for b in dots[:128])).convert("RGB")
    raise Fail(f"{vi.name} has no icon of its own")


def _dashed(icon: "Image.Image") -> "Image.Image":
    """The icon with a dashed orange edge: this VI is not there yet. A borrowed icon would else look like its owner."""
    from PIL import ImageDraw
    pen = ImageDraw.Draw(icon)
    for i in range(32):
        pen.point([(i, 0), (31 - i, 31), (0, 31 - i), (31, i)], (204, 102, 0) if i % 4 < 3 else (255, 255, 255))
    return icon


# capitals 3 wide and 5 high, a row for each digit: its bits are the dots
FONT = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", (
    "25755 65656 34443 65556 74647 74644 34553 55755 72227 11152 55655 44447 57755 57775 25552 65644 25563 65655 34216 72222 "
    "55557 55552 55775 55255 55222 71247 75557 26227 61247 61216 55711 74616 74757 71222 75757 75717").split(), strict=True))


def _name_tag(name: str) -> "Image.Image":
    """An icon with the name on it."""
    from PIL import Image, ImageDraw
    paper, ink = (255, 255, 204), (0, 51, 102)
    im = Image.new("RGB", (32, 32), paper)
    pen = ImageDraw.Draw(im)
    lines = _lines(re.sub(r"\.vim?$", "", name, flags=re.I))
    y = (33 - 6 * len(lines)) // 2
    for line in lines:
        x = (33 - 4 * len(line)) // 2
        for c in line:
            for dy, row in enumerate(FONT[c]):
                pen.point([(x + dx, y + dy) for dx in range(3) if int(row) >> (2 - dx) & 1], ink)
            x += 4
        y += 6
    return im


def _lines(name: str) -> list[str]:
    """The name on at most four lines of seven characters. A longer word loses its vowels from the end, then its end."""
    words = [w.upper() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)]
    lines: list[str] = []
    for w in words:
        while len(w) > 7 and (vowels := [i for i, c in enumerate(w) if i and c in "AEIOU"]):
            w = w[:vowels[-1]] + w[vowels[-1] + 1:]
        lines.append(w[:7])
    return lines[:4] or ["NEW"]
