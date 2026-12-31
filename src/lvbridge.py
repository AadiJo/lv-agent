"""The VI through which lv reaches LabVIEW on Linux, where there is no ActiveX. LabVIEW runs it when it starts: it listens
on this computer only, and does for each request one thing that LabVIEW's own VI Server offers. lvlinux talks to it.

A request is six strings, each with its length before it (4 bytes, big endian): the token, the operation, and four
arguments. The answer is four: LabVIEW's error code (4 bytes), what it says about it, and two results. A reference
travels as its 4 bytes. LabVIEW keeps it for as long as the bridge runs, or until "close".
"""
import itertools
from collections.abc import Callable
from pathlib import Path

import lvfile
import lvtext
from lvtext import Compact

ERROR = "cluster{bool.status,int32.code,string.source}"
Wires = dict[str, str]                          # the arguments of an operation, in every type that one needs them
Frame = Callable[["_Text", Wires], tuple[str, str, str]]  # writes its nodes, and gives the wires (result, result, error)


class _Text:
    """The elements of the VI as they are written, each with a uid of its own."""

    def __init__(self):
        self.lines: list[str] = []
        self._uids = itertools.count(100)

    def uid(self) -> str:
        return str(next(self._uids))

    def put(self, line: str) -> None:
        self.lines.append(line)

    def constant(self, kind: str, value: str = "") -> str:
        u = self.uid()
        self.put(f'<Constant type="{kind}" uid="{u}" value="{lvtext.attr(value)}"/>')
        return u

    def node(self, name: str, inputs: str, outputs: str, more: str = "") -> str:
        u = self.uid()
        self.put(f'<Node _name="{name}" {more} uid="{u}" inputs="{lvtext.attr(inputs)}" outputs="{lvtext.attr(outputs)}"/>')
        return u

    def cast(self, wire: str, kind: str) -> str:
        return self.node("Type Cast", f"x:{wire},type:{self.constant(kind)}", "*(type *) &x")

    def path(self, wire: str) -> str:
        return self.node("String To Path", f"string:{wire}", "path")

    def text(self, wire: str) -> str:
        return self.node("Path To String", f"path:{wire}", "string")

    def true(self, wire: str) -> str:
        """Is this argument not empty?"""
        return self.node("Not Equal To 0?", f"x:{self.node('String Length', f'string:{wire}', 'length')}", "x != 0?")

    def invoke(self, kind: str, ref: str, method: str, inputs: str = "", outputs: str = "") -> str:
        return self.node("Invoke Node", f"reference:{ref},error in (no error):" + (inputs and "," + inputs),
                         "reference out:,error out" + (outputs and "," + outputs), f'target="{method}" type="{{LV.{kind}}}"')

    def get(self, kind: str, ref: str, name: str) -> str:
        return self.node("Property Node", f"reference:{ref},error in (no error):", f"reference out:,error out,{name}",
                         f'type="{{LV.{kind}}}" fields="read+{name}"')

    def set(self, kind: str, ref: str, name: str, wire: str) -> str:
        return self.node("Property Node", f"reference:{ref},error in (no error):,{name}:{wire}", "reference out:,error out",
                         f'type="{{LV.{kind}}}" fields="write+{name}"')


