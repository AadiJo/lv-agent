# -*- coding: utf-8 -*-
"""Shared helpers for reading and writing pylabview bundles without LabVIEW.

A pylabview bundle is a MAIN xml (the RSRC catalogue, VCTP type table among it), a front-panel
heap FPHb.xml, a block-diagram heap BDHb.xml and a handful of binary sidecars. Heap objects
point at types with <typeDesc>TypeID(n)</typeDesc>, where n is a HEAP type id:

    heap TypeID n  --DTHP IndexShift-->  consolidated index  --VCTP TopLevel-->  flat TypeDesc

and a flat TypeDesc points at its children by FLAT id. `TypeTree` resolves all of that into one
self-contained element so a part can travel between VIs; `TypeTable` does the reverse when a VI
is composed.
"""
import contextlib
import copy
import functools
import hashlib
import json
import struct
import os
import re
import subprocess
import sys
import zlib
import xml.etree.ElementTree as ET

import viread

# scripts\aixml-pylabview since 2026-10-12 (experiments\aixml-without-grpc before), so REPO is the
# source checkout - or, shipped, the folder holding the exe, scripts\, docs\ and pylabview\
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
PARTS_VARIABLE = "LABVIEWMCP_AIXML_PARTS"


def _pylabview_cmd():
    """The launcher of the bundle this interpreter belongs to - the server runs the composer with
    the bundled python.exe - else the shipped layout's pylabview\\ or a checkout's runtime."""
    for d in (os.path.dirname(sys.executable), os.path.join(REPO, "pylabview"),
              os.path.join(REPO, "tools", "pylabview", "runtime")):
        if os.path.exists(os.path.join(d, "pylabview.cmd")):
            return os.path.join(d, "pylabview.cmd")
    return os.path.join(REPO, "tools", "pylabview", "runtime", "pylabview.cmd")


PYLABVIEW_CMD = _pylabview_cmd()


_LABVIEW_ROOT = re.compile(r"[A-Za-z]:[\\/](?:[^\\/]*[\\/])*?National Instruments[\\/]LabVIEW [^\\/]+[\\/]")
_ABSOLUTE_FILE = re.compile(r"[A-Za-z]:[\\/](?:[^\\/\"<>]*[\\/])*?([^\\/\"<>]+?\.(?:vim?|vit|ctl|xml|llb|lvclass|lvlib))\b",
                            re.IGNORECASE)


def portable_source(text):
    """A part's PROVENANCE as it ships: the LabVIEW installation as `<labview>\\`, any other
    absolute path cut to its file name - a donor in %TEMP% or a scratch folder is nobody else's
    path, and the parts are published with the code since 2026-10-12. Only provenance goes
    through this; a path that is DATA in a part is never touched."""
    text = _LABVIEW_ROOT.sub(lambda m: "<labview>\\", text)
    return _ABSOLUTE_FILE.sub(lambda m: m.group(1), text)


def own_parts():
    """The folder of the composer's OWN tables - hotpoints, event codes, property and refnum
    names, learned from what LabVIEW does - as opposed to the donor parts `--parts` names, which
    may be harvested elsewhere and carry none of them. They ship beside the code, in parts\\, since
    2026-10-12 (the user's decision: the release carries everything the backend needs)."""
    for d in (os.path.join(HERE, "parts"), os.environ.get(PARTS_VARIABLE, "")):
        if d and os.path.isdir(d):
            return d
    return os.path.join(HERE, "parts")

TYPEID_RE = re.compile(r"TypeID\((\d+)\)")

# The five bytes Windows-1252 leaves undefined; Windows maps each to the C1 control of the same
# number, and so does NI's AIXML export.
_CP1252_HOLES = {0x81, 0x8D, 0x8F, 0x90, 0x9D}


def value_text(b):
    """A string VALUE's bytes - a constant, a default, a case item - as NI's export writes them:
    Windows-1252, the five undefined bytes as U+0081 ... U+009D. Measured 2026-10-15 over the cached
    NI exports: 0xD1 is `Ñ` and 0xFF `ÿ` there (MacRoman, which this code used until then, gives
    `—` and `ˇ`), cp1252's own characters (`€`, `—`, ...) occur, and so do U+0081/8D/8F/90/9D.
    It is the station's code page as LabVIEW stores strings; this station's is 1252."""
    try:
        return b.decode("cp1252")
    except UnicodeDecodeError:
        return "".join(chr(x) if x in _CP1252_HOLES else bytes([x]).decode("cp1252") for x in b)


def flattened_bytes(text):
    """A `Type="Bin"` class or library property (NI.LVClass.ParentClassLinkInfo, NI.Lib.Icon) as
    the bytes it stands for: LabVIEW's 6-bit encoding, one character per 6 bits, offset 0x21, most
    significant bits first - LvClass.Decode in the server. Text already XML-unescaped; whitespace
    skipped."""
    out, bits, held = bytearray(), 0, 0
    for ch in text or "":
        if ch.isspace():
            continue
        bits = ((bits << 6) | ((ord(ch) - 0x21) & 0x3F)) & 0xFFFF
        held += 6
        if held >= 8:
            held -= 8
            out.append((bits >> held) & 0xFF)
    return bytes(out)


