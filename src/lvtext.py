"""The text of a VI. It has two forms, and each is a type of its own so that neither is taken for the other.

Full is what the engine reads and writes and what everything here works on: AIXML with each wire, parent and type
spelled out, then the settings that AIXML has no element for, one <?lvmcp ...?> line each. Compact is what an agent
reads and writes: to_compact() leaves out what the document already says elsewhere, from_compact() restores it.

Full passes through from_compact() unchanged, so an agent may mix both forms. What Compact leaves out or shortens:
  uid_parent          dropped, the nesting says it
  outputs="a,b"       an output called `a` on uid 7 is the wire 7.a; only other spellings are written out
  inputs="x:7"        a wire from an element with a single output needs only the uid
  value:7.value       dropped on Control, Constant and Tunnel, which have the one output `value`
  outputs="-"         says that such an element has no output
  in="7"              the one input of an Indicator or Tunnel
  type="$1"           a long type used twice or more, defined once as <Type id="1">
  ctl="../a.ctl"      a typedef, seen from the VI's folder
  <?lvmcp ...?>       the settings are dropped, a write takes them from the VI it replaces
"""
import contextlib
import html
import os
import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import NewType

Full = NewType("Full", str)
Compact = NewType("Compact", str)
Pairs = list[tuple[str, str | None]]

_SETTING = re.compile(r"\s*<\?lvmcp.*?\?>", re.S)


def parse(text: Full) -> ET.Element:
    """The document, without its settings."""
    return ET.fromstring(_SETTING.sub("", text).strip())


def settings(text: Full) -> list[str]:
    """The <?lvmcp ...?> lines: reentrancy, window, pane pattern, link paths."""
    return [s.strip() for s in _SETTING.findall(text)]


def spell(root: ET.Element, settings: Iterable[str] = ()) -> Full:
    """What parse() and settings() took apart, as text again."""
    return Full(ET.tostring(root, encoding="unicode") + "\n" + "\n".join(settings) + "\n")


def elements(root: ET.Element) -> dict[str, ET.Element]:
    """uid -> element"""
    return {u: e for e in root.iter() if (u := e.get("uid"))}


def attr(s: str) -> str:
    """Text for an XML attribute in double quotes."""
    return html.escape(s, quote=False).replace('"', "&quot;")


def pairs(text: str | None) -> Pairs:
    """'x:7.v,error in:' -> [(x, 7.v), (error in, '')]. Names escape their own , and : as \\2C and \\3A."""
    return [(name, wire if colon else None) for name, colon, wire in (p.partition(":") for p in text.split(","))] if text else []


def join(pairs: Iterable[tuple[str, str | None]]) -> str:
    return ",".join(a if b is None else f"{a}:{b}" for a, b in pairs)


def _walk(el, parent=None):
    yield el, parent
    for c in el:
        yield from _walk(c, el)


def _outs(root):
    """uid -> wire names it produces, read from a fully spelled document."""
    d = {}
    for e in root.iter():
        for _, ref in pairs(e.get("outputs")):
            if ref:
                uid, _, name = ref.partition(".")
                d.setdefault(uid, []).append(name)
    return d


def to_compact(text: Full, vi: Path) -> Compact:
    """What an agent reads. Typedef paths become relative to the VI's folder."""
    def rel(m):
        path = m[1].replace(r"\5C", "\\")
        with contextlib.suppress(ValueError):
            short = os.path.relpath(path, vi.parent).replace("\\", "/")
            if len(short) < len(path):
                return f'ctl="{short}"'
        return f'ctl="{path}"'.replace("\\", "/")
    return Compact(re.sub(r'ctl="([^"]+)"', rel, pack(text)))


def from_compact(text: Compact, vi: Path) -> Full:
    if m := re.search(r"array(?:\.\d)?\{array", text):
        raise ValueError(f"'{m[0]}...': LabVIEW has no array of arrays. Two dimensions are array.2{{double}}, value [[1,2],[3,4]].")
    full = lambda m: 'ctl="' + os.path.normpath(vi.parent / m[1].replace(r"\5C", "\\")).replace("\\", r"\5C") + '"'
    return Full(re.sub(r'ctl="([^"]+)"', full, _unpack(text)))


