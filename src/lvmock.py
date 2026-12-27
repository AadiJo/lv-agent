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
import io
import itertools
import os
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
from lvfile import Fail, drop, unused
from lvsession import Session
from lvtext import Compact, Full

if TYPE_CHECKING:
    from PIL import Image                                     # slow to load

# conIdx of the 16-terminal pane that a new VI gets, from the first terminal on: the side, then the top or bottom edge
IN, OUT = (0, 5, 7, 9, 1, 2, 3), (4, 6, 8, 10, 14, 13, 12)
WHOLE = 1400, 800                                             # a diagram up to this size is shown whole, in px
RENUMBERED = re.compile(r" (\S+) is #(\d+) on the diagram$")   # a note of lv write
ADDED = re.compile(r"\bcomment #(\d+) added")                 # what lv write did, in the order of the text
NUMBER = re.compile(r"[1-9][0-9]*")
ERROR = {"error in": 11, "error out": 15}
BORDER = ("Tunnel", "ShiftReg", "Left", "Right", *lvmerge.FRAME)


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
    names: dict[str, str]                                     # name of a file or uid of ours -> what the user calls it
    stands: list[lvpage.Stand]
    reasons: list[Reason]


def mock(text: Compact, vi: Path, to: Path) -> Mock:
    """Picture the VI `vi` as `text` says it should be, in `to`. When there is such a VI already both pictures show the
    same piece of the diagram, pixel for pixel, with red boxes around what goes or changes and green ones around what is
    new, and an .html beside them shows both. Raises Fail when LabVIEW does not accept the proposal."""
    _check(to, vi)
    to.parent.mkdir(parents=True, exist_ok=True)
    with Session() as lv, _ready(text, vi, trial := unused(vi, "mock")) as ready:
        try:
            # LabVIEW prints nothing of code that went into an empty VI: that proposal is built as a new one
            if vi.exists() and len(lvmerge.Doc(lvfile.read(vi)).el) > 1:
                shutil.copyfile(vi, trial)
            try:
                said, notes = lvedit.write(lv, ready.text, trial)
                # LabVIEW numbers new objects as they come. That is for us alone, the file goes away
                moved = {m[1]: m[2] for n in notes if (m := RENUMBERED.search(n))}
                notes = [n for n in notes if not RENUMBERED.search(n)]
                moved |= _comments(ready.text, trial, vi, ADDED.findall(said))
                if "STILL BROKEN" in said:
                    notes.append("LabVIEW calls the VI broken, with and without the proposal: lv check lists why")
                if vi.exists():
                    made = _pair(lv, vi, trial, ready, moved, to)
                else:
                    if not (im := lvsee.photo(lv, trial, [], []).im).width:
                        raise Fail("the diagram of the proposal is empty: nothing to show")
                    _save(im, to)
                    made = Mock(to, None, None, [])
                return made._replace(notes=[_said(n, ready.names) for n in notes + made.notes])
            except (Fail, ValueError) as e:                   # the latter is what is wrong with a wire of the text
                raise Fail(_said(str(e), ready.names)) from None
        finally:
            lv.release()
            drop(trial)


def _said(text: str, names: dict[str, str]) -> str:
    """A message with the names that the user knows."""
    for ours, theirs in names.items():
        text = re.sub(rf"(?<!\w){re.escape(ours)}(?!\w)", lambda _: theirs, text)
    return text


# ---- before and after ------------------------------------------------------------------------------------------------

