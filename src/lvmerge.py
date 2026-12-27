"""Compare and merge VIs in their text form (full AIXML).

Nodes, structures, constants and controls keep their uid through every edit, tunnels, shift registers, frames and
labels get new ones when a VI is rebuilt. align() gives those the uid of their counterpart in the other version, found
by what they are wired to. After that both versions speak the same language and a uid stands for one object in both.

  changes(a, b)               what differs, as lines of text
  merge(base, ours, theirs)   three-way merge -> (text, conflicts), with the value of ours where they clash
"""
import copy
import difflib
import re
import xml.etree.ElementTree as ET
from collections import defaultdict

import lvtext
from lvtext import Full, join, pairs

SINK = ("selectin", "maxin", "timeoutin", "condin")     # attributes that read a wire
SOURCE = ("count", "maxout", "selectout")     # attributes that name a wire
FRAME = ("CaseFrame", "Diagram")
EVENT = ("Event Data Node", "Event Filter Node")     # LabVIEW's own, at most one of each in a frame: a rebuild makes them anew
GONE = "(not there)"


class Doc:
    """One version of a VI, with what its tunnels and shift registers carry."""

    def __init__(self, text: Full):
        self.settings = lvtext.settings(text)
        self.root = lvtext.parse(text)
        self.root.set("uid", "root")
        for e in self.root.iter("Tunnel"):    # `cond` is "true", or the wire of a conditional tunnel: called condin here
            if "." in e.get("cond", ""):
                e.set("condin", e.attrib.pop("cond"))
        self.index()
        self.plain()

    def index(self):
        self.el = {e.get("uid"): e for e in self.root.iter()}
        self.up = {c.get("uid"): p for p in self.root.iter() for c in p}
        self.twins = defaultdict(list)        # a tunnel of a Case Structure stands on the structure and in each frame
        for t in self.root.iter("Tunnel"):
            self.twins[self.twin_key(t)].append(t)
        self.origins, self.sinks = {}, defaultdict(set)
        for e in self.root.iter():
            if not moving(e) or e.tag == "Condition":
                owner = self.up[e.get("uid")].get("uid") if e.tag == "Condition" else e.get("uid")
                for end, ref in reads(e):
                    for v in self.through(ref):
                        self.sinks[v].add((owner, end))

    def plain(self):
        """One spelling for what the reader spells in two ways."""
        wire = {}
        for u, e in self.el.items():
            outs = _numbered(pairs(e.get("outputs")))
            for (k, n), r in outs.items():
                if r and any(m for _, m in outs) and (k, 1) in outs:      # outputs of one name, told apart by their order
                    wire[r] = f"{u}.{k}{n + 1 if n else ''}"
            if e.get("_name") == "Build Array" and any(k == "array" for k, _ in pairs(e.get("inputs"))):
                e.set("concat", "true")
        if wire:
            for e in self.root.iter():
                for k in SINK:
                    if e.get(k) in wire:
                        e.set(k, wire[e.get(k)])
                for k in ("inputs", "outputs"):
                    if e.get(k):
                        e.set(k, join((a, wire.get(b, b)) for a, b in pairs(e.get(k))))
            self.index()
        order = lambda m: m[1] + '"' + "|".join(sorted(m[2].split("|"))) + '"'
        self.settings = [re.sub(r'(\b(?:latched|switch)=)"([^"]*)"', order, p) for p in self.settings]

    def twin_key(self, t):
        p = self.up[t.get("uid")]
        s = self.up[p.get("uid")] if p.tag in FRAME and not _sequence(self.up[p.get("uid")]) else p
        return s.get("uid"), t.get("_id")

    def feeds(self, e):
        """The wires that go into a tunnel, shift register or Feedback Node."""
        if e.tag in ("Left", "Right"):
            e = self.up[e.get("uid")]
            return [r for side in e for _, r in reads(side)]
        own = [r for _, r in reads(e)]
        if e.tag != "Tunnel" or own:
            return own
        framed = self.up[e.get("uid")].tag in FRAME
        twins = [t for t in self.twins[self.twin_key(e)] if (self.up[t.get("uid")].tag in FRAME) != framed]
        return [r for t in twins for _, r in reads(t)]

    def through(self, ref):
        """The uids of the moving elements that a wire passes on its way back to where its value is made."""
        seen, todo = [], [ref]
        while todo:
            e = self.el.get(todo.pop().partition(".")[0])
            if e is not None and moving(e) and e.tag not in FRAME and e.get("uid") not in seen:
                seen.append(e.get("uid"))
                todo += self.feeds(e)
        return seen

    def origin(self, e):
        """Where the values in a tunnel or shift register are made: {(uid, output)}."""
        u = e.get("uid")
        if u not in self.origins:
            refs = set(self.feeds(e))
            for v in [v for r in refs for v in self.through(r)]:
                refs |= set(self.feeds(self.el[v]))
            out = set()
            for uid, _, name in (r.partition(".") for r in refs):
                s = self.el.get(uid)
                if s is not None and s.tag in FRAME:
                    out.add((self.up[uid].get("uid"), "selector"))
                elif s is not None and not moving(s):
                    out.add((uid, name))
            self.origins[u] = out
        return self.origins[u]

    def carries(self, e):
        """(origins, sinks) of a moving element."""
        if e.tag == "ShiftReg":
            return self.origin(e[0]) if len(e) else set(), {s for side in e for s in self.sinks[side.get("uid")]}
        same = self.twins[self.twin_key(e)] if e.tag == "Tunnel" else [e]
        return self.origin(e), {s for t in same for s in self.sinks[t.get("uid")]}

    def rename(self, new):
        """Give elements other uids, in every place that names them."""
        self.settings = rename(self.root, self.settings, new)
        self.index()

    def text(self) -> Full:
        root = copy.deepcopy(self.root)
        del root.attrib["uid"]
        for e in root.iter("Tunnel"):
            if wire := e.attrib.pop("condin", None):
                e.set("cond", wire)
        return lvtext.spell(root, self.settings)