def pack(text: Full) -> str:
    """The compact form before its typedef paths are made relative. Two spellings of the same code come out equal."""
    root = parse(text)
    outs = _outs(root)
    uids = Counter(e.get("uid") for e in root.iter() if e.get("uid"))
    short = {u for u, n in outs.items() if len(n) == 1 and uids[u] == 1}
    ref = lambda r: r.partition(".")[0] if r and r.partition(".")[0] in short else r
    types = Counter(e.get("type") for e in root.iter() if len(e.get("type") or "") > 40)
    ids = {t: str(i + 1) for i, t in enumerate(t for t, n in types.items() if n > 1)}
    for e, p in list(_walk(root)):
        u = e.get("uid")
        if p is not None and e.get("uid_parent") == (p.get("uid") or "root"):
            del e.attrib["uid_parent"]
        if (o := e.get("outputs")) is not None:
            if o == f"value:{u}.value" and _is_source(e, p):
                del e.attrib["outputs"]
            else:
                # one output without a name would leave "", which reads as no output: that one stays spelled out
                e.set("outputs", join((a, None) if b == f"{u}.{a}" else (a, b) for a, b in pairs(o)) or o)
        elif _is_source(e, p):
            e.set("outputs", "-")
        if (i := e.get("inputs")) is not None:
            new = [(a, ref(b)) for a, b in pairs(i)]
            if e.tag in ("Indicator", "Tunnel") and len(new) == 1 and new[0][0] == "value" and new[0][1]:
                del e.attrib["inputs"]
                e.set("in", new[0][1])
            else:
                e.set("inputs", join(new))
        if e.get("type") in ids:
            e.set("type", "$" + ids[e.get("type")])
    for n, (t, i) in enumerate(ids.items()):
        el = ET.Element("Type", id=i)
        el.text = t
        root.insert(n, el)
    ET.indent(root, " ")
    return ET.tostring(root, encoding="unicode").replace(" />", "/>") + "\n"


def _unpack(text: Compact) -> Full:
    root = parse(Full(text))
    types = {}
    for t in root.findall("Type"):
        types["$" + t.get("id")] = t.text.strip()
        root.remove(t)
    for e, p in list(_walk(root)):
        u = e.get("uid")
        if p is not None and e.get("uid_parent") is None:
            e.set("uid_parent", p.get("uid") or "root")
        if e.get("type") in types:
            e.set("type", types[e.get("type")])
        if (o := e.get("outputs")) == "-":
            del e.attrib["outputs"]
        elif o is not None:
            e.set("outputs", join((a, f"{u}.{a}" if b is None else b) for a, b in pairs(o)))
        elif _is_source(e, p):
            e.set("outputs", f"value:{u}.value")
        if (i := e.attrib.pop("in", None)) is not None:
            e.set("inputs", f"value:{i}")
    outs = _outs(root)
    for e in root.iter():
        for k in ("selectin", "maxin"):
            if len(outs.get(e.get(k), ())) == 1:
                e.set(k, f"{e.get(k)}.{outs[e.get(k)][0]}")
        if i := e.get("inputs"):
            new = []
            for a, b in pairs(i):
                if b and "." not in b:
                    if len(outs.get(b, ())) != 1:
                        raise ValueError(f"{e.tag} uid {e.get('uid')} input '{a}': wire '{b}' is ambiguous or unknown, "
                                         f"write uid.output (uid {b} has: {', '.join(outs.get(b, ())) or 'no outputs'})")
                    b = f"{b}.{outs[b][0]}"
                new.append((a, b))
            e.set("inputs", join(new))
    return spell(root, settings(Full(text)))


def _is_source(e, p):
    """Does this element produce `value` unless it says otherwise? A tunnel of a loop does. A structure with
    several diagrams lists a tunnel twice: Out* produces on the structure, In* produces inside each diagram."""
    if e.tag != "Tunnel":
        return e.tag in ("Control", "Constant")
    side = (e.get("_id") or "")[:2]
    inner = lambda x: x.tag == "Diagram" or x.tag.endswith("Frame")
    if p is not None and inner(p):
        return side != "Ou"
    if p is not None and any(map(inner, p)):
        return side != "In"
    return True
