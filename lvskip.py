"""Which files a search can leave out, from their bytes alone: reading a VI takes about 0.3 s, looking through its bytes
takes well under a millisecond.

A text that lv reads is made of three things. (1) What is in the file itself, or in a file whose types, terminals or
class names the reader takes over. (2) Words that the reader knows: XML names, and tables such as the names of functions
and properties. (3) Numbers. So a file can be left out when a phrase that the pattern needs is in none of the files behind
its text, and nothing that the reader knows holds it. A phrase is letters with single spaces between them, "stop button".
Each case that this module cannot judge counts as a possible hit.

`bench/skips.py` checks this with the phrases in the texts of a whole project."""
import functools
import html
import importlib.machinery
import itertools
import os
import re
import stat
import struct
import types
import zlib
from collections.abc import Callable, Iterable, Iterator
from re import _constants as op    # pyright: ignore[reportAttributeAccessIssue]
from re import _parser             # pyright: ignore[reportAttributeAccessIssue]
from typing import NamedTuple

import lvkept
from lvfile import CACHE, ENGINE, HERE, VENDOR

APP = VENDOR / "tools" / "pylabview" / "runtime" / "app"
PYLABVIEW = APP / "pylabview"
# Constants that the reader writes directly before or after a text, without a character in between ("Num" + name). A
# pattern can match over such a joint, so only the rest of its word has to be in a file.
BEFORE = ("Num Array array c parm graph callByRefNode Void table yet stdGraph x installation caller m p ProbePoint ZL RunProc"
          " Z ff DCO").lower().split()
# The same with a space in between: words that the reader puts before a name, units, and a tag before its first attribute.
BEFORE += [f"{w} " for w in ("Error disabled fixed IrDA Bluetooth s m kg Call CaseFrame Condition Constant Control Diagram FixedConst"
                             " FreeLabel Indicator Left Node Right ShiftReg Structure Tunnel Type Typedef VI").lower().split()]
AFTER = "i Z waveform E CA P FA HA EA GA PP IA s".lower().split()
HEX = "abcdef"                  # numbers have these letters, and \0A, one character of the file, can touch what follows
# A-Z as a-z, with the dotless i of the Mac character set, which the pattern's "i" matches too. Each kind of white space as
# a space, XML makes one of a line end. The rest is no letter.
PLAIN = bytes(c + 32 if 65 <= c <= 90 else 105 if c == 0xF5 else c if 97 <= c <= 122
              else 32 if chr(c).isspace() or c == 0xCA else 10 for c in range(256))
FOLD = str.maketrans({"\u0130": "i", "\u0131": "i", "\u017f": "s", "\u212a": "k"})
PHRASE = re.compile("[a-z]+(?: [a-z]+)*")
VALUE = re.compile(r'(?<!"nodeName"): "(?:[^"\\]|\\.)*"')
AIXML = re.compile('aixml="([^"]*)"')


# ---- what a pattern needs ---------------------------------------------------------------------------------------

def _needs(items: Iterable) -> Iterator[set[str]]:
    """Sets of phrases for a parsed pattern. Each match holds at least one phrase of every set."""
    run = ""
    for kind, arg in [*items, (None, None)]:
        if kind is op.LITERAL and chr(arg).isascii() and chr(arg).isalpha():
            run += chr(arg).lower()
            continue
        if kind is op.LITERAL and chr(arg) == " " and run:
            run = run.rstrip() + " "
            continue
        if run:
            yield {run.rstrip()}
        run = ""
        if kind is op.SUBPATTERN:
            yield from _needs(arg[3])
        elif kind is op.ATOMIC_GROUP:
            yield from _needs(arg)
        elif kind in (op.MAX_REPEAT, op.MIN_REPEAT, op.POSSESSIVE_REPEAT) and arg[0] > 0:
            yield from _needs(arg[2])
        elif kind is op.BRANCH:
            # one phrase of each alternative, the longest says the most
            ways = [max((s for s in _needs(way) if len(s) == 1), key=lambda s: len(min(s)), default=None) for way in arg[1]]
            if all(ways):
                yield set().union(*filter(None, ways))


def core(phrase: str, reader: str) -> str | None:
    """What has to be in a file for this phrase to be in its text: the phrase, or the rest of it when a constant can stand
    beside that. None when the reader can write it by itself. `reader`: what reader_phrases() gives."""
    shortest = phrase
    for start in range(len(phrase) + 1):
        if start and not any(b.endswith(phrase[:start]) for b in BEFORE) and not (start == 1 and phrase[0] in HEX):
            continue
        for end in range(len(phrase), start - 1, -1):
            if end < len(phrase) and not any(a.startswith(phrase[end:]) for a in AFTER):
                continue
            part = phrase[start:end].strip()
            if len(part) < 3 or not part.strip(HEX + " ") or "\n" * (start > 0) + part + "\n" * (end < len(phrase)) in reader:
                return None
            shortest = min(shortest, part, key=len)
    return shortest