def rename(root: ET.Element, settings: list[str], new: dict[str, str]) -> list[str]:
    """Give elements other uids, {old: new}, in every place of the tree that names them. Returns the settings with
    the new uids."""
    wire = lambda r: r and ".".join([new.get(r.partition(".")[0], r.partition(".")[0])] + r.split(".", 1)[1:])
    for e in root.iter():
        for k in ("uid", "uid_parent"):
            if e.get(k) in new:
                e.set(k, new[e.get(k)])
        for k in SINK + SOURCE + ("cond",):
            if e.get(k):
                e.set(k, wire(e.get(k)))
        for k in ("inputs", "outputs"):
            if e.get(k):
                e.set(k, join((a, wire(b)) for a, b in pairs(e.get(k))))
    return [re.sub(r'\buid="(\d+)"', lambda m: f'uid="{new.get(m[1], m[1])}"', p) for p in settings]


def _sequence(e):
    """A Flat Sequence: each frame has tunnels of its own, the structure has none."""
    return "Sequence" in (e.get("_name") or "") and not any(c.tag == "Tunnel" for c in e)


def moving(e):
    """Does this element get a new uid when the VI is rebuilt?"""
    return e.tag in ("Tunnel", "ShiftReg", "Left", "Right", "Condition", "FreeLabel") + FRAME or e.tag == "Node" and e.get("_name") == "Feedback Node"


def _of_event(e):
    """Is this one of the nodes that LabVIEW puts in an event frame? A constant or control can have the same name."""
    return e.tag == "Node" and e.get("_name") in EVENT


def reads(e):
    """[(terminal, wire)] that end at this element."""
    return ([(k, e.get(k)) for k in SINK if e.get(k)]
            + [(k, r) for k, r in pairs(e.get("inputs")) if r])


def _alike(a, b):
    return (0.5 if not a and not b else len(a & b) / len(a | b))


def _pair_up(xs, ys, score, least):
    """Greedy best match: [(x, y)]."""
    ranked = sorted(((score(x, y), -i, -j) for i, x in enumerate(xs) for j, y in enumerate(ys)), reverse=True)
    free_x, free_y, out = set(range(len(xs))), set(range(len(ys))), []
    for s, i, j in ranked:
        if s >= least and -i in free_x and -j in free_y:
            free_x.remove(-i)
            free_y.remove(-j)
            out.append((xs[-i], ys[-j]))
    return out