def parent_link_info(text):
    """NI.LVClass.ParentClassLinkInfo -> (parent class NAME, flattened PTH0 path bytes or None),
    or (None, None). A class file written before the plain-text Parent item (LabVIEW 2019 and
    older, issue #177) carries its ONE parent only here: the record spells the qualified name,
    owning library first, so the parent is the LAST .lvclass name (LvClass.Ancestors); a PTH0
    path to its file follows - `<vilib>` first for an absolute one, "" per level up for one
    relative to the class file (measured on LabVIEW 2026's Pane Relief Main UI.lvclass and MGI's
    Special Monitor.lvclass)."""
    data = flattened_bytes(text)
    names = re.findall(rb"[\w \-.()]{2,}\.lvclass", data)
    if not names:
        return None, None
    p = data.find(b"PTH0")
    path = None
    if p >= 0 and p + 8 <= len(data):
        path = data[p:p + 8 + int.from_bytes(data[p + 4:p + 8], "big")]
    return names[-1].decode("latin-1"), path


def value_bytes(s):
    """The inverse of value_text, for the composer."""
    try:
        return s.encode("cp1252")
    except UnicodeEncodeError:
        return b"".join(bytes([ord(c)]) if ord(c) in _CP1252_HOLES else c.encode("cp1252") for c in s)


def lv_text(s):
    """Authored TEXT as pylabview has to be handed it so that LabVIEW on Windows shows `s`.
    pylabview encodes heap text as MacRoman (the skeleton's Encoding), LabVIEW reads the bytes in
    the station's code page, 1252 - so `s` goes to CP1252 bytes first and those bytes are handed
    over as the MacRoman characters that encode to them. Until 2026-11-19 the text went in as it
    was: a ring item `0503 0000h – Toggle bit` showed as `0503 0000h Ð Toggle bit` (the en dash is
    MacRoman 0xD0, CP1252 `Ð`), `Größe 5 °C` as `Grš§e 5 ¡C` - measured by NI's own export of a
    composed ring, a user's report. The reader undoes the same mapping (vi2aixml.heap_text). A
    character CP1252 lacks keeps its compatibility form (NFKD), else becomes `?`. Only for text
    from the document: a donor part's quoted string is already in this form (and may be binary)."""
    if not s:
        return s
    try:
        return value_bytes(s).decode("mac_roman")
    except UnicodeEncodeError:
        pass
    import unicodedata
    out = []
    for ch in s:
        alt = ch
        for cand in (ch, {"−": "-"}.get(ch) or unicodedata.normalize("NFKD", ch), "?"):
            try:
                value_bytes(cand)
                alt = cand
                break
            except UnicodeEncodeError:
                continue
        out.append(alt)
    return value_bytes("".join(out)).decode("mac_roman")


def pylv_to_text(s):
    """The inverse of lv_text: text pylabview rendered as MacRoman, read as the CP1252 LabVIEW on
    Windows wrote. A string MacRoman cannot hold is returned as it is."""
    if not s:
        return s
    try:
        return value_text(s.encode("mac_roman"))
    except UnicodeEncodeError:
        return s


def _pylabview_argv():
    """How to start pylabview. The bundle's own python.exe on readRSRC.py, exactly what
    pylabview.cmd runs - NOT through `cmd /c`: cmd.exe re-parses the command line, so a path
    holding `&` (`Controls\\Path&Icon.ctl` in the LabVIEW Icon Editor, 2026-10-15) was split
    there into two commands. Only a layout without that pair falls back to the launcher."""
    here = os.path.dirname(PYLABVIEW_CMD)
    python = os.path.join(here, "python.exe")
    script = os.path.join(here, "app", "pylabview", "readRSRC.py")
    if os.name != "nt":
        # macOS and Linux cannot run the bundle's python.exe (a checkout still carries it) and
        # have no cmd: readRSRC.py runs in the interpreter running the composer (measured on
        # LabVIEW 2026 Q3 for macOS, 2026-11-29).
        return [sys.executable, script]
    if os.path.exists(python) and os.path.exists(script):
        return [python, script]
    return ["cmd", "/c", PYLABVIEW_CMD]


def _pylabview_env():
    """The environment pylabview starts in. On Windows the bundle's python314._pth puts `app` on
    the module path; another interpreter does not read that file, so PYTHONPATH names it."""
    if os.name == "nt":
        return None
    env = dict(os.environ)
    app = os.path.join(os.path.dirname(PYLABVIEW_CMD), "app")
    env["PYTHONPATH"] = os.pathsep.join(x for x in (app, env.get("PYTHONPATH")) if x)
    return env


