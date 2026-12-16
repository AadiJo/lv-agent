"""The VI that an edit starts from, as lvkeep reads it: its objects, where they are, what it links to. Read once, never
written to a file and never handed to LabVIEW. No LabVIEW here."""
import copy
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import lvfile  # noqa: F401  first: it sets the path to the engine
from lvdiagram import Box, Heap, put, rect
from lvfile import opened
import harvest_parts
import lvheap


def heap_id(text: str) -> int:
    """The number in a heap's "TypeID(n)"."""
    if (m := lvheap.TYPEID_RE.fullmatch(text)) is None:
        raise ValueError(f"not a type id: {text!r}")
    return int(m.group(1))


DRAWN = "cosm", "multiCosm", "bigMultiCosm"                   # pictures, frames and lines


class Old:
    """What the old VI knows, by the uids that the text has kept:
    text      uid -> its element in the old VI's text
    heap      the old block diagram (lvdiagram.Heap), main and fp its file's tree and its panel
    controls  uid -> (heap, types) of each control and constant, as the composer's parts are
    links     (FPHP or BDHP, uid) -> the record that links a typedef instance to its .ctl; ctls the .ctl records
    calls     uid of a call of a polymorphic VI -> its type; selectors its instance selector; polys the VIs
    pictures  uid of a diagram -> the pictures and lines on it; arrows: labels with an arrow
    decorations, shift, pages: the panel, front to back, see drawn() and emptied()
    owner     uid of a terminal -> uid of its object; terminal: uid of a control -> its terminal on the diagram
    files     the sections of the VI that are files of their own (the icon, ...)"""

    def __init__(self, vi: Path):
        import vi2aixml
        with opened(vi) as f:
            r = f.reader()
            root = r.read()
            if r.b.fp is None or r.b.bd is None:
                raise ValueError(f"{vi.name} has no front panel or no block diagram")
            fp, bd = r.b.fp, r.b.bd
            vi2aixml.set_typedef_ctls(root, r.b.main, str(vi))
            self.files = {s: (f.folder / s.get("File")).read_bytes() for s in r.b.main.iter("Section") if s.get("File")
                          and (f.folder / s.get("File")).is_file()}
            self.sections = self.named(r.b.main)
            self.shift, self.pages = {}, {}
            self.controls = self.cut(r.b)
            self.links = {(tag, int(o.text, 0)): p for tag in ("FPHP", "BDHP") for p in r.b.main.iterfind(f".//{tag}/TDCC")
                          for o in p.iter("Offset")}
            self.ctls = {target(p): (p, r.b.tree(r.b.flat_of_consolidated(int(p.find("TypeDesc").get("TypeID")))))
                         for p in r.b.main.iter("VICC")}
            self.decorations = self.drawn(r.b)
            full = {e.get("uid"): e for e in bd.iter("SL__arrayElement") if len(e)}
            self.arrows = {u: (self.part(a), a.find("attachedObject").get("uid")) for u, e in full.items()
                           if e.get("class") == "label" and e.find("attachment") is not None
                           and (a := full.get(e.find("attachment").get("uid"))) is not None and a.find("attachedObject") is not None}
            self.pictures = {}                                # uid of a diagram -> what is drawn on it, uid -> picture
            for d in bd.iter():
                for p in d.find("zPlaneList") or () if d.get("class") == "diag" else ():
                    if p.get("class") in DRAWN and p.find("partID") is None:
                        self.pictures.setdefault(d.get("uid"), {})[p.get("uid")] = self.part(p)
            calls = [n for n in bd.iter("SL__arrayElement") if n.get("class") == "polyIUse" and n.find("connectorTM") is not None]
            self.calls = {n.get("uid"): r.b.heap_type_tree(heap_id(n.findtext("connectorTM"))) for n in calls}
            self.selectors = {n.get("uid"): (self.part(n.find("instanceSelector")), harvest_parts.resolve_types(r.b, n.find("instanceSelector")))
                              for n in calls if n.find("instanceSelector") is not None}
            self.polys = {target(p): (p, r.b.tree(r.b.flat_of_consolidated(int(p.find("TypeDesc").get("TypeID")))))
                          for p in r.b.main.iter("VIPV")}
        self.main: ET.Element = r.b.main
        self.fp: ET.Element = fp
        self.heap = Heap(bd)
        self.up = {e: p for p in bd.iter() for e in p}
        self.text = {e.get("uid"): e for e in root.iter() if e.get("uid")}
        self.owner = {t: o[0].get("uid") for t, o in r.term_owner.items() if isinstance(o, tuple)}
        self.terminal = {u: t for t, u in self.owner.items() if self.heap.full.get(t) is not None and self.heap.full[t].get("class") == "fPTerm"}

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
            out[ddo.get("uid")] = self.part(p), harvest_parts.resolve_types(b, p)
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

    def named(self, main):
        """The pictures, plot pictures and texts that objects name by number, {number: text} in the form of the
        composer's parts (harvest_parts.dsim_images, picc_sections, str_sections)."""
        images, piccs = {}, {}
        for tag, prefix, to in ("DSIM", "", images), ("MNGI", harvest_parts.MNGI_PREFIX, images), ("PICC", "", piccs):
            for s in main.iterfind(tag + "/Section[@File]"):
                to.setdefault(int(s.get("Index")), prefix + self.files[s].hex().upper())
        return images, piccs, {int(s.get("Index")): ET.tostring(s, encoding="unicode") for s in main.iterfind("STR/Section")}

    def part(self, p):
        """Object p with the pictures and texts that it names in other sections of the file. What is inside it is still
        the old VI's: lvkeep.Keep.own copies it for the new one."""
        heap = ET.Element(p.tag, p.attrib)
        heap.text = p.text
        heap.extend(p)
        names = harvest_parts.image_ids(p), harvest_parts.picc_ids(p), harvest_parts.variant_ids(p)
        for k, there, ids in zip(("_images", "_piccs", "_strs"), self.sections, names):
            if got := {i: there[i] for i in there if i in ids}:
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
                    d = self.part(copy.deepcopy(p))
                    t, l, h, w = rect(d)
                    put(d, (t + y, l + x, h + y, w + x))
                    out.append((None, d))
        pane = b.fp.find("root/paneHierarchy")
        if pane is not None and pane.find("zPlaneList") is not None:
            walk(pane.find("zPlaneList"), 0, 0)
        return out

    def box(self, uid: str) -> Box | None:
        """An object's old rectangle on the diagram that holds it, None when it is not in the old VI or has no place."""
        e = self.heap.full.get(self.terminal.get(uid, uid))
        return rect(e) if uid in self.text and e is not None and e.find("bounds") is not None else None

    def place(self, uid: str) -> Box | None:
        """An object's old rectangle in pixels of the whole diagram."""
        r = self.box(uid)
        if r is None:
            return None
        y, x = self.heap.home[self.terminal.get(uid, uid)][1]
        return Box(r[0] + y, r[1] + x, r[2] + y, r[3] + x)


def target(link):
    """The VI that a link record names."""
    return tuple(s.text for s in link.iterfind("LinkSaveQualName/String"))