def _match(ref, oth, known=()):
    """{uid in oth: uid in ref} of the same objects. `known` uids already mean the same in both."""
    def one(e, r):
        if moving(e) or moving(r) or e.tag != r.tag or _of_event(e) or _of_event(r):
            return False
        if not known:
            return True
        x, y = fields(e, oth), fields(r, ref)      # two people may give a new object the same uid
        wires = [x[k] == y.get(k) for k in x if k[0] == "wire" and x[k]]
        return all(x.get(k) == y.get(k) for k in {**x, **y} if k[0] in ("is", "outputs")) and (not wires or any(wires))

    same = {u: u for u, e in oth.el.items() if u in ref.el and (u in known or one(e, ref.el[u]))}
    taken = set(same.values())

    def carried(a, b):
        (oa, sa), (ob, sb) = oth.carries(a), ref.carries(b)
        near = sum(a.get(k) == b.get(k) for k in ("uid", "_id", "mode"))
        return 2 * _alike(oa, ob) + 2 * _alike(sa, sb) + 0.3 * near

    def frame(a, b):
        inside = lambda f: {c.get("uid") for c in f if not moving(c) and not _of_event(c)}
        return 2 * (a.get("selector") == b.get("selector")) + _alike(inside(a), inside(b)) + 0.1 * (a.get("uid") == b.get("uid"))

    words = lambda a, b: difflib.SequenceMatcher(None, a.get("comment") or "", b.get("comment") or "").ratio()
    todo = [(oth.el[u], ref.el[r]) for u, r in same.items()][::-1]     # a structure before its frames
    while todo:
        p, q = todo.pop()
        kids = lambda doc, el, tag, side="": [c for c in el if (c.tag == tag or c.get("_name") == tag) and (moving(c) or _of_event(c)) and (c.get("_id") or "").startswith(side)
                                              and c.get("uid") not in (taken if doc is ref else same)]
        pairs = []
        if p.tag in FRAME and not _sequence(oth.up[p.get("uid")]):
            for t in kids(oth, p, "Tunnel"):
                outer = [x for x in oth.up[p.get("uid")] if x.tag == "Tunnel" and x.get("_id") == t.get("_id")]
                twin = ref.el.get(same.get(outer[0].get("uid"))) if outer else None
                pairs += [(t, x) for x in kids(ref, q, "Tunnel") if twin is not None and x.get("_id") == twin.get("_id")]
        else:
            for side in ("In", "Out"):
                pairs += _pair_up(kids(oth, p, "Tunnel", side), kids(ref, q, "Tunnel", side), carried, 1.4)
        for tag in ("ShiftReg", "Feedback Node"):
            pairs += _pair_up(kids(oth, p, tag), kids(ref, q, tag), carried, 1.4)
        for tag in FRAME:
            pairs += _pair_up(kids(oth, p, tag), kids(ref, q, tag), frame, 0.4)
        pairs += _pair_up(kids(oth, p, "FreeLabel"), kids(ref, q, "FreeLabel"), words, 0.6)
        for tag in ("Left", "Right", "Condition", *EVENT):
            pairs += zip(kids(oth, p, tag), kids(ref, q, tag))
        for a, b in pairs:
            same[a.get("uid")] = b.get("uid")
            taken.add(b.get("uid"))
        todo += pairs
    return same


def align(ref, oth, known=(), reserved=()):
    """Rename the objects of `oth` to the uids they have in `ref`, and what only `oth` has to unused ones."""
    new = _match(ref, oth, known)
    used = set(ref.el) | set(reserved) | set(new.values())
    top = max([int(u) for u in used | set(oth.el) if u.isdigit()] + [0])
    for u in oth.el:
        if u not in new and u in used and u not in known:
            top += 1
            new[u] = str(top)
    oth.rename({u: n for u, n in new.items() if u != n})
    return {n: u for u, n in new.items()}


def _numbered(pairs):
    """[(name, x)] -> {(name, how many of that name before): x}, for nodes with several inputs of one name."""
    n, out = defaultdict(int), {}
    for k, x in pairs:
        out[k, n[k]] = x
        n[k] += 1
    return out


def _inputs(e):
    """{(terminal, how many of that name before): (terminal as it is spelled, wire)}"""
    plain = lambda k: k if e.get("_name") != "Bundle" or k == "cluster" else "element"    # named after what is wired there, or not
    return _numbered((plain(k), (k, r)) for k, r in pairs(e.get("inputs")))