def _kill_tree(p):
    """End pylabview and what it started. taskkill takes the whole tree on Windows; elsewhere
    pylabview is started without a shell, so the process itself is all there is."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    else:
        p.kill()


def run_pylabview(args, timeout=120):
    # subprocess.run's own timeout kills only cmd.exe: the python grandchild keeps the pipes open
    # and the second communicate() then waits for ever - a coverage run hung 7 minutes on one
    # vi.lib VI that way (2026-10-10). Kill the whole tree instead.
    p = subprocess.Popen(_pylabview_argv() + args, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         env=_pylabview_env())
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        out, err = p.communicate()
        raise RuntimeError("pylabview timed out after %d s: %s" % (timeout, " ".join(args)))
    return p.returncode, out + err


def _failure_text(out, limit):
    """pylabview's output for an error message: its own SyntaxWarnings dropped (LVheap.py:1757
    filled the whole tail of 6 of 11 failures in the vi.lib sweep, 2026-11-08, hiding the cause)
    and the LAST `Error:` line put first, so a truncated message still names it."""
    lines = out.splitlines()
    keep, skip = [], False
    for ln in lines:
        if "SyntaxWarning" in ln:
            skip = True          # the warning and the source line it quotes after it
            continue
        if skip and ln.startswith((" ", "\t")):
            continue
        skip = False
        keep.append(ln)
    errs = [ln for ln in keep if ln.startswith("Error:") or re.match(r"\w+Error: ", ln)]
    text = "\n".join(keep)[-limit:]
    return (errs[-1] + " | " + text) if errs else text


# lv-agent patch: the files of a bundle stay in memory, see Taken. The native reader (viread.py) makes them. A VI that it
# cannot read goes to pylabview, and what pylabview makes of it is kept on disk: that depends on the VI's bytes, its file
# name and pylabview itself, and a compose or a read meets the same VIs again and again.
KEEP_MB = 300


def _kept_folder():
    """The folder of the kept bundles. What else the engine keeps between processes lies beside it."""
    base = os.environ.get("LABVIEWMCP_CACHE_DIR") or os.path.join(os.path.expanduser("~"), ".labviewmcp", "cache")
    return os.path.join(base, "bundles")


@functools.lru_cache(None)
def _kept_bundles():
    """(The folder of the kept bundles, what this pylabview is)."""
    app = os.path.join(os.path.dirname(PYLABVIEW_CMD), "app", "pylabview")
    with os.scandir(app) as files:
        stamp = sorted((f.name, f.stat().st_size, f.stat().st_mtime_ns) for f in files if f.name.endswith(".py"))
    return _kept_folder(), repr(stamp).encode()


@functools.lru_cache(None)
def _drop_old_bundles(folder):
    """Once per process that adds a bundle: the ones not used for longest go when there are more than KEEP_MB."""
    with os.scandir(folder) as files:
        files = sorted(((f.stat().st_mtime_ns, f.stat().st_size, f.path) for f in files), reverse=True)
    total = 0
    for _, size, path in files:
        total += size
        if total > KEEP_MB << 20:
            with contextlib.suppress(OSError):
                os.remove(path)


def _keep_bundle(kept, files):
    head = json.dumps([(name, len(data)) for name, data in files.items()]).encode()
    os.makedirs(os.path.dirname(kept), exist_ok=True)
    part = "%s.%d" % (kept, os.getpid())
    with open(part, "wb") as f:
        f.write(zlib.compress(b"\n".join([head, b"".join(files.values())]), 1))
    os.replace(part, kept)
    _drop_old_bundles(os.path.dirname(kept))


def _take_bundle(kept):
    """The files of the kept bundle, None when there is none."""
    try:
        with open(kept, "rb") as f:
            head, data = zlib.decompress(f.read()).split(b"\n", 1)
    except (OSError, ValueError, zlib.error):
        return None
    files, at = {}, 0
    for name, size in json.loads(head):
        files[name] = data[at:at + size]
        at += size
    with contextlib.suppress(OSError):
        os.utime(kept)
    return files


class Taken(str):
    """The path of a bundle's main XML, as extract() returns it, with the files of the bundle in memory."""
    files: dict  # file name -> its bytes or a viread.Icon

    @classmethod
    def at(cls, main_xml, files):
        taken = cls(main_xml)
        taken.files = files
        return taken

    def write(self, folder=None):
        """Put the files in the bundle's folder, or in another one."""
        folder = folder or os.path.dirname(self)
        for name, data in self.files.items():
            with open(os.path.join(folder, name), "wb") as f:
                f.write(data.png() if isinstance(data, viread.Icon) else data)


def bundle_file(main_xml, name):
    """The bytes of one file of a bundle, from memory or, when main_xml is an ordinary path, from its folder."""
    if isinstance(main_xml, Taken):
        if name not in main_xml.files:
            raise FileNotFoundError(name)
        return main_xml.files[name]
    with open(os.path.join(os.path.dirname(main_xml), name), "rb") as f:
        return f.read()


_IN_MEMORY = False


@contextlib.contextmanager
def in_memory():
    """Meanwhile extract() does not write the files it has in memory. For work that takes bundles only through Bundle and
    bundle_file(), not from the folder."""
    global _IN_MEMORY
    before, _IN_MEMORY = _IN_MEMORY, True
    try:
        yield
    finally:
        _IN_MEMORY = before


NOWHERE = "<memory>"  # the folder of a bundle that has none


def extract(vi_path, out_dir=None, timeout=120):
    """VI -> bundle in out_dir, see in_memory() for one that is not written there. Returns the main xml path.
    lv-agent patch: with no out_dir the bundle is a Taken with no folder at all, whoever reads the VI."""
    name = os.path.basename(vi_path)
    if out_dir is None:
        with open(vi_path, "rb") as f:
            return taken(f.read(), name, vi_path, timeout)
    os.makedirs(out_dir, exist_ok=True)
    main = os.path.join(out_dir, os.path.splitext(name)[0] + ".xml")
    files = kept = None
    if os.path.isfile(vi_path):
        with open(vi_path, "rb") as f:
            data = f.read()
        files = viread.read(data, os.path.splitext(name)[0])
        if files is None and not os.listdir(out_dir):
            folder, stamp = _kept_bundles()
            kept = os.path.join(folder, hashlib.sha1(b"\0".join([stamp, name.encode("utf-8", "replace"), data])).hexdigest())
            files = _take_bundle(kept)
    if files is not None:
        bundle = Taken.at(main, files)
        if not _IN_MEMORY:
            bundle.write()
        return bundle
    code, out = run_pylabview(["-x", "-i", vi_path, "-m", main], timeout=timeout)
    if code != 0 or not os.path.exists(main):
        raise RuntimeError("extract failed for %s: %s" % (vi_path, _failure_text(out, 2000)))
    if kept:
        with contextlib.suppress(OSError):
            _keep_bundle(kept, {name: bundle_file(main, name) for name in os.listdir(out_dir)})
    return main