def _operations() -> dict[str, Frame]:
    """Every operation: its name, and what it does with a: a reference, and b, c, d: text."""
    ops: dict[str, Frame] = {}
    vi = lambda t, w: t.cast(w["a"], "ref{LV.VI}")
    app = lambda t, w: t.cast(w["a"], "ref{LV.Application}")

    def plain(method, inputs=None):
        """A method of a VI that gives nothing back."""
        def frame(t, w):
            n = t.invoke("VI", vi(t, w), method, inputs(t, w) if inputs else "")
            return "", "", f"{n}.error out"
        return frame

    def main(t, w):
        """The main application: what a Property Node without a reference is about."""
        n = t.node("Property Node", "reference:,error in (no error):", "reference out,error out,Application\\3AName",
                   'type="{LV.Application}" fields="read+Application\\3AName"')
        return t.cast(f"{n}.reference out", "string"), "", f"{n}.error out"
    ops["main"] = main

    def opened(t, w):
        n = t.node("Open VI Reference", f"application reference (local):{app(t, w)},vi path:{t.path(w['b'])},error in (no error):", "vi reference,error out")
        p = t.get("VI", f"{n}.vi reference", "VI Path")
        return t.cast(f"{n}.vi reference", "string"), t.text(f"{p}.VI Path"), f"{n}.error out"
    ops["open"] = opened

    def closed(t, w):
        n = t.node("Close Reference", f"reference:{vi(t, w)},error in (no error):", "error out")
        return "", "", n
    ops["close"] = closed

    def read(t, w):
        n = t.invoke("VI", vi(t, w), "Get Control Value", f"Control Name:{w['b']}", "Get Control Value,Type Descriptor")
        return f"{n}.Get Control Value", t.cast(f"{n}.Type Descriptor", "string"), f"{n}.error out"
    ops["get"] = read

    ops["set"] = plain("Set Control Value", lambda t, w: f"Control Name:{w['b']},Type Descriptor:{t.cast(w['c'], 'array{int16}')},Flattened Data:{w['d']}")
    ops["run"] = plain("Run VI", lambda t, w: f"Wait until done:{t.true(w['b'])},Auto Dispose Ref:")
    ops["abort"] = plain("Abort VI")
    ops["revert"] = plain("Revert VI")
    ops["save"] = plain("Save.Instrument")
    ops["copy"] = plain("Save.Instrument", lambda t, w: f"Path to saved file:{t.path(w['b'])},Save a Copy:{t.constant('bool', 'true')},Without Diagram:")
    ops["show"] = plain("FP.Open", lambda t, w: f"Activate:{t.constant('bool', 'false')},State:{t.cast(w['b'], 'uint32')}")
    ops["hide"] = plain("FP.Close")
    ops["print"] = plain("Print.VI To HTML", lambda t, w: ",".join((
        f"HTML File Path:{t.path(w['b'])}", f"Append?:{t.constant('bool', 'false')}", f"Format:{t.constant('uint32', '1')}",
        f"Image Format:{t.constant('uint32', '0')}", f"Image Depth:{t.constant('uint32', '24')}", f"Image Directory:{t.path(w['c'])}")))

    def fixed(name):
        """A property whose value has a fixed size: its bytes."""
        def frame(t, w):
            n = t.get("VI", vi(t, w), name)
            return t.cast(f"{n}.{name}", "string"), "", f"{n}.error out"
        return frame

    def put(name, kind):
        def frame(t, w):
            return "", "", t.set("VI", vi(t, w), name, t.cast(w["b"], kind) if kind != "string" else w["b"])
        return frame
    window = "Front Panel Window\\3A"
    ops["state"], ops["panel"] = fixed("Execution\\3AState"), fixed(window + "State")
    ops["bounds"], ops["origin"] = fixed(window + "Panel Bounds"), fixed(window + "Origin")
    ops["bounds="] = put(window + "Panel Bounds", "cluster{int16.left,int16.top,int16.right,int16.bottom}")
    ops["origin="] = put(window + "Origin", "cluster{int16.Horizontal,int16.Vertical}")
    ops["description="] = put("VI Description", "string")

    def loaded(t, w):
        n = t.get("Application", app(t, w), "Application\\3AExported VIs In Memory")
        return t.node("Flatten To XML", f"anything:{n}.Application\\3AExported VIs In Memory", "xml string"), "", f"{n}.error out"
    ops["loaded"] = loaded

    def project(t, w):
        n = t.invoke("Application", app(t, w), "Project.Open", f"Path:{t.path(w['b'])}", "Project")
        p = t.get("Project", f"{n}.Project", "Application")
        return t.cast(f"{n}.Project", "string"), t.cast(f"{p}.Application", "string"), f"{n}.error out"
    ops["project"] = project
    return ops