def _cores(phrase: str, reader: str) -> list[str]:
    """Everything that has to be in a file for this phrase: its core, else those of its words."""
    if c := core(phrase, reader):
        return [c]
    return [c for word in phrase.split() if (c := core(word, reader))]


def _constants(code: types.CodeType, names: bool) -> Iterator[str]:
    """The texts in a module's constants in lower case, without the text that only documents it. `names`: those of its
    classes and their members too."""
    import dis
    docs = {code.co_consts[0]} if code.co_flags & 0x4000000 else set()      # CO_HAS_DOCSTRING, a function
    if "__doc__" in code.co_names:                                          # a module or a class stores it
        docs = {a.argval for a, b in itertools.pairwise(dis.get_instructions(code)) if b.opname == "STORE_NAME" and b.argval == "__doc__"}
    todo: list[object] = [c for c in code.co_consts if not isinstance(c, str) or c not in docs]
    if names and "__qualname__" in code.co_names:
        todo += [*code.co_names, code.co_name]
    while todo:
        c = todo.pop()
        if isinstance(c, (str, bytes)):
            yield (c if isinstance(c, str) else c.decode("latin1")).lower()
        elif isinstance(c, (tuple, frozenset)):
            todo += c
        elif isinstance(c, types.CodeType):
            yield from _constants(c, names)


def known() -> str:
    """Every phrase that the reader can write without finding it in a file, one per line. Kept until lv itself changes."""
    kept, stamp = CACHE / "phrases.txt", str(lvkept.own())
    try:
        made_by, _, phrases = kept.read_text(encoding="utf8").partition("\n")
        if made_by == stamp:
            return phrases
    except (OSError, ValueError):
        pass
    written = []
    own = [HERE / f"{m}.py" for m in ("lvtext", "lvfile", "lvproject")]
    for f in [*own, *ENGINE.glob("*.py"), *(m for m in PYLABVIEW.glob("*.py") if m.name != "LVcode.py")]:   # that names machine code
        code = importlib.machinery.SourceFileLoader(f.stem, str(f)).get_code(f.stem)
        if isinstance(code, types.CodeType):
            written += (" ".join(c.split()) for c in _constants(code, names=f.parent == PYLABVIEW))     # it writes the names of classes and enum members
    named = "\n".join(written)
    for f in [t for d in (ENGINE, ENGINE / "parts", APP, VENDOR / "docs") for t in (*d.glob("*.tsv"), *d.glob("*.json"))]:
        if f.name.lower() in named:                                         # else no code reads it
            table = f.read_text(encoding="utf8", errors="replace")
            # of this one the reader uses only the names. The rest is long types with examples in them ("Motorola").
            written.append((VALUE.sub("", table) if f.name == "vi-server-props.json" else table).lower())
    for f in (ENGINE / "parts").glob("tnode__*.xml"):                       # vi2aixml.template_names
        written += AIXML.findall(f.read_text(encoding="utf8", errors="replace").lower())
    phrases = "\n".join(sorted(set(PHRASE.findall(re.sub(" +", " ", "\n".join(written))))))
    kept.parent.mkdir(parents=True, exist_ok=True)
    part = kept.with_suffix(f".{os.getpid()}")
    part.write_text(f"{stamp}\n{phrases}", encoding="utf8")
    try:
        part.replace(kept)
    except OSError:                                                         # another grep has it open
        part.unlink()
    return phrases


def reader_phrases(anchors: Iterable[tuple[str, str]]) -> str:
    """known() and the folders of LabVIEW, which are in the paths of the subVIs, each phrase between line ends."""
    return f"\n{known()}\n{'\n'.join(PHRASE.findall('\n'.join(folder for _, folder in anchors).lower()))}\n"


# ---- what is in a file ------------------------------------------------------------------------------------------

class Seen(NamedTuple):
    """What a file holds. `clear` is False when a part of it stayed unread, it can then hold each phrase."""
    clear: bool
    panel: bytes = b""              # the phrases of its front panel in lower case, each one once
    rest: bytes | None = b""        # the phrases of everything else, None when only the panel was asked for
    links: tuple[bytes, ...] = ()   # the files it names, as LabVIEW writes a path. A class: the address of its parent class


def _phrases(content: bytes) -> bytes:
    """The phrases in it that can matter to a pattern. Some names have NULs in them, the reader drops those."""
    runs = re.sub(b"  +", b" ", content.translate(PLAIN, b"\0")).split(b"\n")
    return b"\n".join([r for r in set(runs) if len(r) > 2])