def taken(data, name, vi_path=None, timeout=120):
    """lv-agent patch: the bundle of the VI with these bytes and this file name, as a Taken with no folder. `vi_path` is
    the file that holds the bytes, when there is one. Nothing is written, unless pylabview has to read the VI."""
    import tempfile
    stem = os.path.splitext(name)[0]
    files = viread.read(data, stem)
    if files is None:
        folder, stamp = _kept_bundles()
        kept = os.path.join(folder, hashlib.sha1(b"\0".join([stamp, name.encode("utf-8", "replace"), data])).hexdigest())
        files = _take_bundle(kept)
        if files is None:
            with tempfile.TemporaryDirectory(prefix="lvheap_") as tmp:
                if vi_path is None:
                    vi_path = os.path.join(tmp, "in", name)
                    os.mkdir(os.path.dirname(vi_path))
                    with open(vi_path, "wb") as f:
                        f.write(data)
                out = os.path.join(tmp, "out")
                os.mkdir(out)
                main = os.path.join(out, stem + ".xml")
                code, said = run_pylabview(["-x", "-i", vi_path, "-m", main], timeout=timeout)
                if code != 0 or not os.path.exists(main):
                    raise RuntimeError("extract failed for %s: %s" % (vi_path, _failure_text(said, 2000)))
                files = {one: bundle_file(main, one) for one in os.listdir(out)}
            with contextlib.suppress(OSError):
                _keep_bundle(kept, files)
    return Taken.at(os.path.join(NOWHERE, stem + ".xml"), files)


def pack(bundle, changed=None, timeout=120):
    """lv-agent patch: the bytes of the VI that a Taken makes, with the trees of `changed`, {file name: root element}, in
    the place of the files of those names. A changed tree must hold what an XML file can: it is not written and read
    again. No compiled code goes back, see rebuild(). Nothing is written, unless pylabview has to do the work."""
    import lvpack
    import tempfile
    changed = changed or {}
    name = os.path.basename(bundle)

    def tree(one):
        return changed[one] if one in changed else ET.XML(bundle.files[one])
    main = tree(name)
    if (code := main.find("VICD")) is not None:
        main.remove(code)
    try:
        return lvpack.pack(main, bundle.files.__getitem__, tree)
    except lvpack.Unknown:
        pass
    with tempfile.TemporaryDirectory(prefix="lvheap_") as tmp:
        bundle.write(tmp)
        for one, root in {**changed, name: main}.items():
            ET.ElementTree(root).write(os.path.join(tmp, one), encoding="utf-8", xml_declaration=True)
        vi = os.path.join(tmp, "new.vi")
        rebuild(os.path.join(tmp, name), vi, timeout)
        with open(vi, "rb") as f:
            return f.read()


def rebuild(main_xml, vi_path, timeout=120):
    """`timeout`: the caller's budget - a fixed 120 s failed a large cluster VI whose call had
    180 s to spend (a field report of 2026-11-28); the composer passes --rebuild-timeout."""
    # lv-agent patch: no compiled code goes back. pylabview writes VICD 32 bytes too long and LabVIEW dies loading it,
    # and code from before the edit would run the old values. LabVIEW compiles the VI again when it opens it.
    main = ET.parse(main_xml)
    if (code := main.getroot().find("VICD")) is not None:
        main.getroot().remove(code)
        main.write(str(main_xml), encoding="utf-8", xml_declaration=True)  # a Taken has a write() of its own
    # lv-agent patch: lvpack gives the same bytes about 50 times faster. What it does not know goes to pylabview.
    import lvpack
    folder = os.path.dirname(main_xml)

    def sidecar(name):
        with open(os.path.join(folder, name), "rb") as f:
            return f.read()
    try:
        data = lvpack.pack(main.getroot(), sidecar, lambda name: ET.parse(os.path.join(folder, name)).getroot())
    except lvpack.Unknown:
        pass
    else:
        with open(vi_path, "wb") as f:
            f.write(data)
        return ""
    code, out = run_pylabview(["-c", "-m", main_xml, "-i", vi_path], timeout=timeout)
    if code != 0 or not os.path.exists(vi_path):
        raise RuntimeError("rebuild failed: %s" % _failure_text(out, 3000))
    return out