def _document(token: str, port: Path) -> str:
    """The text of the VI."""
    t = _Text()
    ops = _operations()
    t.put('<VI _name="bridge.vi" description="Does what lv asks for over a local connection.">')
    words = {k: t.constant("string", v) for k, v in (("token", token), ("host", "127.0.0.1"), ("port", str(port)), ("none", ""))}
    zero, forever, six = t.constant("int32", "0"), t.constant("int32", "-1"), t.constant("int32", "6")
    # as text the address is refused with error 54, "ill-formed", in 2026 Q3 on Linux
    here = t.node("String To IP", f"name:{words['host']}", "net address")
    listen = t.node("TCP Create Listener", f"service name:,port:{t.constant('uint16', '0')},timeout ms (25000):,error in (no error):,net address:{here}",
                    "listener ID,port,error out")
    said = t.node("Number To Decimal String", f"number:{listen}.port,width (-):", "decimal integer string")
    t.node("Write to Text File", f"file (use dialog):{t.path(words['port'])},text:{said},error in:{listen}.error out,prompt (Choose or enter file path):", "refnum out:,cancelled:,error out:")

    def tunnels(wires: dict[str, str]) -> dict[str, str]:
        got = {}
        for n, (k, wire) in enumerate(wires.items(), 1):
            got[k] = t.uid()
            t.put(f'<Tunnel _id="In{n}" uid="{got[k]}" in="{wire}"/>')
        return got
    t.put(f'<Structure _name="While Loop" count="" uid="{t.uid()}" label="one connection per turn">')
    o = tunnels({"listener": f"{listen}.listener ID", "token": words["token"], "forever": forever, "six": six, "zero": zero, "none": words["none"]})
    wait = t.node("TCP Wait On Listener", f"listener ID in:{o['listener']},resolve remote address (T):{t.constant('bool', 'false')},timeout ms (wait forever\\3A -1):{o['forever']},error in (no error):",
                  "connection ID,listener ID out:,remote address:,remote port:,error out")
    t.put(f'<Structure _name="While Loop" count="" uid="{t.uid()}" label="one request per turn">')
    i = tunnels({"conn": f"{wait}.connection ID", "token": o["token"], "forever": o["forever"], "six": o["six"], "none": o["none"]})
    fields = t.uid()
    t.put(f'<Structure _name="For Loop" uid="{t.uid()}" count="" maxin="{i["six"]}" label="six strings">')
    f = tunnels({"conn": i["conn"], "forever": i["forever"]})
    size = t.node("TCP Read", f"connection ID:{f['conn']},bytes to read:{t.constant('int32', '4')},timeout ms (25000):{f['forever']},error in (no error):,mode (standard):",
                  "connection ID out,data out,error out")
    data = t.node("TCP Read", f"connection ID:{size}.connection ID out,bytes to read:{t.cast(f'{size}.data out', 'int32')},timeout ms (25000):{f['forever']},error in (no error):{size}.error out,mode (standard):",
                  "connection ID out:,data out,error out:")
    t.put(f'<Tunnel _id="Out1" uid="{fields}" mode="index" in="{data}.data out"/>')
    t.put("</Structure>")
    arg = {k: t.node("Index Array", f"array:{fields},index:{t.constant('int32', str(n))}", "element") for n, k in enumerate(("token", "op", "a", "b", "c", "d"))}
    known = t.node("Equal?", f"x:{arg['token']},y:{i['token']}", "x = y?")
    op = t.node("Select", f"t:{arg['op']},s:{known},f:{i['none']}", "s? t\\3Af")
    t.put(f'<Structure _name="Case Structure" selectin="{op}" uid="{t.uid()}">')
    names = ("a", "b", "c", "d")
    outer = [(n, arg[k]) for n, k in enumerate(names, 1)]
    for n, wire in outer:
        t.put(f'<Tunnel _id="In{n}" uid="{t.uid()}" in="{wire}"/>')
    ops_and_rest: list[tuple[str, Frame]] = [*ops.items(), ("", lambda t, w: ("", "", ""))]
    for name, frame in ops_and_rest:
        t.put(f'<CaseFrame selector="{lvtext.attr(chr(34) + name + chr(34)) if name else "Default"}" selectout="" uid="{t.uid()}">')
        w = {}
        for n, k in enumerate(names, 1):
            w[k] = t.uid()
            t.put(f'<Tunnel _id="In{n}" uid="{w[k]}"/>')
        one, two, err = frame(t, w)
        for n, wire in enumerate((one or t.constant("string"), two or t.constant("string"), err or t.constant(ERROR, "[false,0,]")), 1):
            t.put(f'<Tunnel _id="Out{n}" uid="{t.uid()}" in="{wire}"/>')
        t.put("</CaseFrame>")
    out = [t.uid() for _ in range(3)]
    for n, u in enumerate(out, 1):
        t.put(f'<Tunnel _id="Out{n}" uid="{u}"/>')
    t.put("</Structure>")
    why = t.node("Unbundle By Name", f"input cluster:{out[2]}", "code,source", 'fields="code,source"')
    parts = [t.cast(f"{why}.code", "string"), f"{why}.source", out[0], out[1]]
    pieces = [p for part in parts for p in (t.cast(t.node("String Length", f"string:{part}", "length"), "string"), part)]
    answer = t.node("Concatenate Strings", ",".join(f"string:{p}" for p in pieces), "concatenated string")
    sent = t.node("TCP Write", f"connection ID:{i['conn']},data in:{answer},timeout ms (25000):,error in (no error):", "connection ID out:,bytes written:,error out")
    failed = t.node("Unbundle By Name", f"input cluster:{sent}.error out", "status", 'fields="status"')
    done = t.node("Or", f"x:{t.node('Not', f'x:{known}', '.not. x?')},y:{failed}", "x .or. y?")
    t.put(f'<Condition uid="{t.uid()}" value="stop" inputs="value:{done}"/>')
    over = t.uid()  # the wire out of the loop makes the close wait for its end
    t.put(f'<Tunnel _id="Out1" uid="{over}" in="{i["conn"]}"/>')
    t.put("</Structure>")
    t.node("TCP Close Connection", f"connection ID:{over},abort (F):,error in (no error):", "connection ID out:,error out:")
    t.put(f'<Condition uid="{t.uid()}" value="stop" inputs="value:{t.constant("bool", "false")}"/>')
    t.put("</Structure>")
    t.put("</VI>")
    return "\n".join(t.lines)


def compose(vi: Path, token: str, port: Path) -> None:
    """Write the bridge as a VI that runs when it is opened. It writes the number of its port to the file `port`."""
    lvfile.compose(lvtext.from_compact(Compact(_document(token, port)), vi), vi)
    with lvfile.opened(vi) as f:
        execution = f.main.find("LVSR/Section/Execution")
        assert execution is not None
        execution.set("RunOnOpen", "1")
        f.save()