def fields(e, doc):
    """What makes up an element, apart from where it lies: {field: value}. A wire is the field of the end that reads it."""
    d = {("is", k): v for k, v in e.items()
         if k not in ("uid", "uid_parent", "inputs", "outputs") + SINK + SOURCE and not (e.tag, k) in (("Tunnel", "_id"), ("VI", "_name"))}
    if e.tag != "VI":
        d["in", ""] = doc.up[e.get("uid")].get("uid")
    if "outputs" in e.attrib:
        d["outputs", ""] = ",".join(a for a, _ in pairs(e.get("outputs")))
    d |= {("wire", k): r or "" for k, (_, r) in _inputs(e).items()}
    return d | {("wire", (k, 0)): e.get(k) or "" for k in SINK if k in e.attrib}


# ---- in words --------------------------------------------------------------------------------------------------------

def name(e, doc, was={}):
    u = was.get(e.get("uid"), e.get("uid"))
    if e.tag == "VI":
        return "the VI"
    if e.tag in FRAME:
        return f'frame "{(e.get("selector") or "").strip(chr(34))}" of {name(doc.up[e.get("uid")], doc, was)}'
    if e.tag == "Tunnel":
        p = doc.up[e.get("uid")]
        return f"tunnel {e.get('_id')} {u} of {name(p, doc, was)}"
    if e.tag in ("Left", "Right", "ShiftReg"):
        loop = doc.up[e.get("uid")] if e.tag == "ShiftReg" else doc.up[doc.up[e.get("uid")].get("uid")]
        return f"shift register {u}{' ' + e.tag.lower() if e.tag != 'ShiftReg' else ''} of {name(loop, doc, was)}"
    if e.tag == "FreeLabel":
        return f'comment "{(e.get("comment") or "")[:50]}" {u}'
    if e.tag in ("Control", "Indicator", "Constant"):
        return f'{e.tag}{chr(32) + chr(34) + e.get("_name") + chr(34) if e.get("_name") else ""} {u}'
    return f"{e.get('target') or e.get('_name') or e.tag} {u}"


def _say(field, value, doc, was):
    if value in (None, ""):
        return "nothing" if field[0] == "wire" else '""' if value == "" else GONE
    if field[0] == "wire":
        u, _, out = value.partition(".")
        return (name(doc.el[u], doc, was) + (f" .{out}" if out != "value" else "")) if u in doc.el else value
    if field[0] == "in":
        return name(doc.el[value], doc, was) if value in doc.el else value
    return f'"{value}"' if len(value) < 160 else f'"{value[:150]}..."'


def _label(field):
    kind, k = field
    return f"input {k[0]}{f' [{k[1]}]' if k[1] else ''}" if kind == "wire" else {"in": "lies in"}.get(kind, k or kind)


def changes(old: Full, new: Full) -> list[str]:
    """Lines that say how to get from the old version to the new one. uids are those of the new one, removed objects have those of the old."""
    a, b = Doc(old), Doc(new)
    was = align(b, a)
    out = []
    copies = lambda e, d: e.tag == "Tunnel" and d.up[e.get("uid")].tag in FRAME and not any(r for _, r in reads(e))
    for u, e in a.el.items():
        if u not in b.el and not copies(e, a):
            out.append(f"- {name(e, a, was)}" + _wired(e, a, was))
    for u, e in b.el.items():
        if u not in a.el:
            if not copies(e, b):
                p = b.up[u]
                at = "" if p.tag == "VI" or e.tag == "Tunnel" or e.tag in FRAME else f", in {name(p, b)}"
                out.append(f"+ {name(e, b)}{at}" + _wired(e, b, {}))
            continue
        x, y = fields(a.el[u], a), fields(e, b)
        for k in [*y, *(k for k in x if k not in y)]:
            if x.get(k) != y.get(k) and (x.get(k) or y.get(k) or k[0] == "is"):
                out.append(f"~ {name(e, b)}: {_label(k)} {_say(k, x.get(k), a, was)} -> {_say(k, y.get(k), b, {})}")
    skip = lambda p: re.search(r"linkcheck|window|paneflags|pane=|status=", p) or (m := re.search(r'uid="(\d+)"', p)) and not (m[1] in a.el and m[1] in b.el)
    sa, sb = ([p for p in d.settings if not skip(p)] for d in (a, b))
    out += [f"- {p}" for p in sa if p not in sb] + [f"+ {p}" for p in sb if p not in sa]
    return out