class Bundle:
    """Read-only view of an extracted bundle: main tree, both heaps, the type chain. NEVER save
    `main` back: its types are rewritten for reading (numbered refnums and sets/maps inline,
    labels decoded), which pylabview cannot write - a file route that saved it produced VIs
    LabVIEW refused to load (2026-12-10). Edit a fresh ET.parse of the main XML instead, or
    write the type table anew through TypeTable.vctp_section as pylv-set-representation does."""

    def __init__(self, main_xml, collections=True):
        self.main_xml = main_xml
        self.main = ET.XML(bundle_file(main_xml, os.path.basename(main_xml)))
        self.fp = self._heap("FPHb")
        self.bd = self._heap("BDHb")
        vctp = self.main.find("VCTP/Section")
        self.flat = [td for td in vctp if td.tag == "TypeDesc"]
        for td in self.flat:
            # labels and enum items as LabVIEW wrote them (CP1252), not as pylabview rendered the
            # bytes (MacRoman) - the inverse of lv_text, which vctp_section applies when a type
            # goes back out. Before the collections, which decode their raw label themselves.
            for e in td.iter():
                if e.get("Label"):
                    e.set("Label", pylv_to_text(e.get("Label")))
                if e.tag == "EnumLabel" and e.text:
                    e.text = pylv_to_text(e.text)
        if collections:
            # the reader's view AND the composer's since issue #140: TypeTable writes a Map or Set
            # back as its raw descriptor with the ids of the VI being composed. Until then the
            # composer copied a callee's map as it stood - a sidecar File of the CALLEE's bundle -
            # and the rebuild died with FileNotFoundError on <callee>_VCTP_td*.bin
            self._collections()
            self._numbered_refnums()
        for td in self.flat:
            # a type still RAW names the file it came from, so a composer that cannot carry it
            # into another VI says WHICH callee (issue #140)
            if td.get("Format") == "bin" and td.get("File"):
                td.set("_origin", os.path.basename(main_xml)[:-4] + ".vi")
        self.toplevel = {int(t.get("Index")): int(t.get("FlatTypeID"))
                         for t in vctp.find("TopLevel")}
        dthp = self.main.find("DTHP/Section/TypeDescSlice")
        self.index_shift = int(dthp.get("IndexShift")) if dthp is not None else 0

    def _collections(self):
        """SET and MAP types (0x73, 0x74), which pylabview keeps raw (patch ref-family-non-refnum-raw):
        their bytes are the element's index into this flat list - a map a count and then the key's
        and the value's - and a Pascal label. Rewritten here as Type="Set"/"Map" with TypeID
        children, so tree() inlines them like any other container; measured on NI's Set and Map
        Collection examples, whose export writes set{string} and map{string.word,uint64.count}
        where the reader said ?115 and ?116 (2026-11-06)."""
        for td in self.flat:
            kind = {"115": "Set", "116": "Map"}.get(td.get("Type"))
            if kind is None or not td.get("File"):
                continue
            try:
                b = bundle_file(self.main_xml, td.get("File"))
            except OSError:
                continue
            if kind == "Set" and len(b) >= 2:
                idx, pos = [int.from_bytes(b[0:2], "big")], 2
            elif kind == "Map" and len(b) >= 6:
                idx, pos = [int.from_bytes(b[2:4], "big"), int.from_bytes(b[4:6], "big")], 6
            else:
                continue
            if any(i >= len(self.flat) for i in idx):
                continue
            td.set("Type", kind)
            td.set("Format", "inline")
            if td.get("HasLabel") == "1" and pos < len(b):
                n = b[pos]
                td.set("Label", b[pos + 1:pos + 1 + n].decode("cp1252", "replace"))
            for i in idx:
                ET.SubElement(td, "TypeDesc", {"TypeID": str(i)})

    def _numbered_refnums(self):
        """A BARE refnum of a kind pylabview's REFNUM_TYPE does not know (past 34, TDMSFile - the
        TLS configuration is 36), which pylabview keeps raw: the RefType u16 and nothing but the
        Pascal label after it. Rewritten inline as Type="Refnum" RefType="<number>", the form
        TypeTable._numbered_refnum_form writes back out. A raw refnum with anything else in its
        body stays raw - its fields are not known."""
        for td in self.flat:
            if td.get("Type") != "Refnum" or td.get("Format") != "bin" or not td.get("File"):
                continue
            try:
                b = bundle_file(self.main_xml, td.get("File"))
            except OSError:
                continue
            if len(b) < 2:
                continue
            label = None
            if td.get("HasLabel") == "1":
                if len(b) < 3 or len(b) - (3 + b[2]) not in (0, 1):
                    continue
                label = b[3:3 + b[2]].decode("cp1252", "replace")
            elif len(b) != 2:
                continue
            for k in ("Format", "File", "HasLabel"):
                td.attrib.pop(k, None)
            td.set("RefType", str(int.from_bytes(b[0:2], "big")))
            td.set("Format", "inline")
            if label is not None:
                td.set("Label", label)

    def _heap(self, block):
        sec = self.main.find(block + "/Section")
        if sec is None or sec.get("File") is None:
            return None
        return ET.XML(bundle_file(self.main_xml, sec.get("File")))

    def flat_of_heap(self, heap_tid):
        return self.toplevel[self.index_shift + heap_tid - 1]

    def flat_of_consolidated(self, cons):
        return self.toplevel[cons]

    # The READER's hook for linked typedefs: a callable taking a flat TypeDef element and returning
    # the TypeDef as its .ctl on disk holds it now (fully inlined), or None to keep the copy this
    # file embeds. None here - the composer copies a callee's types as they stand.
    typedef_resolver = None

    def tree(self, flat_id, snapshot=False, shared=False):
        """A flat TypeDesc with every child reference inlined, recursively. A reference past
        the end of the list (NI's Set Collection - Word Counting.vi: a set type) comes back as
        an Unknown type, which the reader reports, instead of ending the whole read.

        A linked TYPEDEF comes back as its .ctl defines it when a typedef_resolver is set, unless
        `snapshot`: then as this file embeds it - the type its saved DATA is flattened against.

        lv-agent patch: `shared` gives the one tree that every caller with it gets, which nobody may change: the reader's
        tid_tree. Copying it for each terminal took half of a robot VI's read."""
        if not 0 <= flat_id < len(self.flat):
            return ET.Element("TypeDesc", {"Type": "Unknown", "Format": "inline", "ref.TypeID": str(flat_id)})
        # lv-agent patch: each type is inlined once for each resolver, and the caller gets a copy it may change. A robot
        # VI's 500 terminals inlined the same few types again and again, 32,000 times for one read.
        trees = self.__dict__.get("_trees")
        if trees is None or trees[0] is not self.typedef_resolver:
            trees = self._trees = (self.typedef_resolver, {})
        key = (flat_id, snapshot)
        if key not in trees[1]:
            trees[1][key] = self._inline(self.flat[flat_id], snapshot)
        return trees[1][key] if shared else _clone(trees[1][key])

    def _inline(self, src, snapshot=False):
        if not snapshot and self.typedef_resolver is not None and src.get("Type") == "TypeDef":
            disk = self.typedef_resolver(src, self._inline(src, True))
            if disk is not None:
                return disk
        out = ET.Element("TypeDesc", {k: v for k, v in src.attrib.items()})
        for child in src:
            if child.tag != "TypeDesc":
                out.append(_clone(child))
                continue
            if child.get("TypeID") is not None:
                # lv-agent patch: a new top for the reference's own attributes, over the children of the shared tree.
                # What this returns goes into the cache of tree(), which nobody changes; deep copies of each level
                # made a robot VI's types 30 times as many elements to copy.
                shared = self.tree(int(child.get("TypeID")), snapshot, shared=True)
                sub = ET.Element(shared.tag, shared.attrib)
                sub.text = shared.text
                sub.extend(list(shared))
                for k, v in child.attrib.items():
                    if k != "TypeID":
                        sub.set("ref." + k, v)
                # the REFERENCE's own content - a connector-pane slot's <ThrallSources>, which a
                # class method's `obj out` carries beside HasThrall on its Function - belongs to
                # the slot, not to the type it names: kept as ref.<tag> and written back onto the
                # slot by TypeTable._flat_form. Dropped, a composed caller's Function said
                # HasThrall="13" with no sources, and LabVIEW warned "How could we have read more
                # bytes than the size of the thrall map?" (a class property node, 2026-11-24)
                for c in child:
                    if "ref." + c.tag in REF_CONTENT:
                        sub.set("ref." + c.tag, c.text or "")
                out.append(sub)
            else:
                # An INLINE child - a typedef's wrapped type, Nested="True" - has TypeID children
                # of its own, and they index THIS file's flat list too. Copied as they stood, a
                # harvested LVPositionTypeDef.ctl carried its donor's ids for Left and Top into
                # the composed VI, where 2 and 3 were two strings, and the VI loaded broken
                # (2026-10-10, lvbd_graft_paste.xml; 72 of 1167 parts were affected).
                out.append(self._inline(child, snapshot))
        return out

    def heap_type_tree(self, heap_tid, snapshot=False, shared=False):
        return self.tree(self.flat_of_heap(heap_tid), snapshot, shared)


