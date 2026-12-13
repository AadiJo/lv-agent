"""Where things are in the block diagram heap of a VI. No LabVIEW here.

Rectangles are (top, left, bottom, right), as in the file, relative to the diagram that holds the object.
"""
import lvheap
import wire_route


def rect(e, tag="bounds"):
    return lvheap.parse_bounds(e.findtext(tag))


def put(e, r, tag="bounds"):
    e.find(tag).text = lvheap.fmt_bounds(r)


def hits(a, b, gap=0):
    return a[0] < b[2] + gap and b[0] < a[2] + gap and a[1] < b[3] + gap and b[1] < a[3] + gap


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