def changed(old: Full, new: Full) -> tuple[list[str], int]:
    """(the uids in the new version of what is new or different there, how many objects of the old one are gone)"""
    a, b = Doc(old), Doc(new)
    align(b, a)
    copies = lambda e, d: e.tag == "Tunnel" and d.up[e.get("uid")].tag in FRAME and not any(r for _, r in reads(e))
    found = [u for u, e in b.el.items() if e.tag != "VI" and not copies(e, b) and (u not in a.el or fields(a.el[u], a) != fields(e, b))]
    return found, sum(u not in b.el and not copies(e, a) for u, e in a.el.items())


def _wired(e, doc, was):
    d = fields(e, doc)
    said = [f"{_label(k)} <- {_say(k, v, doc, was)}" for k, v in d.items() if k[0] == "wire" and v]
    if e.tag in ("Constant", "Control", "Indicator"):
        said.insert(0, f"{(e.get('type') or '')[:60]} {_say(('is', 'value'), e.get('value') or '', doc, was)}")
    return f" ({'; '.join(said)})" if said else ""


# ---- three-way -------------------------------------------------------------------------------------------------------

def merge(base: Full, ours: Full, theirs: Full) -> tuple[Full, list[str]]:
    b, o, t = Doc(base), Doc(ours), Doc(theirs)
    first = align(b, t)
    known = set(b.el) & set(t.el)
    new = {old: now for now, old in align(o, b, reserved=t.el).items()}
    top = max(int(u) for d in (b, o, t) for u in d.el if u.isdigit())
    for n, u in enumerate([u for u in t.el if u not in known], 1):
        own = first.get(u, u)                  # the uid it had, when ours has that one too and it is new there
        if own in o.el and own not in b.el and own not in t.el and own not in new.values():
            new[u] = own
        elif u in new.values():
            new[u] = str(top + n)
    t.rename(new)
    known = {new.get(u, u) for u in known}
    # What ours and theirs both added, the same way: one object. Everything else new in theirs gets a free uid.
    align(o, t, known=known, reserved=b.el)
    clash, side = [], {"base": b, "ours": o, "theirs": t}
    tell = lambda e, d, text: clash.append(f"{name(e, d)}: {text}")

    out = Doc(o.text())
    mine = {u: fields(e, o) for u, e in o.el.items()}
    was = {u: fields(e, b) for u, e in b.el.items()}
    new = {u: fields(e, t) for u, e in t.el.items()}
    merged = dict(mine)
    touched = lambda u, now: any(now[u].get(k) != was[u].get(k) for k in {**now[u], **was[u]} if k[0] != "outputs")

    # removed by theirs
    for u in [u for u in b.el if u not in t.el and u in o.el]:
        e = out.el.get(u)
        if e is None:
            continue
        inside = [x.get("uid") for x in o.el[u].iter()]
        if changed := [x for x in inside if x not in b.el or touched(x, mine)]:
            if not any(x.get("uid") in b.el and x.get("uid") not in t.el for x in _above(o, u)):
                tell(o.el[u], o, "theirs removed it, ours changed " + ("it" if changed == [u] else ", ".join(name(o.el[x], o) for x in changed[:3])) + ". Kept")
            continue
        out.up[u].remove(e)
        for x in list(e.iter()):
            if x.get("uid") in t.el:                   # theirs took it out first; _rebuild() puts it where it went
                out.up[x.get("uid")].remove(x) if x is not e else None
                out.root.append(x)
        gone = {x.get("uid") for x in e.iter()}
        for x in gone:
            merged.pop(x, None)
        out.index()

    # added or changed by theirs
    for u, e in t.el.items():
        if u not in b.el and u not in o.el:
            p = t.up[u].get("uid")
            if p not in out.el:
                if p in t.el and p in b.el:
                    tell(e, t, f"theirs added it inside {name(t.el[p], t)}, which ours removed. Left out")
                continue
            put = ET.Element(e.tag, dict(e.attrib))
            put.text = e.text
            before = [x.get("uid") for x in t.el[p]]
            before = [x for x in before[:before.index(u)] if x in out.el and out.up.get(x) is out.el[p]]
            out.el[p].insert(list(out.el[p]).index(out.el[before[-1]]) + 1 if before else 0, put)
            out.el[u], out.up[u] = put, out.el[p]
            merged[u] = new[u]
            continue
        if u in b.el and u not in o.el:
            if touched(u, new) and not (e.tag == "Tunnel" and t.up[u].tag in FRAME):
                tell(e, t, "ours removed it, theirs changed it: " + "; ".join(
                    f"{_label(k)} {_say(k, was[u].get(k), b, {})} -> {_say(k, new[u].get(k), t, {})}" for k in new[u] if new[u][k] != was[u].get(k) and k[0] != "outputs") + ". Left out")
            continue
        if u not in out.el:
            continue
        x, y, z = was.get(u, {}), mine[u], new[u]
        result = {}
        for k in [*y, *(k for k in z if k not in y)]:
            v = y.get(k)
            if z.get(k) != y.get(k) and z.get(k) != x.get(k):
                if y.get(k) == x.get(k) and u in b.el:
                    v = z.get(k)
                else:
                    tell(o.el[u], o, f"{_label(k)}: " + ", ".join(
                        f"{n} {_say(k, f.get(k), side[n], {})}" for n, f in (("base", x), ("ours", y), ("theirs", z)) if n != "base" or u in b.el))
            if v is not None:
                result[k] = v
        merged[u] = result

    _rebuild(out, merged, (o, t), tell)
    out.settings = _settings(b, o, t, out, clash)
    return out.text(), clash


