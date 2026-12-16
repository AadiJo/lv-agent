"""Replace a VI by an edited version of it, or leave everything as it was.

    with Replacement(vi, lv) as r:
        ...                         # make r.draft: compose it, or copy the VI there and change the copy
        r.put()

Until put() has returned the VI can come back as it was: an error on the way, a draft that LabVIEW refuses, a caller
that breaks. Nothing that this module makes is left beside the VI at the end.
"""
import contextlib
import copy
import os
import shutil
from pathlib import Path

import lvfile
from lvfile import CannotRepack, Fail, beside, drop, is_working_copy, opened
from lvsession import Session


class Replacement:
    """The way of one VI to its next version. `lv` is None when LabVIEW is not to be asked. Entering stops when the
    user's LabVIEW holds the VI in a state that the write would destroy."""

    def __init__(self, vi: Path, lv: Session | None):
        self.vi, self.draft = vi, beside(vi, "draft")
        self._lv, self._old, self._trials = lv, beside(vi, "old").with_suffix(""), 1

    def __enter__(self) -> "Replacement":
        if self._old.exists() and not self.vi.exists():       # lv once moved the VI away to swap it: killed there, this
            os.replace(self._old, self.vi)                    # is the only copy
        self._clear()                                         # what a write that was killed left here
        if self._lv and self.vi.exists():
            self._lv.busy(self.vi)
        return self

    def __exit__(self, *_) -> None:
        self._clear()

    def _clear(self) -> None:
        drafts = [f for f in self.vi.parent.iterdir() if f.name.startswith(f"{self.vi.stem}.lv-draft")] if self.vi.parent.is_dir() else []
        for f in (*drafts, self._old, beside(self.vi, "live"), beside(self.vi, "pinned")):
            drop(f)

    def trial(self) -> Path:
        """A copy of the draft, when there is one, under a name that LabVIEW has not loaded yet. Change it, then take()
        it, or forget it."""
        self._trials += 1
        trial = beside(self.vi, f"draft{self._trials}")
        if self.draft.exists():
            shutil.copyfile(self.draft, trial)
        return trial

    def take(self, trial: Path) -> None:
        """Go on with this trial as the draft."""
        drop(self.draft)
        self.draft = trial

    def put(self, rebuilt: bool = False) -> int:
        """Put the draft in the place of the VI, also in the LabVIEW that the user has it open in. After a rebuild the
        callers are asked too: when one of them breaks, the VI comes back as it was. Returns how many callers run."""
        lv, vi = self._lv, self.vi
        callers = [c for c in _callers(vi) if lv.errors(c) is None] if lv and rebuilt else []
        found = lv.loaded([vi], state=False) if lv else []
        if found:
            self._pin(found)
        lvfile.new_size(self.draft)
        if was := vi.exists():
            shutil.copy2(vi, self._old)                       # with its date: LabVIEW's cache knows the VI by it
        try:
            os.replace(self.draft, vi)
            if found:
                lv.reload(found)
                lv.compile(vi)
            if broken := {c.name: e for c in callers if (e := lv.errors(c))}:
                raise Fail("it would break its callers, nothing written:\n  " + "\n  ".join(f"{n}: {'; '.join(e[:3])}" for n, e in broken.items()))
        except BaseException:
            if was:
                os.replace(self._old, vi)
                if found:
                    lv.reload(found)
            raise
        return len(callers)

    def _pin(self, found) -> None:
        """Give the draft the window place, size and scroll position of the copy that the user has open, so that the
        reload moves nothing on the screen. LabVIEW writes these into a copy of what it has in memory, and the draft
        takes them from there. A draft that cannot take them stays as it is."""
        live, pinned = beside(self.vi, "live"), beside(self.vi, "pinned")
        with contextlib.suppress(Exception):
            if self._lv.save_shown(found, live) and _windows_from(live, self.draft, pinned) and self._lv.errors(pinned) == self._lv.errors(self.draft):
                os.replace(pinned, self.draft)
        self._lv.release()


def _windows_from(live: Path, draft: Path, to: Path) -> bool:
    """Write `draft` to `to` with what `live` says of its windows: where the panel and the diagram are on the screen,
    their size, how far they are scrolled, the scroll bars. False when the file cannot be written."""

    def take(ours, theirs, tags, before):
        for tag in tags:
            x, y = ours.find(tag), theirs.find(tag)
            if x is not None and y is not None:
                x.text = y.text
            elif y is not None:
                ours.insert(list(ours).index(ours.find(before)), copy.deepcopy(y))
            elif x is not None:
                ours.remove(x)
    with opened(draft) as new, opened(live) as shown:
        for ours, theirs in ((new.diagram, shown.diagram), (new.panel, shown.panel)):
            take(ours, theirs, ("winFlags", "pBounds", "origin"), "instrStyle")
            p, q = (r.find("root/paneHierarchy") for r in (ours, theirs))
            if p is not None and q is not None and p.get("class") == q.get("class") == "pane":
                take(p, q, ("bounds", "paneFlags", "origin"), "docBounds")
                was = {e.findtext("partID"): e for e in q.find("partsList")}
                for e in p.find("partsList"):  # the content and the scroll bars, which follow the size of the window
                    if e.findtext("partID") in ("28", "38", "39", "44") and (w := was.get(e.findtext("partID"))) is not None:
                        take(e, w, ("objFlags", "bounds"), "partID")
        try:
            new.save(to)
        except CannotRepack:
            return False
    return True


def _callers(vi: Path) -> list[Path]:
    """VIs of the project (the folder with the .lvproj, else the VI's own) that name this one in their link table. A name
    has its length before it there: without that, Next.vi would be a caller of t.vi."""
    root = next((d for d in list(vi.parents)[:6] if any(d.glob("*.lvproj"))), vi.parent)
    name = vi.name.encode("mbcs", "replace")
    name = bytes([len(name)]) + name
    return [f for f in root.rglob("*.vi") if f != vi and not is_working_copy(f) and name in f.read_bytes()]