class RawTypeError(Exception):
    """A type the composer cannot write into a VI's type table; aixml2vi reports it as UNSUPPORTED."""


# a type REFERENCE's own child elements, carried on the inlined type as ref.<tag> (Bundle._inline)
REF_CONTENT = ("ref.ThrallSources",)

# Map and Set, as lvheap.Bundle(collections=True) names them, -> the raw type code VCTP holds
COLLECTION_CODES = {"Map": "116", "Set": "115"}


class TypeTable:
    """Builds VCTP for a composed VI: flat types deduplicated, one TopLevel index per use."""

    # Flat 0 is Void; the two connector-pane Function types are allocated by the composer.
    def __init__(self):
        self.flat = []          # list of ET elements in VCTP form (children as TypeID refs)
        self.canon = {}         # canonical string -> flat id
        self.toplevel = []      # list of flat ids; index i -> consolidated i+1
        self.add_flat(ET.Element("TypeDesc", {"Type": "Void", "Format": "inline"}))

    def add_flat(self, el):
        key = ET.tostring(el, encoding="unicode")
        if key in self.canon:
            return self.canon[key]
        self.flat.append(el)
        self.canon[key] = len(self.flat) - 1
        return len(self.flat) - 1

    def register(self, tree):
        """Inlined type tree -> flat id."""
        return self.add_flat(self._flat_form(tree))

    def _flat_form(self, tree):
        if tree.get("Type") in COLLECTION_CODES:
            return self._collection_form(tree)
        if tree.get("Type") == "Refnum" and (tree.get("RefType") or "").isdigit() \
                and not any(c.tag == "TypeDesc" for c in tree):
            return self._numbered_refnum_form(tree)
        if tree.get("Format") == "bin" and tree.get("File"):
            # a type pylabview keeps RAW, copied from a callee's bundle: its bytes name flat ids of
            # THAT file and its sidecar is not in this one - written as it stood, the rebuild died
            # with FileNotFoundError on <callee>_VCTP_td*.bin (issue #140)
            raise RawTypeError("type %s%s%s is stored raw by pylabview and cannot be carried into another VI"
                               % (tree.get("Type"), " %r" % tree.get("Label") if tree.get("Label") else "",
                                  " (from %s)" % tree.get("_origin") if tree.get("_origin") else ""))
        el = ET.Element("TypeDesc", {k: v for k, v in tree.attrib.items()
                                     if not k.startswith("ref.")})
        if "Format" not in el.attrib:
            el.set("Format", "inline")
        for child in tree:
            if child.tag == "TypeDesc" and child.get("Type") is not None and child.get("Nested") != "True":
                fid = self.register(child)
                ref = ET.Element("TypeDesc", {"TypeID": str(fid)})
                for k, v in child.attrib.items():
                    if k in REF_CONTENT:
                        ET.SubElement(ref, k[4:]).text = v
                    elif k.startswith("ref."):
                        ref.set(k[4:], v)
                el.append(ref)
            elif child.tag == "TypeDesc" and child.get("Nested") == "True":
                # A typedef's wrapped type is written INLINE, never as a reference - pylabview's
                # TypeDef reader requires a Type on it and refuses a TypeID - but ITS children are
                # references into this VI's list like any other, so they are registered here.
                el.append(self._flat_form(child))
            else:
                el.append(copy.deepcopy(child))
        return el

    def _collection_form(self, tree):
        """A MAP or SET as VCTP holds it: pylabview cannot parse 0x74/0x73, so the descriptor is a
        raw sidecar - a map u16 2, then the key's and the value's FLAT ids, a set the element's -
        and, when labelled, a Pascal label padded to an even length. Measured on NI's Map and Set
        Collection examples (Word Counting: 0002 0004 0005 + "Map of word to occurrence count:" + 00).
        The bytes stay on the element as `_raw` until vctp_section writes them out."""
        kids = [c for c in tree if c.tag == "TypeDesc"]
        want = 2 if tree.get("Type") == "Map" else 1
        if len(kids) != want:
            raise RawTypeError("a %s type needs %d element type(s), found %d" % (tree.get("Type"), want, len(kids)))
        ids = [self.register(k) for k in kids]
        raw = (struct.pack(">H", 2) if want == 2 else b"") + b"".join(struct.pack(">H", i) for i in ids)
        el = ET.Element("TypeDesc", {"Type": COLLECTION_CODES[tree.get("Type")], "Format": "bin"})
        label = tree.get("Label")
        if label:
            b = label.encode("cp1252", "replace")[:255]
            raw += bytes([len(b)]) + b
            if len(raw) % 2:
                raw += b"\0"
            el.set("HasLabel", "1")
        el.set("_raw", raw.hex())
        return el

    def _numbered_refnum_form(self, tree):
        """A BARE refnum of a kind pylabview's REFNUM_TYPE does not know (it ends at 34, TDMSFile):
        pylabview keeps one it READS raw, and written inline it came out as a descriptor LabVIEW
        refused - `ConstructEltTD(): type code 108 is invalid`, the VI not loaded (a TLS
        configuration, 2026-12-10). Raw as LabVIEW writes it: the RefType u16, then the Pascal
        label padded to an even length - Connect to TLS Server.vi's three TLS configuration
        types read `00 24` + label, nothing between."""
        raw = struct.pack(">H", int(tree.get("RefType")))
        el = ET.Element("TypeDesc", {"Type": "Refnum", "Format": "bin"})
        label = tree.get("Label")
        if label:
            b = label.encode("cp1252", "replace")[:255]
            raw += bytes([len(b)]) + b
            if len(raw) % 2:
                raw += b"\0"
            el.set("HasLabel", "1")
        el.set("_raw", raw.hex())
        return el

    def use(self, flat_id):
        """A new consolidated index pointing at flat_id; returns the consolidated index."""
        self.toplevel.append(flat_id)
        return len(self.toplevel)

    def vctp_section(self, files=None, base=None):
        """VCTP's section. A raw type (a map or set) is put into `files` (name -> bytes) as its sidecar
        <base>_VCTP_tdNNNN.bin, which a VI with one requires."""
        sec = ET.Element("Section", {"Index": "0", "Format": "inline"})
        for i, el in enumerate(self.flat):
            el = copy.deepcopy(el)
            raw = el.attrib.pop("_raw", None)
            if raw is not None:
                if files is None:
                    raise RawTypeError("a raw type (a map, a set, a numbered refnum) needs `files` for its descriptor")
                fn = "%s_VCTP_td%04d_%04d.bin" % (base, i, i)
                files[fn] = bytes.fromhex(raw)
                el.set("File", fn)
                # pylabview reads File before HasLabel - keep its own attribute order
                if el.attrib.pop("HasLabel", None):
                    el.set("HasLabel", "1")
            else:
                # a label or an enum item is authored text: pylabview writes it as MacRoman,
                # LabVIEW reads it in CP1252 (lv_text) - `Code Größe` was `Code Grš§e`
                # until 2026-11-19. A raw type carries its label as CP1252 bytes already.
                for e in el.iter():
                    if e.get("Label"):
                        e.set("Label", lv_text(e.get("Label")))
                    if e.tag == "EnumLabel" and e.text:
                        e.text = lv_text(e.text)
            sec.append(el)
        top = ET.SubElement(sec, "TopLevel")
        for i, fid in enumerate(self.toplevel, 1):
            ET.SubElement(top, "TypeDesc", {"Index": str(i), "FlatTypeID": str(fid)})
        return sec


