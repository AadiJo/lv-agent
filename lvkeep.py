"""Keep the drawn layout of a VI when its diagram is rebuilt from text. No LabVIEW here.

The composer gives every object a place of its own. `Keep(old_vi)` is called once it has done so and puts back what the
old VI knows: nodes, constants, terminals, structures, tunnels and panel controls that are still in the text go where
they were, and nothing moves them: a structure keeps its size too. New objects go where the text says (near="UID",
below="UID"), else beside what they are wired to, at the nearest spot that is free. Only a structure with no free spot
for new code grows, to the right and down, and what is beside it stays. Wires whose two ends are old keep their corners.

The one thing that moves old objects is push="right" or push="down" on a new one: what lies past it on its diagram moves
on by the room the new code takes, as Ctrl+drag does, and a structure that grows for it pushes what is beside it.

What the text does not hold stays as it was too: the look of controls, constants and labels, typedefs, decorations, pictures, the
pages of a tab control, the icon, the window and the VI properties.

Rectangles are (top, left, bottom, right), as in the file, relative to the diagram that holds the object.
"""
import copy
import json
import os
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import lvfile  # first: it sets the path to the engine
from lvfile import Fail, opened
from lvtext import Full
import harvest_parts
import lvheap
import wire_route
import wire_tree

GAP = 24        # between a new object and its neighbours
EDGE = 12       # between an object and its structure's border

SOURCES = "Constant", "FixedConst", "Control"
DRAWN = "cosm", "multiCosm", "bigMultiCosm"                   # pictures, frames and lines


def rect(e, tag="bounds"):
    return lvheap.parse_bounds(e.findtext(tag))


def put(e, r, tag="bounds"):
    e.find(tag).text = lvheap.fmt_bounds(r)


def linked(e):
    """The typedef instances in an object."""
    return [x for x in e.iter() if x.get("class") == "typeDef" and len(x)]


def bare(tree):
    """A type without the typedefs in it, as the text has it."""
    while tree.get("Type") == "TypeDef":
        tree = tree.find("TypeDesc")
    out = ET.Element(tree.tag, {k: v for k, v in tree.attrib.items() if k != "Nested"})
    out.extend(bare(c) if c.tag == "TypeDesc" else copy.copy(c) for c in tree)
    return out


def hits(a, b, gap=0):
    return a[0] < b[2] + gap and b[0] < a[2] + gap and a[1] < b[3] + gap and b[1] < a[3] + gap


AUTO_GROW = 0x10000000                                        # in a structure's objFlags


class Heap:
    """Lookups in a block diagram heap that the old and the new VI both need."""

    def __init__(self, bd, absolute=()):
        self.bd = bd
        self.geo = wire_route.Geometry(bd, absolute)
        self.full = {}
        for e in bd.iter():
            if e.get("uid") and (e.get("uid") not in self.full or len(e) > len(self.full[e.get("uid")])):
                self.full[e.get("uid")] = e
        self.home = {}                                        # uid -> (its diagram, where that starts, in whole-diagram pixels)
        self._homes(bd, None, (0, 0), (0, 0))

    @classmethod
    def of(cls, vi):
        with opened(vi) as f:
            return cls(f.diagram)

    def _homes(self, e, diag, at, inner):
        """`at` is where diag starts, `inner` where a diagram inside e would. (An sRN has that too, but a case frame
        not on show keeps old numbers.)"""
        if e.get("class") == "diag":
            diag, at = e, inner
        elif e.find("bounds") is not None and (e.find("diagramList") is not None or e.find("sequenceList") is not None):
            r = rect(e)
            inner = inner[0] + r[0], inner[1] + r[1]
        for c in e:
            if self.full.get(c.get("uid")) is c:
                self.home[c.get("uid")] = (diag, at)
            self._homes(c, diag, at, inner)

    def dco(self, term):
        d = self.full[term].find("dco") if term in self.full else None
        if d is not None and d.find("termBounds") is None:
            d = self.full.get(d.get("uid"))
        return d if d is not None and d.find("termBounds") is not None else None

    def fixed(self, s):
        """The terminals a structure has once or twice: (class, is output) -> dco."""
        own = [t.find("dco") for t in s.find("termList")] if s.find("termList") is not None else []
        own += [s.find("loopIndexDCO"), s.find("loopTestDCO")]
        out = {}
        for d in own:
            d = self.full.get(d.get("uid")) if d is not None else None
            if d is not None and d.find("termBounds") is not None and d.get("class") in (
                    "lMax", "lCnt", "lTst", "caseSel", "parForWorkers", "eventTimeOut", "eventDynDCO"):
                out[d.get("class"), int(d.findtext("objFlags") or 0) & 1] = d
        return out


def compose(text: Full, vi: Path, old: Path, wishes=None, relayout=False) -> tuple[str, list[str]]:
    """Build the VI like lvfile.compose, laid out like the VI `old`, with the new objects where `wishes` say (see Keep).
    When the old layout cannot be kept, the whole diagram is laid out anew only with `relayout`: that moves everything
    someone drew."""
    try:
        return lvfile.compose(text, vi, Keep(old, wishes))
    except Exception as e:
        if "UNSUPPORTED" in str(e):
            raise
        if os.environ.get("LV_DEBUG"):
            import traceback
            traceback.print_exc()
        why = e
    made = lvfile.compose(text, vi)                       # this fails when it is the text that is wrong
    if relayout:
        return made
    vi.unlink()
    raise Fail(f"cannot keep the layout of the old diagram ({type(why).__name__}: {str(why).strip()[:300]}), nothing written.\n"
               "  lv write --relayout lays the whole diagram out anew: everything on it moves.")