def _above(doc, u):
    while u in doc.up:
        yield doc.up[u]
        u = doc.up[u].get("uid")


def _rebuild(out, merged, sources, tell):
    """Write the merged fields into the elements, then put right what depends on several of them."""
    spelled = {}
    for d in reversed(sources):
        for u, e in d.el.items():
            for k, r in _numbered(pairs(e.get("outputs"))).items():
                if r:
                    spelled[u, k] = r
    for u, e in list(out.el.items()):
        f = merged[u]
        home = f.get(("in", ""))
        if home and home in out.el and out.up[u].get("uid") != home and u not in {x.get("uid") for x in _above(out, home)} | {home}:
            out.up[u].remove(e)
            out.el[home].append(e)
            out.up[u] = out.el[home]
            e.set("uid_parent", home)
        for k in [k for k in e.attrib if k not in ("uid", "uid_parent", "inputs", "outputs") + SINK + SOURCE and (e.tag, k) not in (("Tunnel", "_id"), ("VI", "_name"))]:
            if ("is", k) not in f:
                del e.attrib[k]
        for (kind, k), v in f.items():
            if kind == "is":
                e.set(k, v)
        ins = [(k, r) for (kind, k), r in f.items() if kind == "wire"]
        for (kk, _), r in ins:
            if kk in SINK:
                e.set(kk, r)
        called = {k: a for d in reversed(sources) if u in d.el for k, (a, _) in _inputs(d.el[u]).items()}
        ins = [(called.get(k, k[0]), r) for k, r in ins if k[0] not in SINK]
        if ins:
            e.set("inputs", join(ins))
        else:
            e.attrib.pop("inputs", None)
    _tunnels(out, sources, tell)
    for e in out.root.iter():
        for k in SINK:
            if e.get(k) and e.get(k).partition(".")[0] not in out.el:
                tell(e, out, f"{k} is read from an object that was removed. Not wired")
                e.set(k, "")
        ins = pairs(e.get("inputs"))
        for i, (a, r) in enumerate(ins):
            if r and r.partition(".")[0] not in out.el:
                d = next(d for d in sources if r.partition(".")[0] in d.el)
                tell(e, out, f"input {a} comes from {name(d.el[r.partition('.')[0]], d)}, which the other side removed. Not wired")
                ins[i] = (a, "")
        if ins:
            e.set("inputs", join(ins))
    used = {r for e in out.root.iter() for _, r in reads(e)}
    for u, e in out.el.items():
        if (names := merged.get(u, {}).get(("outputs", ""))) is not None:
            e.set("outputs", join((k[0], r if (r := spelled.get((u, k), "")) in used else "") for k in _numbered((n, 0) for n in names.split(",")) if names))
        for k in SOURCE:
            if any(k in d.el[u].attrib for d in sources if u in d.el):
                wire = next((d.el[u].get(k) for d in sources if u in d.el and d.el[u].get(k)), "")
                e.set(k, wire if wire in used else "")
    for kind in ("conIdx", "_name"):
        seen = {}
        for e in out.root.iter():
            if e.tag in ("Control", "Indicator") and e.get(kind):
                first = seen.setdefault(e.get(kind), e)
                if first is not e and not any(first.get("uid") in d.el and e.get("uid") in d.el and d.el[first.get("uid")].get(kind) == d.el[e.get("uid")].get(kind) for d in sources):
                    tell(e, out, f"has the same {'connector terminal' if kind == 'conIdx' else 'name'} \"{e.get(kind)}\" as {name(first, out)}")