def type_key(tree):
    """A short human key for a type tree, used to index parts: NumFloat64, Boolean, String..."""
    t = tree.get("Type")
    if t == "MeasureData":
        return "MeasureData." + (tree.get("Flavor") or "")
    if t == "Array":
        # an array part is only reusable as-is for its own element kind (an array constant's
        # element is a frameless object of that kind), so the key carries it: Array.String,
        # Array2.NumFloat64
        dims = len(tree.findall("Dimension"))
        elem = [c for c in tree if c.tag == "TypeDesc"]
        return "Array%s.%s" % (dims if dims > 1 else "", type_key(elem[0]) if elem else "?")
    if t == "Tag":
        return "Tag." + (tree.get("TagType") or "?")
    if t == "FixedPoint" and tree.get("AllocOv") == "1":
        # a fixed-point number WITH its overflow status is another panel object: LabVIEW's control
        # carries part 117 (the overflow LED) where the plain one has 119, and the plain part
        # retyped loaded as "how did we get here without a BDHeap?". Its StdNumMin/Max/Inc are an
        # object (class 551) whose first field LabVIEW writes EMPTY - pylabview wrote it back as one
        # byte until the stdint-empty-field patch (patches.json, 2026-12-10)
        return "FixedPoint.ov"
    if t == "Refnum":
        # a VI Server, VISA, user-event and class refnum are different objects behind one Type:
        # the parts once filed as plain "Refnum" were four kinds under one key (2026-10-10)
        return "Refnum." + (tree.get("RefType") or "?")
    return t


def tag_refnum_class(tree):
    """The CLASS of a user-defined tag refnum (`NIDAQ`, `nisyscfg`, `Variable`) as a PART KEY
    carries it, or None. A `Refnum.UsrDefndTag` is class-specific inside - its tag ddo names the
    class's DLL and its STR section the typeClass - so one class's part cannot serve another, and
    the parts are filed by class beside the generic key (2026-10-27). A key's last segment maps
    `_` back to `.`, so a class holding `.` or a separator would not round-trip through the file
    name and keeps the generic key. ONE implementation: harvest_parts.py files the part with it
    and aixml2vi.py asks for it, and two copies of this rule would drift."""
    name = tree.get("TypeName") or ""
    return name if name and not any(c in name for c in "./\\") else None