def blocks(d: bytes, kinds: bytes | tuple[bytes, ...] = b"", at: int = 0) -> Iterator[tuple[bytes, bytes]]:
    """(kind, content) of each block of the LabVIEW file that starts at `at`, decompressed, with the blocks of the VIs
    inside it. `kinds` is how the names of the wanted ones start."""
    info, info_size, data = struct.unpack_from(">III", d, at + 16)
    info += at
    yield b"", d[info:info + info_size]                 # the names of the blocks
    table = info + struct.unpack_from(">I", d, info + 44)[0]
    for i in range(struct.unpack_from(">I", d, table)[0] + 1):
        kind, last, where = struct.unpack_from(">4sII", d, table + 4 + 12 * i)
        if not kind.startswith(kinds):
            continue
        for j in range(last + 1):
            begin = at + data + struct.unpack_from(">I", d, table + where + 20 * j + 12)[0]
            size, = struct.unpack_from(">I", d, begin)
            if begin + 4 + size > len(d):
                raise ValueError("a block ends after the file")
            block = d[begin + 4:begin + 4 + size]
            if len(block) > 6 and block[4] == 0x78 and (block[4] << 8 | block[5]) % 31 == 0:
                block = zlib.decompress(memoryview(block)[4:])
            yield kind, block
            inner = block.find(b"RSRC\r\n")
            while inner >= 0:
                yield from blocks(block, kinds, inner)
                inner = block.find(b"RSRC\r\n", inner + sum(struct.unpack_from(">II", block, inner + 16)))


def look(path: str, panel_only: bool) -> Seen:
    """What is in a VI, a .ctl, an .llb or a class file."""
    try:
        with open(path, "rb", buffering=0) as f:
            d = f.read()
        found = list(blocks(d, b"FPH" if panel_only else b"")) if d.startswith(b"RSRC\r\n") else [(b"", d)]
    except (OSError, ValueError, struct.error, zlib.error):
        return Seen(False)
    panel = b"\0".join([b for kind, b in found if kind.startswith(b"FPH")])
    rest = b"\0".join([path.translate(FOLD).encode("utf8", "replace"), *(b for kind, b in found if not kind.startswith(b"FPH"))])
    # not judged: a member of an .llb in LabVIEW's own compression, a newer form of path, characters written as numbers
    if any(kind == b"CPRF" for kind, _ in found) or any(mark in part for part in (panel, rest) for mark in (b"PTH1", b"PTH2", b"&#x")):
        return Seen(False)
    links = set()
    if path.lower().endswith(".lvclass"):
        if url := re.search(rb'<Item Name="[^"]+" Type="Parent" URL="([^"]+)"', d):
            links.add(url[1])
        elif b"NI.LVClass.ParentClassLinkInfo" in d:
            return Seen(False)                          # LabVIEW 2019 and older: the parent class is only there in code
    else:
        for part in () if panel_only else (panel, rest):
            at = part.find(b"PTH0")
            while at >= 0:
                size = int.from_bytes(part[at + 4:at + 8])
                if 4 < size < 4096:
                    links.add(part[at + 8:at + 8 + size])
                at = part.find(b"PTH0", at + 4)
    return Seen(True, _phrases(panel), None if panel_only else _phrases(rest), tuple(links))


# ---- which files are behind a text ------------------------------------------------------------------------------

type Looks = Callable[[Iterable[str], bool], dict[str, Seen]]       # (files, panel_only)