def _tunnels(out, sources, tell):
    """Number the tunnels again, and give every frame its copy of each one."""
    out.index()
    twin = {}
    for d in reversed(sources):
        for group in d.twins.values():
            outer = [t.get("uid") for t in group if d.up[t.get("uid")].tag not in FRAME]
            twin |= {t.get("uid"): outer[0] for t in group if outer}
    top = max(int(u) for u in out.el if u.isdigit())
    for s in list(out.root.iter()):
        outer, used = [t for t in s if t.tag == "Tunnel"], set()
        if s.tag in FRAME or not outer:
            continue
        for t in outer:
            side = t.get("_id").rstrip("0123456789")
            n = t.get("_id")
            while n in used:
                n = f"{side}{int(re.sub(r'[^0-9]', '', n) or 0) + 1}"
            used.add(n)
            t.set("_id", n)
        for f in [c for c in s if c.tag in FRAME]:
            have = {}
            for t in [t for t in f if t.tag == "Tunnel"]:
                owner = next((x for x in outer if x.get("uid") == twin.get(t.get("uid"))), None)
                if owner is None:
                    f.remove(t)
                else:
                    t.set("_id", owner.get("_id"))
                    have[owner.get("uid")] = t
            for x in outer:
                if x.get("uid") not in have:
                    top += 1
                    if x.get("_id").startswith("Out"):
                        t = ET.Element("Tunnel", _id=x.get("_id"), uid=str(top), uid_parent=f.get("uid"), inputs="value:")
                        tell(f, out, f"one side added this frame, the other added tunnel {x.get('_id')} {x.get('uid')}. Give it a value in this frame")
                    else:
                        t = ET.Element("Tunnel", _id=x.get("_id"), uid=str(top), uid_parent=f.get("uid"), outputs="value:")
                    f.insert(0, t)
    out.index()


def _settings(b, o, t, out, clash):
    """The `<?lvmcp ...?>` lines: three-way too. Window position, link dates and what was not found on this machine are
    those of ours."""
    key = lambda p: (p.split()[1], *re.findall(r'\b(?:uid|name)="([^"]*)"', p)[:1])
    x, y, z = ({key(p): p for p in d.settings} for d in (b, o, t))
    res = []
    for k in [*y, *(k for k in z if k not in y)]:
        if len(k) > 1 and k[1].isdigit() and k[1] not in out.el:
            continue
        v = y.get(k)
        if z.get(k) != y.get(k) and z.get(k) != x.get(k) and k[0] not in ("linkcheck", "window") and "status=" not in (y[k] if k in y else z[k]):
            if y.get(k) == x.get(k):
                v = z.get(k)
            elif k[0] == "booleans" and k in z and k in y:           # lists of names
                v = y[k]
                names = lambda p, a: set(m[1].split("|")) if (m := re.search(rf'\b{a}="([^"]*)"', p or "")) else set()
                for a in re.findall(r'\b(\w+)="', v):
                    was, mine, new = (names(d.get(k), a) for d in (x, y, z))
                    now = "|".join(sorted((mine | new) - (was - mine) - (was - new) - {""}))
                    v = re.sub(rf'\b{a}="[^"]*"', lambda m: f'{a}="{now}"', v)
            else:
                clash.append(f"setting: ours {(y.get(k) or GONE)[:200]}, theirs {(z.get(k) or GONE)[:200]}")
        if v:
            res.append(v)
    return res