def strip_label(tree):
    t = copy.deepcopy(tree)
    t.attrib.pop("Label", None)
    return t


def all_uids(el):
    return [int(e.get("uid")) for e in el.iter() if e.get("uid") is not None]


def renumber(el, alloc, keep_external=()):
    """Give every uid DEFINED in el a fresh number (an element with children or a class is a
    definition; a bare <X uid=".."/> is a reference). References to uids defined inside el are
    rewritten too; references to anything else are left alone. Returns old->new."""
    defined = {}
    for e in el.iter():
        uid = e.get("uid")
        if uid is None:
            continue
        if e.get("class") is not None or len(e) > 0 or e.text:
            if int(uid) not in defined:
                defined[int(uid)] = alloc()
    for e in el.iter():
        uid = e.get("uid")
        if uid is not None and int(uid) in defined:
            e.set("uid", str(defined[int(uid)]))
    return defined


def set_typeids(el, tids):
    """Replace each type reference typeid_elements() finds - a <typeDesc>, a chart's <histTD> -
    in document order with tids[i]. It walked <typeDesc> alone until 2026-10-11, so a histTD kept
    the donor's number whatever the harvest carried."""
    els = typeid_elements(el)
    if len(tids) < len(els):
        # as strict as the loop it replaces, which indexed tids[i]: a part whose type list is
        # shorter than its references was harvested before the reference kind was known
        raise IndexError("%d type references, %d types" % (len(els), len(tids)))
    for e, tid in zip(els, tids):
        e.text = "TypeID(%d)" % tid
    return len(els)


# Heap tags that name a type the object's own data does not decide, and that harvest and compose
# must carry like a typeDesc. A CHART's histTD (its history buffer: a cluster around a 1024-element
# array of the data type) was missing until 2026-10-11: harvested parts lacked its type, the
# composer left the donor's number in place, it named whatever that number was in the new VI (a
# Boolean in the probe), and loading the VI logged "bad mutex verifier in ThMutexDestroy" and hung
# every later COM call. connectorTM, omidTypeDesc and dataTypeDesc are set explicitly where used.
def _clone(e):
    """lv-agent patch: copy.deepcopy of an element whose attributes and text are strings, without its memo, which took
    most of a big read: inlining the types of a robot VI's 500 terminals copied 70,000 elements."""
    out = ET.Element(e.tag, e.attrib)
    out.text, out.tail = e.text, e.tail
    out.extend([_clone(child) for child in e])
    return out


TYPEID_TAGS = ("typeDesc", "histTD")


def typeid_elements(el):
    return [e for e in el.iter() if e.tag in TYPEID_TAGS and e.text and TYPEID_RE.fullmatch(e.text.strip())]


def set_count(el):
    """Bring every elements="N" attribute in el in line with its children."""
    for e in el.iter():
        if e.get("elements") is not None:
            e.set("elements", str(len([c for c in e if c.tag == "SL__arrayElement"])))


def parse_bounds(s):
    return [int(x) for x in s.strip("() ").split(",")]


def fmt_bounds(b):
    return "(%d, %d, %d, %d)" % tuple(b)


def move_to(el, top, left):
    """Move a top-level heap object so its bounds start at (top, left); keep its size."""
    b = el.find("bounds")
    if b is None:
        return
    t, l, bt, r = parse_bounds(b.text)
    b.text = fmt_bounds((top, left, top + (bt - t), left + (r - l)))


def size_of(el):
    b = el.find("bounds")
    if b is None:
        return (0, 0)
    t, l, bt, r = parse_bounds(b.text)
    return (bt - t, r - l)


# The block diagram window's view, in diagram coordinates: pBounds is the region the window
# shows when the VI opens. NI's examples put it round their code; a composed VI kept the
# skeleton's (243, 336, ...) and opened on an empty diagram (the user's screenshot, 2026-10-31).
VIEW_MARGIN = 20


def content_top_left(heap):
    """The top-left of what the top-level diagram shows: nodes, panel terminals, decorations."""
    root = heap.find("root")
    if root is None:
        return None
    tops, lefts = [], []

    def add(text):
        t, l, b, r = parse_bounds(text)
        if b > t or r > l:
            tops.append(t)
            lefts.append(l)

    nodes = root.find("nodeList")
    for node in (nodes if nodes is not None else []):
        if node.get("class") == "sRN":
            terms = node.find("termList")
            for term in (terms if terms is not None else []):
                if term.find("bounds") is not None:
                    add(term.findtext("bounds"))
        elif node.find("bounds") is not None:
            add(node.findtext("bounds"))
    z = root.find("zPlaneList")
    for deco in (z if z is not None else []):
        if deco.get("class") and deco.find("bounds") is not None:
            add(deco.findtext("bounds"))
    return (min(tops), min(lefts)) if tops else None


def view_start(content, size):
    """0, the user's wish, while the code starts within the first quarter of the window;
    otherwise where the code starts - so no code is cut off and none lies out of sight."""
    start = content - VIEW_MARGIN
    return 0 if 0 <= start <= size // 4 else start


def fit_window_view(heap):
    """Put the window's view (pBounds) over the diagram's code, its size kept. True if changed."""
    view = heap.find("pBounds")
    corner = content_top_left(heap)
    if view is None or corner is None:
        return False
    t, l, b, r = parse_bounds(view.text)
    top, left = view_start(corner[0], b - t), view_start(corner[1], r - l)
    text = fmt_bounds((top, left, top + b - t, left + r - l))
    if text == view.text:
        return False
    view.text = text
    return True
