"""Compact AIXML. pack() shortens what the document already says elsewhere, unpack() restores it.

Full AIXML passes through unpack() unchanged, so an agent may mix both forms. The rules:
  uid_parent          dropped, the nesting says it
  outputs="a,b"       an output called `a` on uid 7 is the wire 7.a; only other spellings are written out
  inputs="x:7"        a wire from an element with a single output needs only the uid
  value:7.value       dropped on Control, Constant and Tunnel, which have the one output `value`
  outputs="-"         says that such an element has no output
  in="7"              the one input of an Indicator or Tunnel
  type="$1"           a long type used twice or more, defined once as <Type id="1">
"""
import re
import xml.etree.ElementTree as ET
from collections import Counter

PI = re.compile(r"\s*<\?lvmcp.*?\?>", re.S)


def _pairs(text):
    """'x:7.v,error in:' -> [(x, 7.v), (error in, '')]. Names escape their own , and : as \\2C and \\3A."""
    return [tuple(p.split(":", 1)) if ":" in p else (p, None) for p in text.split(",")] if text else []


def _join(pairs):
    return ",".join(a if b is None else f"{a}:{b}" for a, b in pairs)


def _walk(el, parent=None):
    yield el, parent
    for c in el:
        yield from _walk(c, el)


def _outs(root):
    """uid -> wire names it produces, read from a fully spelled document."""
    d = {}
    for e in root.iter():
        for _, ref in _pairs(e.get("outputs")):
            if ref:
                uid, _, name = ref.partition(".")
                d.setdefault(uid, []).append(name)
    return d


def pack(text, trailers=False):
    tail = PI.findall(text)
    root = ET.fromstring(PI.sub("", text).strip())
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
                e.set("outputs", _join((a, None) if b == f"{u}.{a}" else (a, b) for a, b in _pairs(o)))
        elif _is_source(e, p):
            e.set("outputs", "-")
        if (i := e.get("inputs")) is not None:
            new = [(a, ref(b)) for a, b in _pairs(i)]
            if e.tag in ("Indicator", "Tunnel") and len(new) == 1 and new[0][0] == "value" and new[0][1]:
                del e.attrib["inputs"]
                e.set("in", new[0][1])
            else:
                e.set("inputs", _join(new))
        if e.get("type") in ids:
            e.set("type", "$" + ids[e.get("type")])
    for n, (t, i) in enumerate(ids.items()):
        el = ET.Element("Type", id=i)
        el.text = t
        root.insert(n, el)
    ET.indent(root, " ")
    out = ET.tostring(root, encoding="unicode").replace(" />", "/>")
    return out + ("\n" + "\n".join(p.strip() for p in tail) if trailers else "") + "\n"


def unpack(text):
    tail = PI.findall(text)
    root = ET.fromstring(PI.sub("", text).strip())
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
            e.set("outputs", _join((a, f"{u}.{a}" if b is None else b) for a, b in _pairs(o)))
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
            for a, b in _pairs(i):
                if b and "." not in b:
                    if len(outs.get(b, ())) != 1:
                        raise ValueError(f"{e.tag} uid {e.get('uid')} input '{a}': wire '{b}' is ambiguous or unknown, "
                                         f"write uid.output (uid {b} has: {', '.join(outs.get(b, ())) or 'no outputs'})")
                    b = f"{b}.{outs[b][0]}"
                new.append((a, b))
            e.set("inputs", _join(new))
    return ET.tostring(root, encoding="unicode") + "\n" + "\n".join(p.strip() for p in tail) + "\n"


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