class Keep:
    def __init__(self, vi, wishes=None):
        """`wishes` says where new objects go: {uid: ("near", "below" or None, uid of the object to go by or None,
        "right", "down" or None: the way it pushes what is there)}."""
        self.wishes = wishes or {}
        import vi2aixml
        with opened(vi) as f:
            r = f.reader()
            root = r.read()
            vi2aixml.set_typedef_ctls(root, r.b.main, str(vi))
            self.shift, self.pages = {}, {}
            self.controls = self.cut(r.b)
            self.links = {(tag, int(o.text, 0)): p for tag in ("FPHP", "BDHP") for p in r.b.main.iterfind(f".//{tag}/TDCC")
                          for o in p.iter("Offset")}
            self.ctls = {self.target(p): (p, r.b.tree(r.b.flat_of_consolidated(int(p.find("TypeDesc").get("TypeID")))))
                         for p in r.b.main.iter("VICC")}
            self.typedefs = []                                # (object in the new VI, its old link), see link()
            self.decorations = self.drawn(r.b)
            full = {e.get("uid"): e for e in r.b.bd.iter("SL__arrayElement") if len(e)}
            self.arrows = {u: (self.part(r.b, a), a.find("attachedObject").get("uid")) for u, e in full.items()
                           if e.get("class") == "label" and e.find("attachment") is not None
                           and (a := full.get(e.find("attachment").get("uid"))) is not None and a.find("attachedObject") is not None}
            self.pictures = {}                                # uid of a diagram -> what is drawn on it, uid -> picture
            for d in r.b.bd.iter():
                for p in d.find("zPlaneList") or () if d.get("class") == "diag" else ():
                    if p.get("class") in DRAWN and p.find("partID") is None:
                        self.pictures.setdefault(d.get("uid"), {})[p.get("uid")] = self.part(r.b, p)
            calls = [n for n in r.b.bd.iter("SL__arrayElement") if n.get("class") == "polyIUse" and n.find("connectorTM") is not None]
            self.calls = {n.get("uid"): r.b.heap_type_tree(int(lvheap.TYPEID_RE.fullmatch(n.findtext("connectorTM")).group(1))) for n in calls}
            self.selectors = {n.get("uid"): (self.part(r.b, n.find("instanceSelector")), harvest_parts.resolve_types(r.b, n.find("instanceSelector")))
                              for n in calls if n.find("instanceSelector") is not None}
            self.polys = {self.target(p): (p, r.b.tree(r.b.flat_of_consolidated(int(p.find("TypeDesc").get("TypeID")))))
                          for p in r.b.main.iter("VIPV")}
            self.files = {s: (f.folder / s.get("File")).read_bytes() for s in r.b.main.iter("Section") if s.get("File")
                          and (f.folder / s.get("File")).is_file()}
        self.main = r.b.main
        self.fp = r.b.fp
        self.taken = set()                                    # ids of the new VI's controls that are the old one's own
        self.heap = Heap(r.b.bd)
        self.up = {e: p for p in r.b.bd.iter() for e in p}
        self.text = {e.get("uid"): e for e in root.iter() if e.get("uid")}
        self.owner = {t: o[0].get("uid") for t, o in r.term_owner.items() if isinstance(o, tuple)}
        self.terminal = {u: t for t, u in self.owner.items() if self.heap.full.get(t) is not None and self.heap.full[t].get("class") == "fPTerm"}
        self.kept = self.new = 0
        self.led, self.grew = {}, []                          # see beside() and structure()
        self.asked, self.pushed, self.pushes, self.moved = 0, set(), [], 0   # see push() and shove()
        self.gaps = {}                                        # uid of an old diagram -> the pushes on it: [(k, line, by)]

    # ---- the old VI ----------------------------------------------------------------------------------------------

    def cut(self, b):
        """Every control on the panel and constant on the diagram in the form of the composer's parts: uid -> (heap, its
        types)."""
        out = {}
        for p in [*b.fp.iter("SL__arrayElement"), *b.bd.iter("SL__arrayElement")]:
            if p.get("class") == "fPDCO" and p.find(".//*[@class='tabControl']") is not None:
                p = self.emptied(p)
            ddo = p.find("ddo") if p.get("class") == "fPDCO" else p.find("dco/ddo") if p.find("dco/ConstValue") is not None \
                or p.find("dco[@class='bDConstDCO']") is not None else None
            if ddo is None or any(e.get("class") in ("xControl", "udClassDDO") for e in p.iter()) \
                    or ddo.get("class") == "typeDef" and p.find(".//*[@class='tabControl']") is not None:
                continue                                      # the composer builds these, with their links
            own = {e.get("uid") for e in p.iter() if e.get("class") or len(e) or e.text}
            if any(e.get("uid") and e.get("uid") not in own for e in p.iter()):
                continue                                      # it names an object elsewhere on the panel
            out[ddo.get("uid")] = Keep.part(b, p), harvest_parts.resolve_types(b, p)
        return out

    def emptied(self, tab):
        """A copy of a tab control without the controls on its pages. `self.pages` gets, for each page, what it shows
        front to back: the uid of a control, None for a decoration, which stays in the copy."""
        tab = copy.deepcopy(tab)
        pages = self.pages[tab.find("ddo").get("uid")] = []
        for z in tab.iterfind("ddo/pageList/*/zPlaneList"):
            flat = []

            def walk(objects, y, x):
                for p in objects:
                    if p.get("class") == "grouper" and p.find(".//*[@class='stdSubPanel']") is None:
                        walk([q for q in p.find("partsList") if q.find("partID") is None], y + rect(p)[0], x + rect(p)[1])
                        continue
                    u = p.find("ddo").get("uid") if p.get("class") == "fPDCO" else None
                    if y or x:
                        if u:
                            self.shift[u] = y, x
                        else:
                            t, l, h, w = rect(p)
                            put(p, (t + y, l + x, h + y, w + x))
                    flat.append((u, p))
            walk(z, 0, 0)
            z[:] = [p for u, p in flat if not u]
            pages.append([u for u, _ in flat])
        return tab

    @staticmethod
    def part(b, p):
        """A copy of object p with the pictures and texts that it names in other sections of the file."""
        heap = copy.deepcopy(p)
        for k, got in (("_images", harvest_parts.dsim_images(b, harvest_parts.image_ids(p))),
                       ("_piccs", harvest_parts.picc_sections(b, harvest_parts.picc_ids(p))),
                       ("_strs", harvest_parts.str_sections(b, harvest_parts.variant_ids(p)))):
            if got:
                heap.set(k, json.dumps(got))
        return heap

    def drawn(self, b):
        """What is on the panel, front to back: [(control's uid or None, the decoration or None)]. `self.shift` gets the
        controls in a group, which count their place from the group's corner."""
        out = []

        def walk(objects, y, x):
            for p in objects:
                if p.get("class") == "fPDCO":
                    u = p.find("ddo").get("uid")
                    out.append((u, None))
                    if y or x:
                        self.shift[u] = y, x
                elif p.get("class") == "grouper":
                    if p.find(".//*[@class='stdSubPanel']") is None:
                        t, l = rect(p)[:2]
                        walk(p.find("partsList"), y + t, x + l)
                elif p.get("class") in (*DRAWN, "label") and p.find("partID") is None:
                    d = self.part(b, p)
                    t, l, h, w = rect(d)
                    put(d, (t + y, l + x, h + y, w + x))
                    out.append((None, d))
        pane = b.fp.find("root/paneHierarchy")
        if pane is not None and pane.find("zPlaneList") is not None:
            walk(pane.find("zPlaneList"), 0, 0)
        return out

    # what the composer sets on any control: all else in its text must be as it was
    SET = {"_name", "value", "description", "conIdx", "connection", "visible", "disabled", "caption", "captionVisible",
           "format", "inputs", "outputs", "uid_parent", "_id"}

    def control(self, c, el, tree):
        """The old VI's own control or constant for text element el, None when its type or style changed."""
        import aixml2vi
        was, part = self.text.get(el.get("uid")), self.controls.get(el.get("uid"))
        look = lambda e: {k: v for k, v in e.attrib.items() if k not in self.SET}
        if part is None or was is None or was.tag != el.tag or look(was) != look(el):
            return None
        types, ddo, name = copy.deepcopy(part[1]), next(part[0].iter("ddo")), tree.get("Label") or ""
        shape = aixml2vi.type_sig(bare(tree))
        if aixml2vi.type_sig(bare(types[0])) != shape:
            return None
        links = [("FPHP" if el.tag != "Constant" else "BDHP", int(e.get("uid"))) for e in linked(part[0])]
        if any(k not in self.links for k in links):
            return None
        kind = next(p for p in ddo.find("partsList") if p.findtext("partID") == "8010") if ddo.get("class") == "typeDef" else ddo
        if el.tag == "Constant" and was.get("value") != el.get("value") and kind.get("class") not in ("stdColorNum", "stdRing", "stdBool"):
            return None                                       # its box was as wide as the old value
        heap = self.own(c, part)
        self.typedefs += zip(linked(heap), (self.links[k] for k in links))
        for i, t in enumerate(types):
            if not any(e.get("Type") == "TypeDef" for e in t.iter()):
                types[i] = tree if aixml2vi.type_sig(t) == shape else t
            elif name and aixml2vi.typedef_inner(t).get("Label") == was.get("_name") and aixml2vi.type_sig(bare(t)) == shape:
                aixml2vi.typedef_inner(t).set("Label", name)
        lvheap.set_typeids(heap, [c.heap_tid(t) for t in types])
        if was.get("_name") != el.get("_name"):
            c._set_label(next(heap.iter("ddo")), name)
        self.taken.add(el.get("uid"))
        return heap

    def fixed(self, c, el):
        """The old VI's own palette constant (pi, a tab) for text element el, as the composer's parts are."""
        was, part = self.text.get(el.get("uid")), self.controls.get(el.get("uid"))
        if part is None or was is None or (was.tag, was.get("_name")) != (el.tag, el.get("_name")):
            return None
        return self.own(c, part), part[1], "the VI itself"

    def own(self, c, part):
        """A copy of an old object for the new VI, its fonts looked up in that VI's table."""
        heap = copy.deepcopy(part[0])
        old, new = self.main.find("FTAB/Section"), c.main.find("FTAB/Section")
        if old is not None and new is not None:
            lead, at = int(old.get("Prop3") or 0), int(new.get("Prop3") or 0)
            look = lambda f: (f.attrib, f.findtext("Name"))
            for e in heap.iter("fontid"):
                font, have = old.findall("Font")[lead + int(e.text)], new.findall("Font")[at:]
                n = next((i for i, f in enumerate(have) if look(f) == look(font)), len(have))
                if n == len(have):
                    new.append(copy.deepcopy(font))
                e.text = str(n)
        for e in heap.iter("*"):                              # the inside of a cluster constant goes by the place on the diagram
            was = self.heap.full.get(e.get("uid")) if e.get("class") == "stdClust" else None
            if was is not None and was.get("class") == "stdClust" and (at := c.cluster_frame(was, self.up)):
                e.set(c.CLUSTER_ORIGIN, "%d,%d" % at)
            was = self.heap.full.get(e.get("uid")) if e.get("class") == "indArr" else None
            pair = [was.findtext(k) for k in ("nRC", "oRC")] if was is not None and was.get("class") == "indArr" else [None]
            if all(pair) and (at := c.array_frame(was, self.up, None)[0]):   # and so do the elements an array shows
                (t, l), (h, w) = at, lvheap.size_of(was)
                pair = [int(n) for p in pair for n in p.strip("() ").split(",")]
                e.set(c.OWN_PAIR, ",".join(str(n + o) for n, o in zip(pair, (l + w // 2, t + h // 2) * 2)))
        return c.instantiate("", part=(heap, part[1], ""))[0]

    def old_rect(self, uid):
        e = self.heap.full.get(self.terminal.get(uid, uid))
        return rect(e) if uid in self.text and e is not None and e.find("bounds") is not None else None

    def old_place(self, uid):
        """An object's old rectangle in pixels of the whole diagram."""
        r = self.old_rect(uid)
        if r is None:
            return None
        y, x = self.heap.home[self.terminal.get(uid, uid)][1]
        return r[0] + y, r[1] + x, r[2] + y, r[3] + x

    # ---- the new one ---------------------------------------------------------------------------------------------

    def __call__(self, c, nets):
        """c is the composer, right after its own layout."""
        self.c = c
        self.now = Heap(c.bd, [h.get("uid") for h, _ in getattr(c, "fb_pairs", [])])
        self.nets = [(n["src"], n["sinks"]) for n in nets.values() if n["sinks"]]
        self.inner = {}                                       # uid of a structure -> its diagrams
        for s, d, _ in c.loops:
            self.inner[s.get("uid")] = [d]
        for s, ds, _ in getattr(c, "cases", []):
            self.inner[s.get("uid")] = ds
        self.pairs = {}                                       # uid of an In Place structure -> its pairs on the border
        for p in getattr(c, "inplaces", []):
            self.inner[p["node"].get("uid")] = [p["diag"]]
            self.pairs[p["node"].get("uid")] = p["pairs"]
        self.frames = {s.get("uid"): fs for s, fs, _ in getattr(c, "seqs", [])}
        self.done = set()
        self.same = {}                                        # uid of an old comment, picture or wire -> its uid in the new VI
        self.diagram(c.root, (0, 0))
        self.tunnels()
        self.labels()
        self.panel()
        for tag in ("pBounds", "dBounds", "origin"):          # where the diagram's window is, how big, how far scrolled
            a, b = self.heap.bd.find(tag), c.bd.find(tag)     # (and LabVIEW prints nothing at all with an arrow far outside it)
            if a is not None and b is not None:
                b.text = a.text
        if n := sum(u not in self.same for ps in self.pictures.values() for u in ps):
            c.report.append(f"{n} pictures or lines on the diagram left off, with the code around them")
        if self.grew:
            c.report.append(f"no free spot for the new code in {', '.join('#' + u for u in self.grew)}: it grew to the right or down, "
                            "and what is beside it did not move")
            c.report[-1] += '. push="right" or push="down" on the new code moves it'
        far = {}
        for way, by in self.pushes:
            far.setdefault(way, set()).add(by)
        ways = " and ".join(f"{way} {'up to ' if len(by) > 1 else ''}{max(by)} px" for way, by in far.items())
        pushed = f"{self.moved} pushed{' ' + ways if ways else ''}, " if self.moved else ""
        c.report.append(f"layout: {self.kept} objects where they were, {pushed}{self.new} new")

    def diagram(self, d, origin, fits=None):
        """Place what diagram d holds. `origin` is where d starts in the old VI, None when it is all new. `fits` is how
        far down and right new objects may reach before the structure of d has to grow.
        Returns the size its structure needs, as (bottom, right)."""
        at, new, old_ones, grown = {}, [], set(), []
        for obj, el in d.placed:
            u = el.get("uid")
            old = self.old_place(u)
            if old and el.tag not in ("Control", "Indicator", "Constant"):
                self.same_size(obj)
            if old and el.tag == "FreeLabel" and el.get("comment") == self.text[u].get("comment"):
                self.same_text(obj, self.heap.full[u])
            if old and el.tag == "FreeLabel":
                self.same[u] = obj.get("uid")
            h, w = lvheap.size_of(obj)
            asked = self.asked
            if obj.get("uid") in self.frames:
                h, w, old = self.sequence(obj, old)
            if obj.get("uid") in self.inner:
                h, w, old = self.structure(obj, el, old)
            if old is None or origin is None:
                new.append((obj, el, h, w))
                continue
            t, l, b, r = old[0] - origin[0], old[1] - origin[1], old[2] - origin[0], old[3] - origin[1]
            if self.asked > asked and (h > b - t or w > r - l):
                grown.append((id(obj), b - t, r - l))
            if el.tag in SOURCES and r - l != w:
                l = r - w                                     # a wire leaves on the right
            if el.tag in ("Control", "Indicator") or el.tag == "Constant" and abs(b - t - h) < 5:
                t += (b - t - h) // 2                         # an icon became a compact terminal
            at[id(obj)] = [obj, el, t, l, h, w]               # an old object that is bigger now grows over what is beside it
            old_ones.add(id(obj))
        box = lambda i: (at[i][2], at[i][3], at[i][2] + at[i][4], at[i][3] + at[i][5])
        pictures = self.hang(d)                               # code may lie on them, so they are in nothing's way

        if not at and new:                                    # nothing old in here: the composer's own places will do
            self.new += len(new)
            for obj, el, h, w in new:
                t, l = rect(obj)[:2]
                self.move(obj, el, t, l, h, w)
            return self.needs([(*rect(o)[:2], h, w) for o, _, h, w in new])

        # what the text gives a place goes first: what is wired to it follows it
        new.sort(key=lambda n: (n[1].get("uid") not in self.wishes, n[1].tag == "FreeLabel", n[1].tag == "Constant", rect(n[0])[1]))
        for i, h0, w0 in grown:                               # a structure that grew for a push inside it pushes on
            _, _, t, l, h, w = at[i]
            self.shove(d, at, pictures, 3, l + w0, l + w, (t, t + h), True)
            self.shove(d, at, pictures, 2, t + h0, t + h, (l, l + w), True)
        for one in [n for n in new if (self.wishes.get(n[1].get("uid")) or (0, 0, 0))[2]]:
            if one in new:                                    # not placed with another one's group
                self.push(d, one, new, at, box, pictures)
        for obj, el, h, w in new:
            self.beside(d, obj, el, h, w, at, box, fits)
        for p, _, t, l, h, w in pictures.values():
            put(p, (t, l, t + h, l + w))
        for i, (obj, el, t, l, h, w) in at.items():
            self.move(obj, el, t, l, h, w)
            if i in old_ones:
                self.caption(obj, el)
                self.kept += i not in self.pushed
                self.moved += i in self.pushed
            else:
                self.new += 1
        return self.needs([a[2:] for a in at.values()])

    def was_on(self, d):
        """The old diagram of d: the one that most of what d holds was on. None when all of it is new."""
        was = [self.heap.home[k][0] for _, el in d.placed if el.get("uid") in self.text
               and (k := self.terminal.get(el.get("uid"), el.get("uid"))) in self.heap.home]
        return max(was, key=was.count) if was else None

    def hang(self, d):
        """Put the old pictures back on diagram d, and these and the old comments behind and in front of what they were:
        a coloured comment often lies under the code. Returns the pictures as diagram() has its objects."""
        was = self.was_on(d)
        if was is None:
            return {}
        old = self.pictures.get(was.get("uid"), {})
        if any(u in self.same for u in old):                  # they went to another diagram already
            old = {}
        here = {u: o for o, el in d.placed for u in (self.terminal.get(el.get("uid")), el.get("uid"))}
        notes = {el.get("uid") for _, el in d.placed if el.tag == "FreeLabel"}
        out, after = {}, None
        for u in [p.get("uid") for p in was.find("zPlaneList")][::-1]:     # front to back, so from the back
            o = here.get(u)
            if u in old:
                o = self.own(self.c, (old[u], []))
                self.same[u] = o.get("uid")
                out[id(o)] = [o, None, *rect(o)[:2], *lvheap.size_of(o)]
            elif o is None or o not in list(d.z):
                continue
            elif u in notes:
                d.z.remove(o)
            else:
                after = o
                continue
            d.z.insert(len(d.z) if after is None else list(d.z).index(after), o)
            after = o
        return out

    def tie(self):
        """Draw the arrow of each comment to what it is about again, where that is still there."""
        home = {o.get("uid"): (d.find("zPlaneList"), o) for d in self.c.bd.iter() if d.get("class") == "diag"
                for o in d.find("zPlaneList") or () if o.get("class") == "label"}
        for u, (arrow, to) in self.arrows.items():
            z, lab = home.get(self.same.get(u), (None, None))
            if lab is None:
                continue
            was, now = self.heap.full.get(to), self.now.full.get(to)
            to = self.same.get(to) or (to if now is not None and was.get("class") == now.get("class") else None)
            if to is None:
                self.c.report.append(f"the arrow of comment {u} left off")
                continue
            new = self.own(self.c, (arrow, []))
            new.find("attachedObject").set("uid", to)
            z.insert(0, new)
            ET.SubElement(lab, "attachment", {"uid": new.get("uid")})

    @staticmethod
    def needs(places):
        return (max((t + h for t, _, h, _ in places), default=0), max((l + w for _, l, _, w in places), default=0))

    def term_at(self, key):
        """The point where a wire meets a terminal, in its diagram: (y, x)."""
        g = self.now.geo.rect(self.c.ends[key][0]) if key in self.c.ends else None
        return self.c.hotpoints.of(*g) if g else None

    def ties(self, d, obj, el, at):
        """What a new object is wired to on diagram d: [(the object at the other end, None while that has no place, it
        is the source, the level it asks for)], and the function that finds the placed object which holds a uid."""
        held = {a[1].get("uid"): i for i, a in at.items()}

        def holder(u):
            while u is not None and u not in held:
                up = self.c._by_uid.get(u)
                u = up.get("uid_parent") if up is not None else None
            return held.get(u)

        def mine(e):
            u = e.get("uid")
            while u is not None and u != el.get("uid"):
                up = self.c._by_uid.get(u)
                u = up.get("uid_parent") if up is not None else None
            return u is not None

        top, left = rect(obj)[:2]
        ties = []                                             # (the object at the other end, it is the source, the level it asks for)
        for src, sinks in self.nets:
            ends = [src, *sinks]
            if any(k not in self.c.ends or self.c.ends[k][1] is not d for _, k in ends):
                continue
            own = next((k for e, k in ends if mine(e)), None)
            if own is None:
                continue
            for e, k in (sinks if mine(src[0]) else [src]):   # the other ends of a wire that feeds it are not its business
                if mine(e):
                    continue
                i = holder(e.get("uid"))
                a, b = self.term_at(own), self.level_of(k, i, at)
                ties.append((i, (e, k) == src, b - (a[0] - top) if a and b is not None else None))
        return ties, holder

    def pushing(self, d, obj, el, at, box):
        """Where a new object with push= goes, and the line from which it pushes: (2 for down or 3 for right, the line,
        y, x). It goes by the object that its near= or below= names, else by what it is wired to: under that with
        "down"; with "right" at the right of it, or in the place of an object that it feeds. None when it has neither."""
        _, near, way = self.wishes[el.get("uid")]
        ties, holder = self.ties(d, obj, el, at)
        to = holder(near) if near else None
        fed, feeds = ([i for i, source, _ in ties if i is not None and source is side] for side in (True, False))
        by = [to] if to is not None else fed + feeds if way == "down" else fed or feeds
        if not by:
            return None
        if way == "down":
            line = max(box(i)[2] for i in by)
            return 2, line, line + GAP, min(box(i)[1] for i in by)
        level = next((y for i, _, y in ties if i in by and y is not None), box(by[0])[0])
        if all(i in feeds and i not in fed for i in by):
            line = min(box(i)[1] for i in by)
            return 3, line, level, line
        line = max(box(i)[3] for i in by)
        return 3, line, level, line + GAP

    def shove(self, d, at, pictures, k, line, edge, span, close=False):
        """Push down (k is 2) or right (3), as Ctrl+drag does: all on the diagram that begins at or past `line` moves
        on, by what it takes to get those in the rows or columns `span` clear of `edge`: 24 px clear, or with `close`
        (beside a structure that grew) the gap they had, 12 px at most. wires() stretches the old wires over the gap."""
        j = 5 - k
        movers = [a for a in (*at.values(), *pictures.values()) if a[k] >= line]
        first = min((a[k] for a in movers if a[j] < span[1] + GAP and span[0] < a[j] + a[j + 2] + GAP), default=None)
        by = 0 if first is None else max(edge + (min(EDGE, first - line) if close else GAP) - first, 0)
        for a in movers if by else ():
            a[k] += by
            self.pushed.add(id(a[0]))
        if by:
            self.pushes.append(("down" if k == 2 else "right", by))
            if (was := self.was_on(d)) is not None:
                self.gaps.setdefault(was.get("uid"), []).append((k, line, by))
        self.asked += 1

    def push(self, d, one, new, at, box, pictures):
        """Make room for a new object with push= and the new objects that follow it, and place them. A trial with
        all that is past its line far away shows how much room they take."""
        obj, el, h, w = one
        wish = self.wishes[el.get("uid")]
        spot = self.pushing(d, obj, el, at, box)
        if spot is None:
            self.c.report.append(f'push="{wish[2]}" on #{el.get("uid")} left off: it has no near= and no wire to code that was there')
            return
        k, line = spot[:2]
        j = 5 - k
        away = {i: [*a[:k], a[k] + 30000 * (a[k] >= line), *a[k + 1:]] for i, a in at.items()}
        there = lambda i: (away[i][2], away[i][3], away[i][2] + away[i][4], away[i][3] + away[i][5])
        led = dict(self.led)
        order = [one] + [n for n in new if n is not one]
        for n in order:
            self.beside(d, *n, away, there, None, spot if n is one else None)
        group = [n for n in order if self.led.get(id(n[0])) == wish]
        self.led = led
        took = [a for n in group if line <= (a := away[id(n[0])])[k] < 15000]
        if not took:                                          # no spot past the line: it goes where any new object does
            return
        self.shove(d, at, pictures, k, line, max(a[k] + a[k + 2] for a in took),
                   (min(a[j] for a in took), max(a[j] + a[j + 2] for a in took)))
        for n in group:
            self.beside(d, *n, at, box, None, spot if n is one else None)
            new.remove(n)

    def beside(self, d, obj, el, h, w, at, box, fits, spot=None):
        """Find a place for a new object, and move nothing for it. It wants to be where its near= or below= says (near:
        under or above that object before beside it, where its wires run), else right of what feeds it or left of what
        it feeds, level with the wire. A new object wired to one that the text
        gave a place goes beside that one, so one near= or below= places a whole group. From there it takes the nearest
        spot that is free, inside `fits` when there is one. `spot` is what pushing() gave for it."""
        ties, holder = self.ties(d, obj, el, at)
        top = rect(obj)[0]
        wish = self.wishes.get(el.get("uid"))
        to = holder(wish[1]) if wish and wish[1] and not spot else None
        if not spot and (lead := [t for t in ties if t[0] in self.led and (not wish or self.led[t[0]] == wish)]):
            ties, to = lead, None
            self.led[id(obj)] = self.led[lead[0][0]]
        fed, feeds = ([i for i, source, _ in ties if i is not None and source is side] for side in (True, False))
        level = next((y for _, _, y in ties if y is not None), None)
        first = min((a[3] for a in at.values()), default=EDGE)
        under = max((box(i)[2] for i in at), default=top) + GAP
        far = lambda p: abs(p[0] - y) + abs(p[1] - x)
        if spot:
            self.led[id(obj)] = wish
            k, line, y, x = spot
            far = lambda p: abs(p[0] - y) + abs(p[1] - x) + (p[k - 2] < line) * 32768
        elif to is not None:
            self.led[id(obj)] = wish
            t, l, b, r = box(to)
            if wish[0] == "below":
                y, x = b + GAP, l
                far = lambda p: abs(p[0] - y) + abs(p[1] - x) + (p[0] < b) * 32768
            else:
                y, x = b + 8, l

                def far(p):                                   # the gap to the object, then how far out of line with it.
                    dy, dx = max(t - p[0] - h, p[0] - b, 0), max(l - p[1] - w, p[1] - r, 0)   # Its wires run in its own rows,
                    return dy + dx + (abs(p[1] - l) if dx == 0 else abs(p[0] - t)) / 2 + (dy == 0) * GAP   # so under or above it first
        elif fed:
            y, x = level, max(box(i)[3] for i in fed) + GAP
        elif feeds:
            y, x = level, min(box(i)[1] for i in feeds) - GAP - w
        else:                                                 # with room at its left for a new source that comes after it
            y, x = under, max(first, EDGE) + (GAP + 40) * any(i is None and source for i, source, _ in ties)
        y = under if y is None else y
        floor = EDGE if d is not self.c.root else -32768
        others = [box(i) for i in at]
        ys = sorted({y, *(v for q in others for v in (q[2] + 8, q[0] - 8 - h))}, key=lambda v: abs(v - y))[:40]
        xs = sorted({x, l if to is not None else x, *(v for q in others for v in (q[3] + GAP, q[1] - GAP - w))}, key=lambda v: abs(v - x))[:40]
        inside = lambda p: not fits or p[0] + h <= fits[0] and p[1] + w <= fits[1]
        spots = sorted(((a, b) for a in ys for b in xs if a >= floor and b >= floor), key=lambda p: (not inside(p), far(p)))
        y, x = next((p for p in spots if not any(hits((p[0], p[1], p[0] + h, p[1] + w), q, 6) for q in others)),
                    (under, max(first, EDGE)))
        at[id(obj)] = [obj, el, y, x, h, w]

    def level_of(self, key, i, at):
        p = self.term_at(key)
        if p is None or i is None:
            return p[0] if p else None
        return p[0] - rect(at[i][0])[0] + at[i][2]            # its object is not at its final place yet

    def same_text(self, lab, was):
        """A comment the text did not change is the old one: its size, fonts, colours and alignment."""
        new = self.own(self.c, (was, []))
        for e in new.findall("attachment"):                   # an arrow to a node, whose other end is in the diagram
            new.remove(e)
        lab[:] = new[:]

    def same_size(self, n):
        """A node with the terminals it had gets the size it had: a formula's box, the width of a Bundle By Name."""
        was = self.heap.full.get(n.get("uid"))
        if n.get("uid") in self.inner or n.get("uid") in self.frames or was is None or was.get("class") != n.get("class"):
            return
        side = lambda h, e: sorted(((h.dco(t.get("uid")), int(h.full[t.get("uid")].findtext("dco/objFlags") or 0) & 1)
                                    for t in e.find("termList") or ()), key=lambda x: x[1])   # inputs and outputs can be mixed in the list
        a, b = side(self.heap, was), side(self.now, n)
        if [(x is None, o) for x, o in a] != [(x is None, o) for x, o in b] or not a:
            return
        (t, l), (h, w), (h0, w0) = rect(n)[:2], lvheap.size_of(was), lvheap.size_of(n)
        put(n, (t, l, t + h, l + w))
        if n.find("contRect") is not None:
            q = rect(n, "contRect")
            put(n, (q[0], q[1], q[2] + h - h0, q[3] + w - w0), "contRect")
        for k in ("lineNumbers/view", "formula/view"):        # the margins of a formula's text
            if was.find(k) is not None and n.find(k) is not None:
                n.find(k).text = was.findtext(k)
        for (x, _), (y, _) in zip(a, b):
            if x is not None:
                put(y, rect(x, "termBounds"), "termBounds")

    def sequence(self, s, old):
        """Lay out a flat sequence, frame by frame. Returns its height, width and old rectangle."""
        was, fs = self.heap.full.get(s.get("uid")), self.frames[s.get("uid")]
        before = list(was.find("sequenceList")) if old and was is not None and was.find("sequenceList") is not None else []
        if not before or len(before) != len(fs) or len(fs) > 1 and [b.find("diagramList")[0].get("uid") for b in before] != [e.get("uid") for _, _, e in fs]:
            return (*lvheap.size_of(s), old)                  # other frames: the composer's places in it, at the old spot
        size = []
        for (f, d, _), b in zip(fs, before):
            q = rect(b)
            self.restore(f, b)
            (low, tall), (far, wide) = self.room(b, 2), self.room(b, 3)
            bottom, right = self.diagram(d, (old[0] + q[0], old[1] + q[1]), (low, far))
            size.append((tall(bottom), wide(right)))
        tall, grown = max(h for h, _ in size), 0
        for (f, d, _), b, (_, w) in zip(fs, before, size):
            q = rect(b)
            put(f, (q[0], q[1] + grown, q[2], q[3] + grown))
            self.resize(f, tall, w)
            inside = rect(f)
            put(f, inside)
            if f.find("contRect") is not None:
                put(f, (10, inside[1] + 6, tall - 10, inside[3] - 6), "contRect")
            t, l = rect(s)[:2]
            put(d.srn, (-t, -(l + inside[1]), -t, -(l + inside[1])))
            grown += w - (q[3] - q[1])
        return tall, max(rect(f)[3] for f, _, _ in fs), old

    def edge(self, out, ins):
        """Whether the old VI takes a value out of a flat sequence's frame by its top or bottom edge, and into the next
        frame the same way: then the composer does not lead it through the frames to the right."""
        return all(t.get("uid") in self.text and (d := self.heap.dco(t.get("uid"))) is not None and d.get("class") == "seqTun"
                   for t in (out, *ins))

    def showing(self, s, was, ds):
        """The frame that the old structure shows is on show."""
        frames, k = was.find("diagramList"), int(was.findtext("dIdx") or 0)
        uid = frames[k].get("uid") if frames is not None and k < len(frames) else None
        k = next((i for i, d in enumerate(ds) if d.owner.get("uid") == uid), None)
        if k is None or len(ds) < 2:
            return
        e = s.find("dIdx")
        if e is None:
            e = ET.Element("dIdx")
            s.insert(list(s).index(s.find("diagramList")), e)
        e.text = str(k)
        ours, theirs = s.find("selString"), was.find("selString")
        if ours is not None and theirs is not None:             # LabVIEW writes the name again, but not its width
            put(ours, rect(theirs))
            ours.find("textRec/text").text = theirs.findtext("textRec/text")

    def structure(self, s, el, old):
        """Lay out a structure's inside. Returns its height, width and old rectangle."""
        was = self.heap.full.get(el.get("uid"))
        ds = self.inner[s.get("uid")]
        same = old is not None and was is not None and was.get("class") == s.get("class")
        if same:
            h, w = old[2] - old[0], old[3] - old[1]
            self.restore(s, was)
            self.showing(s, was, ds)
            origin = old[:2]
        else:
            places = [p for d in ds for _, e in d.placed if (p := self.old_place(e.get("uid")))]
            h, w = lvheap.size_of(s)
            origin = (min(p[0] for p in places) - 30, min(p[1] for p in places) - 30) if places else None
            if places:                                        # put around old code: it stays where it was
                h = w = 0
                old = (*origin, *origin)
        (low, tall), (far, wide) = (self.room(was, 2), self.room(was, 3)) if same else ((None, None), (None, None))
        asked = self.asked
        sizes = [self.diagram(d, origin, (low, far) if same else None) for d in ds]
        bottom, right = max(b for b, _ in sizes), max(r for _, r in sizes)
        if same:
            h2, w2 = tall(bottom), wide(right)
            if (h2, w2) != (h, w) and self.asked == asked:
                self.grew.append(el.get("uid"))
        else:
            h2, w2 = max(h, bottom + EDGE, self.border(s)), max(w, right + EDGE, 60)
        self.resize(s, h2, w2)
        return h2, w2, old

    def border(self, s):
        """The height a new structure's terminals need."""
        low = [rect(d, "termBounds")[2] for d in self.dcos(s)] + [rect(n)[2] for p in self.pairs.get(s.get("uid"), ()) for n in p]
        return max(low, default=0) + EDGE

    def room(self, s, k):
        """For the height (2) or width (3) of an old structure: (how far its contents may reach before it has to grow,
        the size for contents that reach `need`). It keeps its size while new code fits in it, and also when its old
        code stuck out of it already and nothing reaches further. One that grows gets the margin it was drawn with,
        12 px at most."""
        ds = list(s.find("diagramList"))
        reach = max((rect(self.heap.full[u])[k] for u, (d, _) in self.heap.home.items() if d in ds
                     and self.heap.full[u].find("bounds") is not None and self.heap.full[u].get("class") != "sRN"), default=0)
        size = lvheap.size_of(s)[k - 2]
        margin = min(EDGE, max(size - reach, 0))
        limit = max(reach, size - margin)
        return limit, lambda need: size if need <= limit else need + margin

    def restore(self, s, was):
        """A structure's own box and terminals as they were, and whether it grows by itself: with Auto Grow on, LabVIEW
        makes a structure bigger when it loads one whose code sticks out, and pushes away what is beside it."""
        put(s, rect(was))
        ours, theirs = s.find("objFlags"), was.find("objFlags")
        if ours is not None and theirs is not None:
            ours.text = str(int(ours.text) & ~AUTO_GROW | int(theirs.text) & AUTO_GROW)
        if was.find("contRect") is not None and s.find("contRect") is not None:
            put(s, rect(was, "contRect"), "contRect")
        old = self.heap.fixed(was)
        for k, d in self.now.fixed(s).items():
            if k in old:
                put(d, rect(old[k], "termBounds"), "termBounds")
                self.done.add(d.get("uid"))
        fed = lambda e: (e.get("uid_parent"), e.get("inputs"))
        there = {fed(e): u for u, e in self.text.items() if e.tag == "Tunnel" and e.get("inputs")}
        gone = {(e.get("uid_parent"), e.get("_id")): u for u, e in self.text.items() if e.tag == "Tunnel" and u not in self.c._by_uid}
        for uid, e in self.c._by_uid.items():
            if e.tag not in ("Tunnel", "Left", "ShiftReg"):
                continue
            # a tunnel's uid changes when it is rebuilt: an old text's tunnel is known by what feeds it, then by its _id
            uid = uid if uid in self.text else there.get(fed(e)) or gone.get((e.get("uid_parent"), e.get("_id")))
            o = self.heap.dco(uid) if uid else None
            o = o if o is not None else self.heap.full.get(uid)
            key = next((k for k in self.tunnel_keys(e) if k in self.c.ends), None)
            d = self.now.dco(self.c.ends[key][0]) if key else None
            if d is None or o is None or o.find("termBounds") is None or d.get("uid") in self.done or d not in self.dcos(s):
                continue
            put(d, rect(o, "termBounds"), "termBounds")
            self.done.add(d.get("uid"))
        for pair in self.pairs.get(s.get("uid"), ()):
            there = [self.heap.full.get(n.get("uid")) for n in pair]
            if all(o is not None and o.get("class") == n.get("class") for o, n in zip(there, pair)):
                for o, n in zip(there, pair):
                    self.same_size(n)
                    (h, w), q, left = lvheap.size_of(n), rect(o), n is pair[0]
                    put(n, (q[0], q[1] if left else q[3] - w, q[0] + h, q[1] + w if left else q[3]))
                    self.done.add(n.get("uid"))

    def tunnel_keys(self, e):
        if e.tag == "ShiftReg":                               # its uid is the right one's
            return [(r.get("uid"), k) for r in e if r.tag == "Right" for k in ("out", "in")]
        return [(e.get("uid"), k) for k in ("in", "out")]

    def dcos(self, s):
        """A structure's tunnels. Those of an In Place pair are listed there too, but go with their own node."""
        paired = {id(self.now.dco(t.get("uid"))) for p in self.pairs.get(s.get("uid"), ()) for n in p for t in n.find("termList") or ()}
        return [d for t in s.find("termList") if (d := self.now.dco(t.get("uid"))) is not None and id(d) not in paired]

    def resize(self, s, h, w):
        """Give a structure a size. What sits on its right or bottom border stays there."""
        t, l, b, r = rect(s)
        dh, dw = h - (b - t), w - (r - l)
        put(s, (t, l, t + h, l + w))
        if s.find("contRect") is not None:
            a = rect(s, "contRect")
            put(s, (a[0], a[1], a[2] + dh, a[3] + dw), "contRect")
        if (label := s.find("selString")) is not None:          # the name of the case, in the middle as LabVIEW has it
            a = rect(label)
            x = max((w - a[3] + a[1]) // 2 - 6, 0)
            put(label, (a[0], x, a[2], x + a[3] - a[1]))
        fixed = {id(d) for (k, _), d in self.now.fixed(s).items() if k == "lTst"}
        for d in {id(d): d for d in (*self.dcos(s), *self.now.fixed(s).values())}.values():
            q = rect(d, "termBounds")
            x = dw if q[3] >= r - l - 1 and q[1] > 0 or id(d) in fixed else 0
            y = dh if q[2] >= b - t - 1 and q[0] > 0 or id(d) in fixed or d.get("class") == "lCnt" else 0
            put(d, (q[0] + y, q[1] + x, q[2] + y, q[3] + x), "termBounds")
        for _, n in self.pairs.get(s.get("uid"), ()):
            q = rect(n)
            put(n, (q[0], q[1] + dw, q[2], q[3] + dw))

    def move(self, obj, el, top, left, h, w):
        """Put an object at its final place, a structure with everything tied to its corner."""
        import aixml2vi
        if obj.get("uid") in self.inner:
            t, l = rect(obj)[:2]
            put(obj, (top, left, top + h, left + w))
            if obj.find("contRect") is not None:
                a = rect(obj, "contRect")
                put(obj, (a[0] + top - t, a[1] + left - l, a[2] + top - t, a[3] + left - l), "contRect")
            for d in self.inner[obj.get("uid")]:
                if d.srn.find("bounds") is not None:
                    put(d.srn, (-top, -left, -top, -left))
            return
        t, l = rect(obj)[:2]
        aixml2vi.place_obj(obj, top, left)
        if obj.get("class") == "flatSequence":
            put(obj, (top, left, top + h, left + w))
            for f in obj.find("sequenceList"):
                srn = f.find("diagramList")[0].find("nodeList/SL__arrayElement[@class='sRN']")
                q = rect(srn)
                put(srn, (q[0] + t - top, q[1] + l - left, q[2] + t - top, q[3] + l - left))

    def caption(self, obj, el):
        """The label of a node, structure or terminal: its place, shown or hidden, its colours."""
        u = el.get("uid")
        was = self.heap.full.get(self.terminal.get(u, u))
        lab = was.find("label") if was is not None else None
        if lab is None or lab.find("bounds") is None or self.text[u].get("_name") != el.get("_name"):
            return
        new, now = self.own(self.c, (lab, [])), obj.find("label")
        q, (h0, w0), (h, w) = rect(lab), lvheap.size_of(was), lvheap.size_of(obj)
        y, x = (h - h0) * (q[0] >= h0), (w - w0) * (q[1] >= w0)     # below or right of an object of another size
        put(new, (q[0] + y, q[1] + x, q[2] + y, q[3] + x))
        if now is not None:
            obj[list(obj).index(now)] = new
        else:
            after = [e.tag for e in was][list(was).index(lab) + 1:]
            obj.insert(next((i for i, e in enumerate(obj) if e.tag in after), len(obj)), new)

    def tunnels(self):
        """New tunnels: level with the wire that reaches them, clear of the others on that border."""
        for s in [self.now.full[u] for u in self.inner] + [f for fs in self.frames.values() for f, _, _ in fs if len(fs) == 1]:
            mine = self.dcos(s)
            nodes = self.pairs.get(s.get("uid"), ())
            h = lvheap.size_of(s)[0]
            labels = [self.label(d) for d in self.inside(s)]
            top = max([8] + [lvheap.size_of(lab)[0] + EDGE for lab in labels if lab is not None])
            for d in mine:
                if d.get("uid") in self.done or d.get("class") in ("lMax", "lpTunConditionDCO"):
                    continue
                t, l, b, r = rect(d, "termBounds")
                y = self.far_end(s, d)
                y = t if y is None else y - (b - t) // 2
                busy = [rect(o, "termBounds") for o in mine if o is not d and (o.get("uid") in self.done or o.get("class") == "lMax")]
                busy += [rect(o, "termBounds") for o in self.now.fixed(s).values() if o is not d] + [rect(n) for p in nodes for n in p]
                free = [k for k in range(top, max(h - (b - t) - 8, top + 1)) if not any(hits((k, l, k + b - t, r), o) for o in busy)]
                y = min(free, key=lambda k: abs(k - y), default=t)
                put(d, (y, l, y + b - t, r), "termBounds")
                self.done.add(d.get("uid"))
            for tdco, cdco in getattr(self.c, "cond_tunnels", []):
                if tdco in mine:
                    _, l, b, r = rect(tdco, "termBounds")
                    put(cdco, (b, l, b + 9, r), "termBounds")

    @staticmethod
    def label(d):
        """A diagram's own label, the strip at its top."""
        return next((z for z in d.z if z.get("class") == "label" and z.findtext("partID") == "8024"), None)

    def labels(self):
        """Subdiagram labels fill the top of their structure."""
        owners = [(self.now.full[u], d) for u, ds in self.inner.items() for d in ds] + [f[:2] for fs in self.frames.values() for f in fs]
        for s, d in owners:
            lab = self.label(d)
            if lab is not None:
                was = self.heap.full.get(s.get("uid"))
                for o in was.iter("SL__arrayElement") if was is not None else ():
                    if o.get("class") == "label" and o.findtext("partID") == "8024" and o.findtext("textRec/text") == lab.findtext("textRec/text"):
                        self.same_text(lab, o)
                        break
                (t, l), c = rect(s)[:2], rect(s, "contRect")
                top = c[0] - t if s.get("class") != "sequenceFrame" else c[0]
                left = c[1] - l
                put(lab, (top, left, top + lvheap.size_of(lab)[0], left + c[3] - c[1]))

    def far_end(self, s, d):
        """The height, inside structure s, of what is wired to its tunnel."""
        top = rect(s)[0]
        for src, sinks in self.nets:
            ends = [k for _, k in (src, *sinks)]
            at = [k for k in ends if self.now.dco(self.c.ends[k][0]) is d]
            for k in ends if at else ():
                if k not in at and (p := self.term_at(k)):
                    return p[0] - (0 if self.c.ends[k][1] in self.inside(s) else top)
        return None

    def inside(self, s):
        return self.inner.get(s.get("uid")) or [d for fs in self.frames.values() for f, d, _ in fs if f is s]

    def panel(self):
        import aixml2vi
        old = {e.get("uid"): rect(e)[:2] for e in self.fp.iter("ddo") if e.get("uid") and e.find("bounds") is not None}
        old |= {u: (old[u][0] + y, old[u][1] + x) for u, (y, x) in self.shift.items()}
        self.spots = old
        paged = {u: t for t, pages in self.pages.items() for page in pages for u in page if u}
        for u, tab in paged.items():                          # a tab control that is gone: its controls are like new ones
            if tab not in self.c._by_uid:
                old.pop(u, None)
            elif tab not in self.taken:
                raise aixml2vi.Unsupported("a tab control whose pages changed in the text, that is itself a typedef or that "
                                           "holds a subpanel cannot be rebuilt. Make this change in LabVIEW.")

        def place(ddo, y, x):
            aixml2vi.place_obj(ddo, y, x)
            if ddo.get("uid") not in self.taken:
                aixml2vi.settle_element(ddo)
        new, busy, shown = [], [], lambda p: int(p.findtext("objFlags") or 0) & 1
        for p in self.c.fp.iter("SL__arrayElement"):
            ddo = p.find("ddo") if p.get("class") == "fPDCO" else None
            if ddo is None or ddo.find("bounds") is None:
                continue
            was = old.get(ddo.get("uid"))
            if was is None:
                new.append((ddo, shown(p)))
                continue
            place(ddo, *was)
            if ddo.get("uid") not in paged:
                busy.append((*rect(ddo), shown(p)))
        if not busy:
            return
        for _, d in self.decorations:                         # a text or a picture, not a frame around controls
            if d is not None and not any(hits(rect(d), b) for b in busy):
                busy.append((*rect(d), None))
        for ddo, out in reversed(new):                        # under the other controls, or the other indicators
            h, w = lvheap.size_of(ddo)
            left = min([b[1] for b in busy if b[4] == out] or [b[1] for b in busy])
            top = max(b[2] for b in busy if b[1] < left + w and left < b[3]) + GAP
            place(ddo, top, left)
            busy.append((top, left, top + h, left + w, out))
        for tag in ("pBounds", "dBounds", "origin"):
            a, b = self.fp.find(tag), self.c.fp.find(tag)
            if a is not None and b is not None:
                b.text = a.text

    def decorate(self):
        """What the text does not hold of the panel: its decorations and free labels, what is in front of what, the
        colours of the pane."""
        import aixml2vi
        for p in self.c.fp.iter("ddo"):                       # scales count from the panel's corner: they stay with their control
            u = p.get("uid")
            if u in self.taken and p.get("_donor_bounds") and self.spots.get(u) == rect(p)[:2]:
                del p.attrib["_donor_bounds"]
                aixml2vi.shift_scale_ends(p, *(-k for k in self.shift.get(u, (0, 0))))
        ours, theirs = (fp.find("root/paneHierarchy") for fp in (self.c.fp, self.fp))
        z = ours.find("zPlaneList")
        flat = {p.find("ddo").get("uid"): p for p in z if p.find("ddo") is not None}
        for tab, pages in self.pages.items():                 # the controls go back on their pages
            for page, was in zip(flat[tab].iterfind("ddo/pageList/*/zPlaneList") if tab in flat else (), pages):
                rest = iter(list(page))
                page[:] = [p for u in was if (p := flat.get(u) if u else next(rest)) is not None]
                page.set("elements", str(len(page)))
                for p in page:
                    if p in list(z):
                        z.remove(p)
        rank = {u: n for n, (u, _) in enumerate(self.decorations) if u}
        own = [(rank.get(p.find("ddo").get("uid") if p.find("ddo") is not None else None, -1), p) for p in z]
        for n, (_, d) in enumerate(self.decorations):
            if d is not None:
                own.append((n, self.own(self.c, (d, []))))
        z[:] = [p for _, p in sorted(own, key=lambda x: x[0])]
        z.set("elements", str(len(z)))
        if theirs is None or theirs.get("class") != ours.get("class"):
            return                                            # a panel with splitters: the new one has one pane
        parts = {p.findtext("partID"): p for p in ours.find("partsList")}
        for p in theirs.find("partsList"):
            for tag in ("fgColor", "bgColor"):
                a, b = p.find(tag), parts.get(p.findtext("partID"), p).find(tag)
                if a is not None and b is not None:
                    b.text = a.text

    def polymorphic(self):
        """The composer calls the instance of a polymorphic VI. Make that a call of the polymorphic VI again, with its
        selector, where the text has the same instance. A property node keeps its options (short or long names, ignore
        errors), Bundle By Name its long or short names. To be called before the composer writes the links."""
        back, links = set(), self.main.find("LIbd/Section/BDHP")
        there = {int(o.text, 0): p for p in (links.iter("PUPV") if links is not None else ()) for o in p.iter("Offset")}
        for u, was in self.heap.full.items():
            n, el, link = self.now.full.get(u), self.c._by_uid.get(u), there.get(int(u))
            if n is not None and el is not None and n.get("class") == was.get("class") and n.get("class") in ("propNode", "invokeNode") \
                    and all(el.get(k) == self.text[u].get(k) for k in ("_name", "fields", "link", "type")):
                n.find("objFlags").text = was.findtext("objFlags")
            f = n.find("objFlags") if n is not None and n.get("class") == was.get("class") == "nMux" else None
            if f is not None:                                   # Bundle By Name: 0x40000 shows the path of a name
                f.text = str(int(f.text) & ~0x40000 | int(was.findtext("objFlags") or 0) & 0x40000)
            if u not in self.calls or n is None or n.get("class") != "iUse" or link is None or link.get("LinkSaveFlag") != "0" \
                    or self.target(link) not in self.polys or any(el.get(k) != self.text[u].get(k) for k in ("target", "instance")):
                continue
            n.set("class", "polyIUse")
            n.find("objFlags").text = was.findtext("objFlags")
            for d in n.iterfind("termList/*/dco"):
                d.set("class", "polyIUseDCO")
            n.find("connectorTM").text = "TypeID(%d)" % self.c.heap_tid(self.calls[u])
            if was.find("preferredInstIndex") is not None:
                n.append(copy.deepcopy(was.find("preferredInstIndex")))
            if u in self.selectors:
                n.append(self.own(self.c, self.selectors[u]))
                lvheap.set_typeids(n[-1], [self.c.heap_tid(t) for t in self.selectors[u][1]])
            back.add(int(u))
        for p in {id(there[u]): there[u] for u in back}.values():
            p = copy.deepcopy(p)
            for o in list(p.find("LinkOffsetList")):
                if int(o.text, 0) not in back:
                    p.find("LinkOffsetList").remove(o)
            self.c.main.find("LIbd/Section/BDHP").append(p)
            vi, td = self.polys[self.target(p)]
            vi = copy.deepcopy(vi)
            vi.find("TypeDesc").set("TypeID", str(self.c.types.use(self.c.types.register(td))))
            self.c.main.find("LIvi/Section/LVIN").append(vi)

    def link(self):
        """Link the typedef instances that came from the old VI to their .ctl files as they were. To be called after the
        composer wrote the links of its own ones."""
        fresh = {}
        for e, was in self.typedefs:
            fresh.setdefault(id(was), (was, []))[1].append(e)
        panel = {id(e) for e in self.c.fp.iter()}
        for was, objects in fresh.values():
            name, info = self.target(was), self.c.main.find("LIvi/Section/LVIN")
            to = self.c.main.find("LIfp/Section/FPHP" if id(objects[0]) in panel else "LIbd/Section/BDHP")
            new = next((p for p in to.iterfind("TDCC") if self.target(p) == name), None)
            if new is None:
                new = copy.deepcopy(was)
                new.find("LinkOffsetList")[:] = []
                to.append(new)
            for e in objects:
                ET.SubElement(new.find("LinkOffsetList"), "Offset").text = "0x%04X" % int(e.get("uid"))
            if name in self.ctls and not any(self.target(p) == name for p in info.iterfind("VICC")):
                rec, tree = self.ctls[name]
                rec = copy.deepcopy(rec)
                rec.find("TypeDesc").set("TypeID", str(self.c.types.use(self.c.types.register(tree))))
                info.append(rec)

    @staticmethod
    def target(link):
        """The VI that a link record names."""
        return tuple(s.text for s in link.iterfind("LinkSaveQualName/String"))

    def scroll(self):
        """How far the old panel is scrolled, where its pane starts in the window, its scroll bars, and where the window
        opens at run time."""
        ours, theirs = (fp.find("root/paneHierarchy") for fp in (self.c.fp, self.fp))
        if theirs is not None and theirs.get("class") == ours.get("class") and self.fp.find("pBounds") is not None:
            t, l = rect(self.fp, "pBounds")[:2]
            for e, tag in ((self.c.fp, "pBounds"), (ours, "bounds")):
                a = rect(e, tag)
                put(e, (t, l, t + a[2] - a[0], l + a[3] - a[1]), tag)
        if theirs is not None and theirs.get("class") == ours.get("class") and theirs.find("origin") is not None:
            if ours.find("origin") is None:
                ours.insert(list(ours).index(ours.find("docBounds")), ET.Element("origin"))
            ours.find("origin").text = theirs.findtext("origin")
        if theirs is not None and theirs.get("class") == ours.get("class") == "pane":
            ours.find("paneFlags").text = theirs.findtext("paneFlags")      # with or without scroll bars
            (t, l, b, r), (y, x, d, c) = rect(ours), rect(theirs)
            h, w = b - t - d + y, r - l - c + x                             # how much larger the new pane is
            was = {p.findtext("partID"): p for p in theirs.find("partsList")}
            for p in ours.find("partsList"):
                if p.findtext("partID") in ("28", "38", "39", "44") and (o := was.get(p.findtext("partID"))) is not None:
                    p.find("objFlags").text = o.findtext("objFlags")
                    put(p, [v and v + more for v, more in zip(rect(o), (h, w, h, w))])
        for e in self.fp:                                                   # where the window opens when the VI runs
            if e.tag.startswith("pRuntime") and self.c.fp.find(e.tag) is None:
                self.c.fp.append(copy.deepcopy(e))

    # the VI Properties that the text has no place for: element -> its attributes, () for all
    PROPERTIES = {"Execution": ("CloseAfterCall", "ShowFPOnLoad", "RunOnOpen", "ShowFPOnCall", "AllowAutoPrealloc"),
                  "Execution2": ("DefaultErrorHandling", "ShouldInline", "InlineIfPossible", "AllowPolyTypeAdapt", "ClearIndMask",
                                 "DefaultGrownView", "ShowPolySelector", "DrawInstanceIcon", "HideInstanceVICaption"),
                  "Instrument": ("DebugCapable", "PrintAfterExec"), "Unknown": ("AlignGridFP", "AlignGridBD"),
                  "ButtonsHidden": (), "FrontPanel": (), "Flags0C": (), "Flags12": ()}

    def settings(self, out_dir, base, main):
        """The old VI's icon, the layers of the icon editor, its window title and its properties."""
        for tag in ("ICON", "icl4", "icl8"):
            old, new = self.main.find(tag + "/Section"), main.find(tag)
            if old not in self.files:
                if new is not None:
                    main.remove(new)
                continue
            if new is None:
                new = ET.Element(tag)
                main.insert(list(main).index(main.find("ICON")) + 1, new)
            name = f"{base}_{tag}.png"
            new[:] = [ET.Element("Section", {"Index": "0", "Format": "png", "File": name})]
            (Path(out_dir) / name).write_bytes(self.files[old])
        if (title := self.main.find("TITL")) is not None and main.find("TITL") is None:
            main.insert(list(main).index(main.find("ICON")), copy.deepcopy(title))
        old, new = self.main.find("VITS/Section"), main.find("VITS/Section")
        if old in self.files and new is not None and new.get("File"):
            f = Path(out_dir) / new.get("File")
            tags = self.tags(self.files[old]) | self.tags(f.read_bytes())
            f.write_bytes(struct.pack(">I", len(tags)) + b"".join(struct.pack(">I", len(x)) + x for t in tags.items() for x in t))
        for tag, names in self.PROPERTIES.items():
            old, new = (m.find("LVSR/Section/" + tag) for m in (self.main, main))
            if old is not None and new is not None:
                new.attrib.update({k: v for k, v in old.attrib.items() if not names or k in names})

    @staticmethod
    def tags(b):
        """The named items that LabVIEW and its tools keep in a VI (block VITS)."""
        out, i = {}, 4
        for _ in range(struct.unpack_from(">I", b)[0]):
            item = []
            for _ in range(2):
                n = struct.unpack_from(">I", b, i)[0]
                item.append(b[i + 4:i + 4 + n])
                i += 4 + n
            out[item[0]] = item[1]
        return out

    # ---- wires ---------------------------------------------------------------------------------------------------

    def wires(self):
        """After the composer has routed: a wire between the same objects keeps its old corners, and its
        label. A push opened a gap in a diagram: its old wires are stretched over it first, as Ctrl+drag does, once
        with every end past the gap moved on and once with the tunnels left where they are, as those on a border
        that did not move are. The ends then tell which of the two it is. Returns how many keep their corners."""
        label = {t: k[0] for k, (t, _) in self.c.ends.items()}
        hot = lambda heap, t: self.c.hotpoints.of(*g) if (g := heap.geo.rect(t)) else None
        old = {}
        for s in self.heap.bd.iter("SL__arrayElement"):
            if s.get("class") == "signal" and s.find("termList") is not None:
                ts = [t.get("uid") for t in s.find("termList")]
                who = [self.owner.get(t) for t in ts]
                at = [hot(self.heap, t) for t in ts]
                if None not in who and None not in at and len(ts) > 1:
                    home = self.heap.home.get(s.get("uid"))
                    gaps = self.gaps.get(home[0].get("uid"), ()) if home and home[0] is not None else ()
                    inner = [i for i, t in enumerate(ts) if self.heap.geo.rect(t)[3].startswith("inner:")]
                    ways = []                                 # (the ends, the table) it may have now
                    for held in ((), inner) if gaps and inner else ((),):
                        there, table = at, s.findtext("compressedWireTable")
                        for k, line, by in gaps:
                            if (longer := stretch(table, there, k - 2, line, by, held)) is None:
                                break                         # not read: the wire is routed anew if an end moved
                            there, table = longer
                        ways.append((there, table))
                    old.setdefault(tuple(sorted(who)), []).append((who, ways, s.find("label"), s.get("uid")))
        n = 0
        for s in self.c.bd.iter("SL__arrayElement"):
            if s.get("class") != "signal" or s.find("termList") is None:
                continue
            ends = list(s.find("termList"))
            who = [label.get(t.get("uid")) for t in ends]
            at = [hot(self.now, t.get("uid")) for t in ends]
            if None in who or None in at:
                continue
            best, same = None, old.get(tuple(sorted(who)), ())
            lab = same[0] if len(same) == 1 else None
            for one in same:
                for there, table in one[1]:
                    if hit := self.match(one[0], there, who, at):
                        order, off = hit
                        if len(ends) == 2 and any(off):                  # the corners stay where the first end leaves
                            start = [there[0][k] - at[order[0]][k] for k in (0, 1)]   # them room, else they go with it
                            end = [at[order[1]][k] - there[1][k] for k in (0, 1)]
                            table = bend(bend(table, *start, True), *end) or bend(table, *off)
                        # parallel wires between two nodes all fit each other, so the place of the first end decides then
                        far = abs(off[0]) + abs(off[1]), sum(abs(v - w) for v, w in zip(at[order[0]], there[0]))
                        if table and not (len(ends) > 2 and any(off)) and (best is None or far < best[0]):
                            best = far, order, table
                            lab = one
            if lab:
                self.same[lab[3]] = s.get("uid")
            if lab and lab[2] is not None:                    # it goes along with the wire's first end
                (y, x), (b, a) = at[who.index(lab[0][0])], lab[1][0][0][0]
                own = self.own(self.c, (lab[2], []))
                put(own, [v + d for v, d in zip(rect(own), (y - b, x - a) * 2)])
                s.insert(list(s).index(s.find("termList")) + 1, own)
            if best:
                s.find("termList")[:] = [ends[i] for i in best[1]]
                s.find("compressedWireTable").text = best[2]
                n += 1
        self.tie()
        self.c.report.append(f"layout: {n} wires as they were")
        return n

    @staticmethod
    def match(was, there, who, at):
        """The order of the new ends that fits the old ones, and how far the last one is off: (dy, dx)."""
        first = [i for i, u in enumerate(who) if u == was[0]]
        for f in first:
            order, off, left = [f], (0, 0), [i for i in range(len(who)) if i != f]
            for u, p in zip(was[1:], there[1:]):
                want = (p[0] - there[0][0], p[1] - there[0][1])
                here = [(abs(at[i][0] - at[f][0] - want[0]) + abs(at[i][1] - at[f][1] - want[1]), i) for i in left if who[i] == u]
                if not here:
                    break
                i = min(here)[1]
                left.remove(i)
                order.append(i)
                d = at[i][0] - at[f][0] - want[0], at[i][1] - at[f][1] - want[1]
                if len(who) == 2:
                    off = d
                elif any(d):
                    break
            else:
                return order, off
        return None


def stretch(table, ends, axis, line, by, held=()):
    """A wire after a push: what is at or past `line` on `axis` (0 down, 1 right) moved on by `by`, so each piece that
    crosses the line is that much longer. `ends` are the wire's old hotpoints (y, x), the source first. The ends
    numbered in `held` stay where they are, and so does what the wire has level with them.
    Returns (the ends, the table) as they are now, or None for a wire that it cannot lead to those ends."""
    raw = bytes.fromhex(table or "")
    now = [tuple(v + by * (k == axis and v >= line and i not in held) for k, v in enumerate(p)) for i, p in enumerate(ends)]
    pack = lambda sizes: b"".join(bytes([v]) if v < 255 else bytes([255, v >> 8, v & 255]) for v in sizes)
    step = lambda p, d, size: (p[0] + d[0] * size, p[1] + d[1] * size)
    spot, pieces, last = [ends[0]], [], {}                    # joints; (from, to, direction, length); joint -> end
    if len(ends) == 2:                                        # [n] [start] [n-2 turns] [n-2 lengths]: the last is not written
        if len(raw) < 2 or raw[0] < 2:                        # one straight piece: it gets longer, or goes along whole
            along = abs(ends[0][1 - axis] - ends[1][1 - axis]) <= 2
            return (now, table) if along or now[0][axis] - ends[0][axis] == now[1][axis] - ends[1][axis] else None
        n, flat = raw[0], raw[1] in (2, 8)
        back = [raw[1] in (1, 2)] + [b == 1 for b in raw[2:n]]
        sizes = lengths(raw[n:])
        if len(back) != n - 1 or len(sizes) != n - 2:
            return None
        for i in range(n - 1):
            d = (0, -1 if back[i] else 1) if (i % 2 == 0) == flat else (-1 if back[i] else 1, 0)
            size = sizes[i] if i < n - 2 else abs(ends[1][0] - spot[-1][0]) + abs(ends[1][1] - spot[-1][1])
            pieces.append((i, i + 1, d, size))
            spot.append(step(spot[-1], d, size))
        head = raw[:n]
    else:                                                     # a tree, read as wire_tree.walk reads it
        read = wire_tree.parse(table or "")
        if not read or read[2] is None:
            return None
        n, codes, sizes, mask, marks = read
        first = wire_tree.starting(mask)
        j, d, stack = 0, first[0], [(0, first[1:])] if len(first) > 1 else []
        for joint, code in enumerate(codes + [None]):
            if joint >= len(sizes):
                return None
            pieces.append((j, len(spot), d, sizes[joint]))
            spot.append(step(spot[j], d, sizes[joint]))
            j = len(spot) - 1
            if code is not None and joint in marks or code in (None, 3):
                last[j] = None
            if code == 3:
                while stack and not stack[-1][1]:
                    stack.pop()
                if not stack:
                    return None
                j, dirs = stack[-1]
                d = dirs.pop(0)
            elif code in wire_tree.BRANCH:
                dirs = wire_tree.leaving(code, d)
                d = dirs.pop(0)
                stack.append((j, dirs))
            elif code in (0, 1):
                d = ((1, 0) if code == 0 else (-1, 0)) if d[1] else ((0, 1) if code == 0 else (0, -1))
            elif code not in (None, 2):
                return None
        if len(pieces) != len(sizes) or len(last) != len(ends) - 1:
            return None
        head = raw[:len(raw) - len(pack(sizes))]
    for j in last if len(ends) > 2 else [len(spot) - 1]:     # which end each one is
        end = [i for i in range(1, len(ends)) if abs(spot[j][0] - ends[i][0]) + abs(spot[j][1] - ends[i][1]) <= 2 and i not in last.values()]
        if not end:
            return None
        last[j] = end[0]
    past = [p[axis] >= line for p in spot]
    stay = {j for j, i in last.items() if i in held} | ({0} if 0 in held else set())
    while stay:                                               # what is level with an end that stays, stays
        j = stay.pop()
        if past[j]:
            past[j] = False
            stay |= {b if a == j else a for a, b, d, _ in pieces if j in (a, b) and not d[axis]}
    out = [size + by * d[axis] * (past[b] - past[a]) for a, b, d, size in pieces]
    if min(out, default=1) < 1:
        return None
    spot[0] = now[0]
    for (a, b, d, _), size in zip(pieces, out):
        spot[b] = step(spot[a], d, size)
    if any(abs(spot[j][0] - now[i][0]) + abs(spot[j][1] - now[i][1]) > 2 for j, i in last.items()):
        return None
    return now, (head + pack(out[:len(sizes)])).hex().upper()


def lengths(raw):
    """The lengths at the end of a wire table: one byte each, FF and two bytes from 255 on."""
    sizes, i = [], 0
    while i < len(raw):
        if raw[i] == 255:
            sizes.append(raw[i + 1] << 8 | raw[i + 2])
            i += 3
        else:
            sizes.append(raw[i])
            i += 1
    return sizes


def bend(table, dy, dx, first=False):
    """A two-ended wire table whose far end moved by (dy, dx), the corners kept: the last piece that way takes it up,
    or the first one with `first`, which is how a start that moved by (-dy, -dx) is told.
    None when it needs other corners."""
    raw = bytes.fromhex(table or "")
    if len(raw) < 2 or raw[0] < 2:
        return None
    n, start = raw[0], raw[1]
    flat = start in (2, 8)
    back = [start in (1, 2)] + [b == 1 for b in raw[2:n]]
    sizes = lengths(raw[n:])
    if len(back) != n - 1 or len(sizes) != n - 2:
        return None
    for d, level in ((dx, True), (dy, False)):
        if not d:
            continue
        own = [k for k in range(n - 1) if (k % 2 == 0) == (flat == level)]
        if not own:
            return None
        k = own[0] if first else own[-1]
        if k == n - 2:                                        # the last piece's length is not written
            continue
        sizes[k] += -d if back[k] else d
        if sizes[k] < 1:
            return None
    out = bytes([n, start]) + bytes(int(b) for b in back[1:])
    for v in sizes:
        out += bytes([v]) if v < 255 else bytes([255, v >> 8, v & 255])
    return out.hex().upper()
