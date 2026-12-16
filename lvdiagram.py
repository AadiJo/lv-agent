"""The objects in a VI file's heap and their rectangles. No LabVIEW here."""
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple, Self

from lvfile import opened  # first: it sets the path to the engine
import lvheap
import wire_route


class Box(NamedTuple):
    """A rectangle as the file has it, mostly relative to the diagram or panel that holds the object."""
    top: int
    left: int
    bottom: int
    right: int


class Placed(NamedTuple):
    """Where LabVIEW says that it draws an object, in pixels of the whole diagram."""
    x: int
    y: int
    width: int
    height: int
    joints: list[int]                                         # of a wire, see lvwire.paths

    @property
    def box(self) -> Box:
        return Box(self.y, self.x, self.y + self.height, self.x + self.width)


Geometry = dict[int, Placed]                                  # by uid


def rect(e: ET.Element, tag="bounds") -> Box:
    return Box(*lvheap.parse_bounds(e.findtext(tag)))


def put(e: ET.Element, r: Iterable[int], tag="bounds") -> None:
    e.find(tag).text = lvheap.fmt_bounds(r)


def hits(a: tuple, b: tuple, gap=0) -> bool:
    """Whether two rectangles share a pixel, or come closer than `gap`."""
    return a[0] < b[2] + gap and b[0] < a[2] + gap and a[1] < b[3] + gap and b[1] < a[3] + gap


class Heap:
    """Lookups in a block diagram heap that the old and the new VI both need."""

    def __init__(self, bd: ET.Element, absolute: Iterable[str] = ()):
        self.bd = bd
        self.geo = wire_route.Geometry(bd, absolute)
        self.full: dict[str, ET.Element] = {}
        for e in bd.iter():
            if e.get("uid") and (e.get("uid") not in self.full or len(e) > len(self.full[e.get("uid")])):
                self.full[e.get("uid")] = e
        self.home = {}                                        # uid -> (its diagram, where that starts, in whole-diagram pixels)
        self._homes(bd, None, (0, 0), (0, 0))

    @classmethod
    def of(cls, vi: Path) -> Self:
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

    def dco(self, term: str) -> ET.Element | None:
        d = self.full[term].find("dco") if term in self.full else None
        if d is not None and d.find("termBounds") is None:
            d = self.full.get(d.get("uid"))
        return d if d is not None and d.find("termBounds") is not None else None

    def fixed(self, s: ET.Element) -> dict[tuple[str, int], ET.Element]:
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