class Project:
    """What is in the files behind the texts of some VIs and type definitions. `anchors`: the folders that <vilib> and
    the like stand for. `looks`: gives look() for many files."""

    def __init__(self, files: Iterable[str], anchors: Iterable[tuple[str, str]], looks: Looks):
        self._anchors = list(anchors)
        self._any_age = os.environ.get("LABVIEWMCP_FULL_LINK_CHECK", "").strip().lower() in ("1", "true", "on", "yes")
        self._time = functools.cache(self._time)
        self._linked = functools.cache(self._linked)
        self._seen: dict[str, Seen] = {}
        files = set(files)
        taken: dict[str, list[str]] = {}
        newer: dict[str, list[str]] = {}
        self._called: dict[str, set[str]] = {}
        todo = files
        while todo:
            self._seen |= looks(todo, False)
            for f in todo:
                links = self._links(f)
                taken[f] = [p for p in links if self._is_taken(p, f)]
                if f in files:
                    self._called[f] = {p for p in links if not p.lower().endswith((".ctl", ".lvclass"))}
                    # the terminals of a VI that it calls are taken over when the callee is newer, with the types behind
                    # them. Without regard to its age, a callee's panel names the terminals that have no name in the caller.
                    newer[f] = [p for p in self._called[f] if self._is_newer(p, f)]
            todo = {p for f in todo for p in (*taken[f], *newer.get(f, ()))} - taken.keys()
        self._seen |= looks({p for called in self._called.values() for p in called} - taken.keys(), True)
        self._behind: dict[str, set[str]] = {}
        for f in files:
            behind, left = {f}, [f, *newer[f]]
            while left:
                behind.add(p := left.pop())
                left += [q for q in taken[p] if q not in behind]
            self._behind[f] = behind

    def holding(self, phrase: str) -> set[str]:
        """The files whose text can hold this phrase, as far as it does not come from the reader."""
        w = phrase.encode()
        on_panel = {p for p, s in self._seen.items() if not s.clear or w in s.panel}
        anywhere = on_panel | {p for p, s in self._seen.items() if s.rest and w in s.rest}
        return {f for f, behind in self._behind.items() if not (behind.isdisjoint(anywhere) and self._called[f].isdisjoint(on_panel))}

    @staticmethod
    def _time(path: str) -> int | None:
        """When the file was written, None when there is no such file."""
        try:
            s = os.stat(path)
        except (OSError, ValueError):
            return None
        return None if stat.S_ISDIR(s.st_mode) else s.st_mtime_ns

    def _is_newer(self, p: str, holder: str) -> bool:
        return self._any_age or (self._time(p) or 0) > (self._time(holder) or 0)

    def _is_taken(self, p: str, holder: str) -> bool:
        """Does the reader look into this linked file for the holder's types and class names? Into a type definition only
        when it is newer than the holder, which has a copy of it."""
        low = p.lower()
        return low.endswith((".lvclass", ".llb")) or low.endswith(".ctl") and self._is_newer(p, holder)

    def _links(self, f: str) -> set[str]:
        """The files that this one names. Of a class only the parent class matters."""
        seen = self._seen[f]
        if not f.lower().endswith(".lvclass"):
            folder = f if f.lower().endswith(".llb") else os.path.dirname(f)            # the VIs are in the .llb
            return {p for link in seen.links if not link.lower().endswith(b".lvlib")    # the reader opens no library
                    for p in self._linked(link, "" if link[5:6] == b"<" else folder)} - {f}
        if not seen.links:
            return set()
        url = seen.links[0]
        parts = html.unescape(url.decode("utf8", "replace")).split("/")
        paths = self._anchored(parts[1:]) if url.startswith(b"/") else [os.path.normpath(os.path.join(f, *parts))]
        return {p for p in paths if self._time(p) is not None}

    def _anchored(self, names: list[str]) -> list[str]:
        return [os.path.join(folder, *names[1:]) for anchor, folder in self._anchors if anchor.lower() == names[0].lower()]

    def _linked(self, link: bytes, folder: str) -> list[str]:
        """The files that a path in a file of this folder can mean, as vi2aixml.link_file finds them. For a VI in an .llb
        it is the .llb."""
        kind, count = struct.unpack_from(">HH", link)
        parts, at = [], 4
        while len(parts) < count and at < len(link):
            parts.append(link[at + 1:at + 1 + link[at]])
            at += 1 + link[at]
        found: list[str] = []
        for charset in ("ascii",) if link.isascii() else ("cp1252", "mac_roman"):
            names = [p.decode(charset, "replace") for p in parts]
            if not names:
                break
            if names[0].startswith("<"):
                paths = self._anchored(names)
            elif kind == 0:
                paths = [os.path.join(names[0] + "\\", *names[1:])]
            else:
                path = os.path.join(folder, "x")
                for name in names:
                    path = os.path.join(path, name) if name else os.path.dirname(path)
                paths = [path]
            for path in paths:
                if self._time(path) is not None:
                    found.append(path)
                elif (box := re.match(r".*?\.llb(?=[\\/])", path, re.I)) and self._time(box[0]) is not None:
                    found.append(box[0])
        return found


def possible(files: Iterable[str], pattern: re.Pattern[str], anchors: Iterable[tuple[str, str]], looks: Looks) -> set[str]:
    """The files whose text can hold a match. All of them, when the pattern has no phrase that says something."""
    files, anchors = list(files), list(anchors)
    reader = reader_phrases(anchors)
    tests: list[list[str]] = []         # a file has to hold one phrase of each
    for phrases in _needs(_parser.parse(pattern.pattern, pattern.flags)):
        found = [_cores(p, reader) for p in phrases]
        if len(found) == 1:
            tests += [[c] for c in found[0]]
        elif all(found):
            tests.append([max(cores, key=len) for cores in found])
    if not tests:
        return set(files)
    project = Project(files, anchors, looks)
    return set.intersection(*(set().union(*map(project.holding, cores)) for cores in tests))