def _pair(lv: Session, vi: Path, trial: Path, ready: Ready, moved: dict[str, str], after: Path) -> Mock:
    """`moved`: {uid in the text: uid in `trial`} where lv write says that they differ."""
    old, new, asked = lvfile.read(vi), lvfile.read(trial), lvtext.from_compact(ready.text, trial)
    text, was, drawn = lvmerge.Doc(asked), lvmerge.Doc(old), lvmerge.Doc(new)
    # comments go by their uids alone: two can have the same words, and lvmerge would take one for the other
    (asked, wanted), (old, had), (new, _) = map(lvedit.comments_of, (asked, old, new))
    noted = {u: n for e in wanted if (u := e.attrib["uid"]) and (n := moved.get(u, u)) in drawn.el}
    left = {e.attrib["uid"]: e for e in had}
    in_old, in_new, kept, back = _same(asked, old), _same(asked, new, moved), _same(old, new), _same(new, old)
    in_old |= {u: u for u in noted if u in left}
    in_new |= noted
    kept |= {u: n for u, n in noted.items() if u in left}
    back |= {n: u for u, n in noted.items() if u in left}
    says = lambda doc, u: (doc.el[u].get("comment"), doc.el[u].get("about"))
    where = lambda u: text.up[u].get("uid")
    alike = {u for u in noted if u in left and says(text, u) == says(was, u) and in_old.get(where(u), where(u)) == was.up[u].get("uid")}

    # what the text changes, objects before the borders of structures
    touched = [(u, text) for u in lvmerge.changed(old, asked)[0]] + [(u, was) for u in lvmerge.changed(asked, old)[0]]
    touched.sort(key=lambda t: t[1].el[t[0]].tag in BORDER)
    fresh = _changed(old, new, {in_new[u] for u, doc in touched if doc is text and u in in_new},
                     {n: drawn.up[n].get("uid") for u, n in noted.items() if u not in alike})
    stale = _changed(new, old, {u for u, doc in touched if doc is was}, {u: was.up[u].get("uid") for u in left if u not in alike})
    if not fresh and not stale:
        raise Fail("the diagram of the proposal is the same as the one that is there: nothing to show")
    for r in ready.reasons:
        if lost := [u for u in r.uids if u not in text.el and u not in was.el]:
            raise Fail(f'<Change title="{r.title}">: no element {lost[0]} in the text or in the VI')

    here = {u: u for u in was.el}
    names = lambda r, to, to_was: [n for u in r.uids if (n := to.get(u) or to_was.get(u))]
    about = [(r, names(r, in_old, here), names(r, in_new, kept)) for r in ready.reasons]
    # both pictures show the frames that the boxes of either are in, then those of what has no box
    seen = [*((u, drawn) for u in fresh), *((u, was) for u in stale), *touched]
    homes = lambda to, to_was, to_new: [h for u, doc in seen if (h := _home(doc, u, to if doc is text else to_was if doc is was else to_new))]
    then = lvsee.photo(lv, vi, homes(in_old, here, back) + [u for _, uids, _ in about for u in uids], stale, lvsee.RED)
    now = lvsee.photo(lv, trial, homes(in_new, kept, {u: u for u in drawn.el}) + [u for _, _, uids in about for u in uids], fresh, lvsee.GREEN)
    notes = [n for n in dict.fromkeys(now.notes + then.notes) if not n.startswith("not in this picture")]
    if len(notes) < len(set(now.notes + then.notes)):
        notes.append("the proposal changes more than one frame of a structure and a picture shows only one of them. "
                     "Mock the changes of each frame on their own, or tell the user what the other frames change")

    boxes = [(r, [b for b in (then.around(olds), now.around(news)) if b]) for r, olds, news in about]
    # the picture of an empty diagram has no size
    sizes = [(p.top, p.left, p.top + p.im.height, p.left + p.im.width) for p in (then, now) if p.im.width]
    if not sizes:
        raise Fail("nothing that the proposal changes can be shown in a picture")
    whole = _union(sizes)
    if whole[3] - whole[1] > WHOLE[0] or whole[2] - whole[0] > WHOLE[1]:
        near = [b for b in (then.around(stale), now.around(fresh), *(b for _, bs in boxes for b in bs)) if b]
        if not near:
            raise Fail("nothing that the proposal changes can be shown in a picture")
        whole = _union(near)
    before, page = _companions(after)
    _save(then.cut(whole), before)
    _save(now.cut(whole), after)

    changes = []
    for r, near in boxes:
        if not near:
            notes.append(f'<Change title="{r.title}"> is not on the page: what it names lies in a frame that the pictures do not show, or LabVIEW does not print it')
            continue
        b = _union(near)
        top, left = max(b[0], whole[0]) - whole[0], max(b[1], whole[1]) - whole[1]
        bottom, right = min(b[2], whole[2]) - whole[0], min(b[3], whole[3]) - whole[1]
        changes.append(lvpage.Change(r.title, r.why, (top, left, bottom, right)))
    size = whole[3] - whole[1], whole[2] - whole[0]
    _replace(page, lvpage.page(vi.name, before, after, size, changes, ready.stands).encode("utf8"))
    return Mock(after, before, page, notes)


