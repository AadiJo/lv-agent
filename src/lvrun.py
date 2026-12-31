"""Run a VI with given inputs, and tell what came out and what went over its wires."""
import json
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import lvfile
import lvsession
import lvtext
from lvfile import CACHE, Fail, beside, drop
from lvsession import Session
from lvtext import Full


def run(vi: Path, inputs: list[str], probes: list[str], seconds: float, png: Path | None = None) -> tuple[str, dict]:
    """Run the VI with `inputs`, each CONTROL=VALUE with the value as JSON or plain text: (how it ended, the values of its
    indicators by name, and under "probe UID.OUTPUT" all that went over each wire of `probes`). `png` gets a picture of
    the panel as it was at the end. A VI that still runs after `seconds` is read and then stopped."""
    full = lvfile.read(vi)
    root = lvtext.parse(full)
    controls, outputs = ([_plain(e.get("_name")) for e in root.iter(t)] for t in ("Control", "Indicator"))
    charts = {_plain(e.get("_name")): e.get("type") for e in root.iter("Indicator") if e.get("style") == "graph21717"}
    values = {}
    for a in inputs:
        k, eq, x = a.partition("=")
        if not eq or k not in controls:
            raise Fail(f"no control '{k}'. Controls: {', '.join(controls) or 'none'}")
        try:
            values[k] = json.loads(x)
        except ValueError:
            values[k] = x
    log = CACHE / "probe.txt"
    tapped = _probe(full, probes) if probes else None
    target, tap = vi, vi.with_name("lv-tap.vi")
    with Session() as lv:
        if e := lv.errors(vi):
            raise Fail("broken, not run:\n  " + "\n  ".join(e))
        try:
            if tapped is not None:  # a copy with the taps runs instead, next to the original so that its subVIs are found
                target = beside(vi, "probe")
                log.unlink(missing_ok=True)
                shutil.copyfile(lvsession.helper_vi("tap", LOG=str(log).replace("\\", r"\5C").replace(":", r"\3A")), tap)
                lvfile.compose(tapped, target)
                if e := lv.errors(target):
                    raise Fail("LabVIEW refuses the copy with the probes, not run:\n  " + "\n  ".join(e))
            end, got = lv.run(target, values, outputs, charts, seconds, png)
        finally:
            if probes:
                lv.release()
                drop(target)
                drop(tap)
        # read before the session ends: the next lv command that probes writes the same file
        seen = re.findall(r"^@@(\d+) (\d+)\r?\n(.*?)(?=^@@\d+ \d+\r?$|\Z)", log.read_text(encoding=lvfile.ANSI, newline="") if probes and log.exists() else "", re.S | re.M)
    for n, p in enumerate(probes):
        got[f"probe {p}"] = [lvsession.value(x) for i, _, x in seen if int(i) == n]
    return end, got


_plain = lambda s: re.sub(r"\\([0-9A-F]{2})", lambda m: chr(int(m[1], 16)), s)


def _probe(full: Full, probes) -> Full:
    """The document with a tap on each probed wire: Flatten To XML into lv-tap.vi, on the diagram the wire starts on."""
    root = lvtext.parse(full)
    parent = {c: e for e in root.iter() for c in e}
    for n, probe in enumerate(probes):
        uid, _, want = probe.partition(".")
        e = next((e for e in root.iter() if e.get("uid") == uid), None)
        if e is None:
            raise Fail(f"no element with uid {uid}. Take it from lv read.")
        outs = lvtext.pairs(e.get("outputs"))
        if e.tag == "Structure" and (count := e.get("count")):
            outs.append(("value", count))
        hit = [(a, b) for a, b in outs if not want or want in (a, _plain(a), (b or "").partition(".")[2])]
        if len(hit) != 1:
            raise Fail(f"probe {probe}: write uid.output, uid {uid} has: {', '.join(_plain(a) for a, _ in outs) or 'no outputs'}")
        name, net = hit[0]
        if not net:
            net = f"{uid}.{name}"
            e.set("outputs", lvtext.join((a, net if a == name else b) for a, b in outs))
        up = parent.get(e, root)
        if e.tag == "Structure" and net == e.get("count"):
            up = e
        elif e.tag in ("Left", "Right"):
            up = parent[up] if e.tag == "Left" else parent[parent[up]]
        elif e.tag == "Tunnel" and (e.get("_id") or "").startswith("Out"):
            up = parent[up]
        at = up.get("uid") or "root"
        new = lambda tag, **kw: ET.SubElement(up, tag, {k.lstrip("_") if k != "_name" else k: v for k, v in kw.items()} | {"uid_parent": at})
        new("Constant", _name="probe", type="string", value=f"{n}", uid=f"{990000 + 3 * n}", outputs=f"value:{990000 + 3 * n}.value")
        new("Node", _name="Flatten To XML", inputs=f"anything:{net}", uid=f"{990001 + 3 * n}", outputs=f"xml string:{990001 + 3 * n}.xml")
        new("Call", target="lv-tap.vi", inputs=f"probe:{990000 + 3 * n}.value,xml:{990001 + 3 * n}.xml", outputs="", uid=f"{990002 + 3 * n}")
    return lvtext.spell(root, lvtext.settings(full))