def _union(boxes: list[lvsee.Box]) -> lvsee.Box:
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


def _comments(text: Compact, trial: Path, vi: Path, added: list[str]) -> dict[str, str]:
    """{uid of a new comment in the text: its uid in `trial`}. `added` are those that lv write put on the diagram as it
    lay, in the order of the text. A rebuild leaves a comment its uid."""
    there = {e.get("uid") for e in lvedit.comments_of(lvfile.read(vi))[1]} if vi.exists() else set()
    new = [u for e in lvedit.comments_of(lvtext.from_compact(text, trial))[1] if (u := e.attrib["uid"]) not in there]
    return dict(zip(new, added, strict=True)) if added else {}


def _same(of: Full, to: Full, moved: dict[str, str] | None = None) -> dict[str, str]:
    """{uid in `of`: the uid of the same object in `to`}, for all that both have. `moved` is what is known of it."""
    theirs, ours = lvmerge.Doc(to), lvmerge.Doc(of)
    now = {u: (moved or {}).get(u, u) for u in ours.el}
    ours.rename(now)
    both = {was: u for u, was in lvmerge.align(theirs, ours).items() if u in theirs.el}
    return {u: both[n] for u, n in now.items() if n in both}


def _changed(old: Full, new: Full, asked: set[str], comments: dict[str, str]) -> list[str]:
    """The uids in `new` to draw a box around: what is new or different there. A rebuild of the diagram changes a little
    on objects that nobody touched, so what is only different counts when it is one of `asked`. One box says enough about
    a new structure and all that is in it. A structure gets one for its border, a tunnel or a frame, when no other box
    tells why that is different: none for a tunnel that is new, or wired to an object that is. `comments`: {uid: what it lies
    in} of the comments that changed, which the texts are without."""
    uids, _ = lvmerge.changed(old, new)
    doc, had = lvmerge.Doc(new), lvmerge.Doc(old)
    lvmerge.align(doc, had)
    added = {u for u in uids if u not in had.el}

    def inside_new(u: str) -> bool:
        return (up := doc.up.get(u)) is not None and (up.get("uid") in added or inside_new(up.get("uid")))
    told = [u for u in uids if (u in added or u in asked) and not inside_new(u)]
    objects = {u for u in told if doc.el[u].tag not in BORDER}

    def explained(u: str) -> bool:
        ends = {wire.partition(".")[0] for d in (doc, had) for _, wire in lvmerge.reads(d.el[u])}
        return any(e in objects or e not in doc.el or e not in had.el for e in ends)
    boxed = [u for u in told if u in objects or u not in added and not explained(u)]
    return boxed + [u for u, at in comments.items() if at not in added and not inside_new(at)] or told


def _home(doc: lvmerge.Doc, uid: str, there: dict[str, str]) -> str | None:
    """The frame or structure that a picture of another version has to show for this element of `doc`: the nearest one
    around it which that version has, by its uid in `there`. A frame is its own. None at the top level."""
    e = doc.el[uid] if doc.el[uid].tag in lvmerge.FRAME else doc.up[uid]
    while e.tag != "VI":
        if e.get("uid") in there and (e.tag in lvmerge.FRAME or not lvmerge.moving(e)):
            return there[e.get("uid")]
        e = doc.up[e.get("uid")]
    return None


# ---- the files -------------------------------------------------------------------------------------------------------

def _companions(after: Path) -> tuple[Path, Path]:
    """The picture of the VI as it is and the page, which go beside the picture that the user named."""
    return after.with_name(f"{after.stem}.before.png"), after.with_suffix(".html")


def _check(to: Path, vi: Path) -> None:
    """Raise Fail when the pictures would take the place of a file that is not from here."""
    if to.suffix.lower() != ".png":
        raise Fail(f"{to.name}: the picture is a .png")
    for f in (to, *_companions(to)) if vi.exists() else (to,):
        if f.exists() and not (f.is_file() and _made_here(f.read_bytes()[:4096])):
            raise Fail(f"{f} is there and not from lv mock. Give the picture another name with -o. Its page and the picture of before go beside it")


def _made_here(start: bytes) -> bool:
    """Whether a file that starts like this is a page or a picture of ours. Its words may well speak of lv mock."""
    return start.startswith(lvpage.HEAD.encode()) or start.startswith(b"\x89PNG") and b"tEXtSoftware\0" + lvpage.MARK.encode() in start


def _save(im: "Image.Image", to: Path) -> None:
    from PIL.PngImagePlugin import PngInfo
    said, png = PngInfo(), io.BytesIO()
    said.add_text("Software", lvpage.MARK)
    im.save(png, "PNG", pnginfo=said)
    _replace(to, png.getvalue())


def _replace(to: Path, data: bytes) -> None:
    """Put a new file there. Writing into the old one would change every file that is linked to it."""
    with tempfile.NamedTemporaryFile(dir=to.parent, delete=False) as f:
        f.write(data)
    try:
        os.replace(f.name, to)
    except OSError:
        os.unlink(f.name)
        raise


# ---- placeholders ----------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def _ready(text: Compact, vi: Path, trial: Path) -> Iterator[Ready]:
    """Make a VI for each <Placeholder> and have the text, which is for the VI `trial`, call them. The files carry names
    of our own, so none can take the place of a VI of the user. They are gone at the end."""
    root = lvtext.parse(Full(text))
    root.set("_name", trial.name)
    types = root.findall("Type")
    reasons = [Reason(e.get("title", ""), " ".join((e.text or "").split()), re.findall(r"[^\s,#]+", e.get("uids", "")))
               for e in root.findall("Change")]
    if any(not r.title or not r.uids for r in reasons):
        raise Fail("a <Change> needs a title and the uids of what it changes")
    ours = _numbered(root, vi)
    for e in root.findall("Change"):
        root.remove(e)
    reasons = [r._replace(uids=[ours.get(u, u) for u in r.uids]) for r in reasons]
    icons: dict[str, str] = {}                                # name -> the VI whose icon it takes
    for e in root.iter("Placeholder"):
        if (icon := e.get("icon")) and icon != icons.setdefault(e.get("_name", ""), icon):
            raise Fail(f"placeholder {e.get('_name')} is there twice with different icons")
    made: dict[str, Path] = {}
    panes: dict[str, dict[tuple[str, str], str]] = {}         # name -> its terminals
    stands = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            for e in root.iter("Placeholder"):
                name = e.get("_name")
                if not name or not e.get("uid"):
                    raise Fail("a <Placeholder> needs a _name and a uid")
                pane = _pane(name, e, types)
                if pane != panes.setdefault(name, pane):
                    raise Fail(f"placeholder {name} is there twice with different terminals: one VI has one connector pane")
                if name not in made:
                    file = unused(vi, f"new{len(made) + 1}")
                    made[name] = file
                    look = Path(tmp, f"{len(made)}.png")
                    model = lvproject.named(icons[name], vi.parent) if name in icons else None
                    _dashed(_icon_of(model) if model else _name_tag(name)).save(look)
                    stands.append(lvpage.Stand(name, look.read_bytes(), model and model.name))
                    try:
                        lvfile.compose(lvtext.from_compact(_empty(name, file, e, types), file), file, icon=look)
                    except Fail as why:
                        raise Fail(f"placeholder {name}: {why}") from None
                _call(e, made[name])
        yield Ready(Compact(ET.tostring(root, encoding="unicode")),
                    {trial.name: vi.name, **{f.name: n for n, f in made.items()}, **{n: u for u, n in ours.items()}}, stands, reasons)
    finally:
        for f in made.values():
            drop(f)


def _numbered(root: ET.Element, vi: Path) -> dict[str, str]:
    """Give each new comment, and each element whose uid is a name, a number that neither the text nor the VI has: lv
    write would pick one itself, and it could be that of a comment that goes. None is a number that the text has
    anywhere, also in a <Change>: a wire from an object that is not there must not find one. Returns {uid in the text:
    the new one}."""
    old = lvmerge.Doc(lvfile.read(vi)).el if vi.exists() else {}
    comments = {u for u, e in old.items() if e.tag == "FreeLabel"}
    code = {u for e in root.iter() if e.tag != "FreeLabel" and (u := e.get("uid"))}
    # LabVIEW numbers on from the last one: some way past that, no message can mean both
    written = set(re.findall("[0-9]+", " ".join(v for e in root.iter() for v in e.attrib.values())))
    top = max((int(u) for u in {*old, *code} if NUMBER.fullmatch(u)), default=0)
    free = (n for n in map(str, itertools.count(top + 5000)) if n not in written)
    ours = {u: next(free) for u in sorted(code) if not NUMBER.fullmatch(u)}
    lvmerge.rename(root, [], ours)
    for e in root.iter():
        for k in ("in", "near", "below", "about"):            # these are of the short form, which rename does not know
            if e.get(k):
                u, dot, output = e.attrib[k].partition(".")
                e.set(k, ours.get(u, u) + dot + output)
    named = code | comments
    for e in root.iter("FreeLabel"):
        if (u := e.get("uid")) in comments:
            comments.remove(u)                                # a second one with this uid is new
            continue
        e.set("uid", n := next(free))
        if u and u not in named:
            ours.setdefault(u, n)
    return ours


def _pane(name: str, e: ET.Element, types: list[ET.Element]) -> dict[tuple[str, str], str]:
    """The terminals of a placeholder: {(side, name): type}."""
    long = {f"${t.get('id')}": (t.text or "").strip() for t in types}
    pane = {}
    for t in (t for t in e if t.tag in ("In", "Out")):
        if not t.get("_name") or not t.get("type"):
            raise Fail(f"placeholder {name}: each <{t.tag}> needs a _name and a type")
        pane[t.tag, t.attrib["_name"]] = long.get(t.attrib["type"], t.attrib["type"])
    return pane


def _empty(name: str, file: Path, e: ET.Element, types: list[ET.Element]) -> Compact:
    """The text of a VI that has the terminals of this placeholder and does nothing."""
    vi = ET.Element("VI", _name=file.name, description=f"Stands for {name}, which is still to be written.")
    vi.extend(types)
    uid = 0
    for tag, kind, places in (("In", "Control", IN), ("Out", "Indicator", OUT)):
        free = iter(places)
        for t in e.findall(tag):
            at = ERROR.get(t.attrib["_name"]) or next(free, None)
            if at is None:
                raise Fail(f"placeholder {name}: more than {len(places)} <{tag}>. Bundle some in a cluster.")
            uid += 1
            kept = {k: v for k, v in t.attrib.items() if k in ("_name", "type", "ctl")}
            if tag == "Out":
                kept["connection"] = "recommended"            # the proposal need not use every output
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
    words = [w.upper() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+", name)]
    lines: list[str] = []
    for w in words:
        while len(w) > 7 and (vowels := [i for i, c in enumerate(w) if i and c in "AEIOU"]):
            w = w[:vowels[-1]] + w[vowels[-1] + 1:]
        lines.append(w[:7])
    return lines[:4] or ["NEW"]
