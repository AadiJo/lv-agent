"""lv: read, write, check and run LabVIEW VIs from a shell.

  lv read  X.vi|X.ctl... [--outline] [--under UID] [-o FILE]
                                                         VI -> compact AIXML; a .ctl -> its type
  lv write X.xml X.vi [Y.xml Y.vi ...] [--replace] [--no-check] [--relayout]
                                                         text -> VI. A new one is laid out. In an old one nothing
                                                         that is there moves; new code goes to the nearest free spot
                                                         beside what it is wired to, or where it says: near="UID" or
                                                         below="UID" on one new element places it and what is wired
                                                         to it. push="right" or push="down" on it makes the room:
                                                         what lies past it moves on, as with Ctrl+drag.
                                                         Constants, comments, nodes, calls and wires change
                                                         where they lie. Other edits rebuild the diagram.
                                                         Notes tell what is left out, overlaps, or had to grow
  lv check X.vi|DIR...                                   does LabVIEW accept it, and if not, why
  lv run   X.vi ["control=json" ...] [--seconds N] [--probe UID[.TERMINAL]]... [--png FILE] [--data FILE]
                                                         run it, print indicators, charts and probes as JSON;
                                                         a VI still running after N s (30) is read, then stopped
  lv see   X.vi [--diagram | --under UID[,UID...] | --changed [--since REV]] [--mark UID[,UID...]] [-o FILE.png]
                                                         picture of the front panel, of the diagram, or of the piece
                                                         that holds these objects: a structure, a frame (shown even
                                                         when hidden), a node. --mark draws a red box around objects by hand,
                                                         --changed shows and marks what is new since the last commit
  lv mock  X.xml [X.vi] [-o FILE.png]                    picture of code that is not there yet. With a VI that exists, two
                                                         pictures of the same piece, before and after, and a page
                                                         with a switch between them. The VI is only read
  lv layout X.vi ["OP ..." ...] [-o FILE.png]            where each object and wire is, what overlaps and what lies
                                                         outside its structure; or change it:
                                                         "space X,Y DX,DY"   Ctrl+drag, negative closes a gap
                                                         "move UID X,Y"      on the diagram, a control's terminal too
                                                         "panel UID X,Y"     a control on the front panel
                                                         "route WIRE [X | X,Y ...]"  automatic, or through these points
                                                         "clean"             LabVIEW's Clean Up Diagram
  lv refresh X.vi|DIR... [--discard] | --cache           make the LabVIEW the user has open reload files from disk
  lv quit                                                close the LabVIEW that lv keeps open in the background
  lv find  TEXT...                                       terminals of a node, path and pane of a subVI
  lv grep  PATTERN [DIR|FILE...] [--files]               the lines of every VI and .ctl of the project that match
  lv diff  A.vi B.vi | [REV:]X.vi                        what changed, one line each; REV is a git commit or branch,
                                                         X.vi alone means since the last commit
  lv merge BASE.vi OURS.vi THEIRS.vi [-o M.vi] | X.vi    three-way merge into OURS, checked by LabVIEW; conflicts are
                                                         listed, not guessed. X.vi alone: the one git has in conflict

read, find, grep and diff never need LabVIEW. The others start it without a window, and it quits 10 minutes after the
last command. A LabVIEW the user already has open is used as it is and is left open, and its windows stay where they are.
"""
import contextlib
import html
import io
import json
import os
import re
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the bundled python does not look beside the script
# What only some commands need is imported in them: loading all of it takes longer than a read.
import lvfile  # noqa: E402  before the others: it sets the path to the engine
import lvproject  # noqa: E402
import lvtext  # noqa: E402
from lvfile import CACHE, ROOT, Fail, NoAnswer  # noqa: E402
from lvproject import files_in, win  # noqa: E402
from lvtext import Compact, Full  # noqa: E402

BIG = 60_000  # characters; a read longer than this prints the outline instead

class Usage(Exception):
    """The command line is wrong: why, in a few words. It is printed with what the command takes."""


# ---- commands -------------------------------------------------------------------------------------------------------

def outline(root):
    """Panel, structures and calls, with uids to pass to --under. Primitives are only counted."""
    lines = []

    def size(e):
        return sum(1 for x in e.iter() if x.get("uid")) - 1

    def go(e, depth):
        prims = 0
        for c in e:
            pad, u = " " * depth, c.get("uid")
            if c.tag in ("Control", "Indicator"):
                lines.append(f"{pad}{c.tag} {c.get('_name')}: {(c.get('type') or '')[:60]} #{u}")
            elif c.tag == "Call":
                lines.append(f"{pad}Call {c.get('target')} #{u}")
            elif len(c) and c.tag != "ShiftReg":
                label = c.get("label") or ""
                lines.append(f"{pad}{c.get('_name') or c.tag}{' ' + c.get('selector') if c.get('selector') else ''}"
                             f"{' -- ' + label if label else ''} #{u} ({size(c)} elements)")
                go(c, depth + 1)
            elif c.tag == "Node":
                prims += 1
        if prims:
            lines.append(f"{' ' * depth}+ {prims} primitives")
    go(root, 0)
    return "\n".join(lines)


def cmd_read(paths, opt):
    for p in map(win, paths):
        text = lvproject.text(p)
        root = ET.fromstring(text)
        if opt.get("-o"):
            win(opt["-o"]).write_text(text, encoding="utf8")
            print(f"{opt['-o']}: {len(text)} characters")
            if len(text) > BIG:
                print(outline(root))
            continue
        if u := opt.get("--under"):
            el = next((e for e in root.iter() if e.get("uid") == u), None)
            if el is None:
                raise Fail(f"no element with uid {u} in {p.name}")
            types = [t for t in root.findall("Type") if f'"${t.get("id")}"' in ET.tostring(el, encoding="unicode")]
            text = "".join(ET.tostring(x, encoding="unicode") for x in (*types, el))
        elif opt.get("--outline") or len(text) > BIG:
            if not opt.get("--outline"):
                print(f"# {p.name} is {len(text)} characters, this is its outline. Read a part with --under UID, or all of it with -o FILE.")
            text = outline(root)
        if len(paths) > 1:
            print(f"# {p}")
        print(text.rstrip())


def cmd_write(paths, opt):
    import lvedit
    from lvsession import Session
    if len(paths) % 2 or not paths:
        raise Usage("wrong number of files")
    pairs = [(win(x), win(v)) for x, v in zip(paths[::2], paths[1::2])]
    for x, v in pairs:
        if v.exists() and not opt.get("--replace"):
            raise Fail(f"{v} exists. --replace overwrites it.")
    bad = 0
    with contextlib.nullcontext() if opt.get("--no-check") else Session() as lv:
        for x, v in pairs:
            try:
                said, notes = lvedit.write(lv, Compact(x.read_text(encoding="utf8")), v, bool(opt.get("--relayout")))
                print(f"{v.name}: {said}", *notes, sep="\n  note: ")
            except (Fail, ValueError, OSError, ET.ParseError) as e:
                bad = 1
                print(f"{v.name}: {e}")
    return bad


def _print_layout(heap, s, at):
    import lvlayout
    import lvwire
    box = lambda u: "" if u not in at else " {},{} {}x{}".format(*at[u][:4]) if at[u].width else " ?"  # a frame has none
    panel = []

    def go(e, depth):
        for c in e:
            if not (u := c.get("uid") or "").isdigit():
                continue
            name = " ".join(filter(None, (c.tag if c.tag != "Node" else "", c.get("_name") or c.get("target") or c.get("_id") or c.get("selector"))))
            if u in s.terminal:
                panel.append(f" {name} #{u}{box(int(u))}")
            print(f"{' ' * depth}{name} #{u}{box(s.terminal.get(u, int(u)))}")
            go(c, depth + 1)
    print("diagram, x,y width x height:")
    go(s.root, 1)
    print("panel:", *panel, sep="\n")
    print("wires, source -> ends: corners from the source to each end")
    for w in s.wires:
        print(f" {w.name} -> {' '.join(w.sinks)}: " + " | ".join(" ".join(f"{x},{y}" for x, y in l) for l in lvwire.paths(at[w.uid].joints)))
    if over := lvlayout.overlaps(lvlayout.rooms(heap, s, at), at):
        print("overlaps:", *over.values(), sep="\n ")
    if out := lvlayout.outside(heap, s):
        print("outside their structure:", *(x for x, _ in out.values()), sep="\n ")


def cmd_layout(args, opt):
    import lvplace
    v, ops = win(args[0]), args[1:]
    if not ops:
        _print_layout(*lvplace.layout(v))
        return
    png = win(opt["-o"]) if "-o" in opt else None
    import lvedit
    notes = lvedit.layout(v, ops, png)
    print(f"{v.name}: {len(ops)} layout change(s), same code" + (f", {png}" if png else ""))
    for note in notes:
        print("note:", note)


def _vis(paths):
    for p in map(win, paths):
        if p.is_dir():
            yield from files_in(p, ".vi")
        elif p.exists():
            yield p
        else:
            raise Fail(f"no such file: {p}")


def cmd_check(paths, opt):
    from lvsession import Session
    vis = list(_vis(paths))
    broken = 0
    with Session() as lv:
        for v in vis:
            try:
                e = lv.errors(v)
            except Fail as x:
                e = [str(x)]
            if e:
                broken += 1
                print(f"BROKEN {v}\n  " + "\n  ".join(e))
            elif len(vis) < 6:
                print(f"ok {v}")
    print(f"{len(vis) - broken} of {len(vis)} runnable")
    return 1 if broken else 0


def cmd_run(args, opt):
    import lvrun
    import lvsession
    png = win(opt["--png"]) if "--png" in opt else None
    end, got = lvrun.run(win(args[0]), args[1:], opt.get("--probe", []), float(opt.get("--seconds", 30)), png)
    print(end)
    if "--data" in opt:
        win(opt["--data"]).write_text(json.dumps(got, default=str, ensure_ascii=False), encoding="utf8")
    print("{\n" + ",\n".join(f" {json.dumps(k, ensure_ascii=False)}: {json.dumps(lvsession.brief(x), default=str, ensure_ascii=False)}" for k, x in got.items()) + "\n}")


def cmd_see(paths, opt):
    import lvsee
    from lvsession import Session
    if len(paths) != 1:
        raise Usage("wrong number of files")
    vi = win(paths[0])
    uids, marks = ([u for u in (opt.get(k) or "").split(",") if u] for k in ("--under", "--mark"))
    if opt.get("--changed") or "--since" in opt:
        import lvmerge
        with lvproject.versions(f"{opt.get('--since', 'HEAD')}:{paths[0]}") as (old,):
            marks, gone = lvmerge.changed(lvfile.read(old), lvfile.read(vi))
        if gone:
            print(f"note: {gone} object(s) are gone, a picture cannot show that. lv diff lists them.")
        if not marks:
            print("nothing on the diagram is new or different" + ("" if gone else ": no picture"))
            return 0 if gone else 1
        uids = marks
    what = "diagram" if opt.get("--diagram") or uids or marks else "panel"
    name = "changed" if uids and uids == marks else "-".join(uids or marks)[:40] or what
    to = win(opt["-o"]).resolve() if "-o" in opt else CACHE / "see" / f"{vi.stem}.{name}.png"
    if uids or marks:
        said, notes = lvsee.piece(vi, uids, marks, to)
        for note in notes:
            print("note:", note)
        print(f"{to} {said}" if said else "no picture: nothing that was asked for can be shown")
        return 0 if said else 1
    with Session() as lv:
        lv.see(vi, **{what: to})
    print(to)


def cmd_mock(args, opt):
    import lvmock
    if len(args) > 2:
        raise Usage("wrong number of files")
    x = win(args[0])
    vi = win(args[1]) if len(args) == 2 else x.with_suffix(".vi")
    to = win(opt["-o"]) if "-o" in opt else CACHE / "mock" / f"{vi.stem}.png"
    made = lvmock.mock(Compact(x.read_text(encoding="utf8")), vi, to)
    for note in made.notes:
        print("note:", note)
    if made.before:
        print(f"before: {made.before}\nafter:  {made.after}\npage:   {made.page}")
    else:
        print(made.after)


def cmd_refresh(paths, opt):
    import lvsession
    from lvsession import Session
    if not opt.get("--cache") and not lvsession.is_open():
        print("LabVIEW is not open: nothing holds an old copy, the next start reads the files from disk")
        return 0
    bad = 0
    with Session() as lv:
        if opt.get("--cache"):
            lv.clear_cache()
            print("compiled object cache cleared, LabVIEW recompiles each VI when it next loads it")
        found = lv.loaded(_vis(paths))
        for f in found:
            if f.busy and not (opt.get("--discard") and "unsaved" in f.busy):
                bad = 1
                print(f"{f.vi}: {f.busy} in LabVIEW, left alone" + (" (--discard drops them)" if "unsaved" in f.busy else ""))
            else:
                lv.reload([f])
                print(f"{f.vi}: reloaded")
        if paths and not found:
            print("none of these VIs is in memory")
    return bad


def cmd_quit(args, opt):
    import lvsession
    print("LabVIEW has quit" if lvsession.quit_kept() else "another command is using LabVIEW" if lvsession.started() else "lv keeps no LabVIEW open")


def cmd_find(words, opt):
    ref = (lvfile.VENDOR / "docs" / "aixml-reference.md").read_text(encoding="utf8")
    table = ref.partition("<!-- BEGIN generated: node terminals")[2].partition("<!-- END")[0]
    nodes = {c[1].strip(" `"): c for l in table.splitlines() if l.startswith("| `") and len(c := l.split("|")) == 5}
    examples = [e for f in sorted((ROOT / "examples").glob("*.xml")) for e in ET.parse(f).iter("Node")]
    for w in words:
        q = w.lower()
        rows = [n for n in nodes if q == n.lower()] or sorted((n for n in nodes if q in n.lower()), key=len)
        for n in rows[:8]:
            print(f"node {n} | in: {nodes[n][2].strip()} | out: {nodes[n][3].strip()}"[:500])
        for n in rows[:2]:
            for e in [e for e in examples if e.get("_name") == n][:2]:
                print("  e.g. " + ET.tostring(e, encoding="unicode").strip())
        hits = [v for v in lvproject.library() if q in os.path.basename(v).lower()]
        hits.sort(key=lambda v: (os.path.basename(v).lower() != q + ".vi", len(os.path.basename(v))))
        for i, v in enumerate(hits[:8]):
            print(f"subVI {os.path.basename(v)}  {v}")
            if i < 2:
                with contextlib.suppress(Exception):
                    print(lvproject.pane(v))
        if len(hits) > 8:
            print(f"  and {len(hits) - 8} more subVIs")
        if not rows and not hits:
            print(f"nothing called '{w}'")


def cmd_grep(args, opt):
    while args and re.fullmatch("-[inrE]+", args[0]):         # the habits of grep: all of these are how it works anyway
        args = args[1:]
    if not args:
        raise Usage("no pattern")
    t = time.perf_counter()
    try:
        pattern = re.compile(args[0], re.I)
    except re.error:
        pattern = re.compile(re.escape(args[0]), re.I)
    here = Path.cwd()
    files = []
    for p in map(win, args[1:]) if args[1:] else [lvproject.root(here)]:
        if not p.exists():
            raise Fail(f"no such file: {p}")
        files += [p] if p.is_file() else files_in(p, ".vi", ".ctl")
    texts = lvproject.texts(files, pattern)
    shown, hits, lines = 0, 0, 0
    for f in files:
        found = [(l.strip(), m) for l in texts.get(f, "").splitlines() if (m := pattern.search(l.strip()))]
        if not found:
            continue
        hits, lines = hits + 1, lines + len(found)
        name = os.path.relpath(f, here) if f.is_relative_to(here) else str(f)
        if opt.get("--files") or shown > 150:
            print(f"{name}  ({len(found)})")
            continue
        print(name)
        for l, m in found[:10]:
            # a long line: its start, which names the element, and the text around the hit
            print("  " + (l if len(l) <= 300 else l[:300] + " ..." if m.end() <= 300 else
                          f"{l[:160]} ... {l[max(160, m.start() - 60):m.end() + 60]} ..."))
        if len(found) > 10:
            print(f"  and {len(found) - 10} more lines")
        shown += min(len(found), 10) + 1
    unread = [f.name for f in files if texts.get(f) == ""]      # the others that are missing hold no hit for sure
    print(f"{lines} line(s) in {hits} of {len(files)} file(s), {time.perf_counter() - t:.1f} s"
          + (f"; not readable: {', '.join(unread[:5])}{f' and {len(unread) - 5} more' if len(unread) > 5 else ''}" if unread else ""))
    return 0 if hits else 1


def cmd_diff(args, opt):
    import lvmerge
    if len(args) not in (1, 2):
        raise Usage("wrong number of files")
    if len(args) == 1:
        rev, path = lvproject.revision(args[0])
        args = [f"{rev or 'HEAD'}:{path}", path]
    with lvproject.versions(*args) as (a, b):
        print("\n".join(lvmerge.changes(lvfile.read(a), lvfile.read(b))) or "same diagram and panel")


def cmd_merge(args, opt):
    import lvmerge
    from lvsession import Session
    from lvswap import Replacement
    if len(args) == 1:
        args = [args[0], *(f":{n}:{args[0]}" for n in (1, 2, 3))]
    elif len(args) == 3:
        args = [args[1], *args]
    else:
        raise Usage("wrong number of files")
    with lvproject.versions(*args) as (here, base, ours, theirs):
        v = win(opt["-o"]) if "-o" in opt else here
        if here.read_bytes() != ours.read_bytes() and v == here:
            raise Fail(f"{v} is not the version of ours any more. -o M.vi writes the merge elsewhere.")
        b, o, t = map(lvfile.read, (base, ours, theirs))
        # A side that changed nothing: the file of the other side is the merge, with its look and layout.
        whole = ours if not lvmerge.changes(b, t) else theirs if not lvmerge.changes(b, o) else None
        text, clashes = lvmerge.merge(b, o, t)
        text = Full(text.replace(f'_name="{html.escape(ours.name, quote=False)}"', f'_name="{html.escape(v.name, quote=False)}"', 1))  # ours may be a copy out of git
        if whole or v != here:
            with Session() as lv, Replacement(v, lv) as r:
                shutil.copyfile(whole or ours, r.draft)
                r.put()
        if whole:
            print(f"{v.name}: only {'ours' if whole == ours else 'theirs'} changed the code or the panel, that file is taken as it is")
            return 0
        x = v.with_name(f"{v.stem}.merge.xml")
        x.write_text(lvtext.to_compact(text, v), encoding="utf8")
    if not clashes and not cmd_write([str(x), str(v)], {"--replace": True}):
        x.unlink()
        return 0
    if clashes:
        print(f"{v.name}: {len(clashes)} conflict(s), the VI still is the version of ours", *clashes, sep="\n  ")
    print(f"The merge is in {x}. Put it right there, then: lv write \"{x}\" \"{v}\" --replace")
    return 1


class Command(NamedTuple):
    run: Callable                  # (arguments, options) -> exit code, or None for 0
    values: tuple[str, ...] = ()   # the options that take a value
    flags: tuple[str, ...] = ()    # the options that do not
    least: int = 1                 # arguments


# Every command and all that it takes: main refuses the rest, as an option that is dropped in silence looks like one that worked.
COMMANDS = {
    "read": Command(cmd_read, ("-o", "--under"), ("--outline",)),
    "write": Command(cmd_write, (), ("--replace", "--no-check", "--relayout"), 2),
    "check": Command(cmd_check),
    "run": Command(cmd_run, ("--seconds", "--probe", "--png", "--data")),
    "see": Command(cmd_see, ("-o", "--under", "--mark", "--since"), ("--diagram", "--changed")),
    "mock": Command(cmd_mock, ("-o",)),
    "layout": Command(cmd_layout, ("-o",)),
    "refresh": Command(cmd_refresh, (), ("--discard", "--cache"), 0),
    "quit": Command(cmd_quit, least=0),
    "find": Command(cmd_find),
    "grep": Command(cmd_grep, (), ("--files",)),
    "diff": Command(cmd_diff),
    "merge": Command(cmd_merge, ("-o",)),
    "_help": Command(lambda args, opt: lvproject.serve(), least=0),  # for lvproject.texts
}


def _parse(command, argv):
    """(arguments, options) of a command line. --probe may come more than once: its value is a list."""
    opt, args, rest = {}, [], list(argv)
    while rest:
        a = rest.pop(0)
        if a in command.values:
            if not rest:
                raise Usage(f"{a} needs a value")
            if a == "--probe":
                opt.setdefault(a, []).append(rest.pop(0))
            else:
                opt[a] = rest.pop(0)
        elif a in command.flags:
            opt[a] = True
        elif a.startswith("--") or a == "-o":
            raise Usage(f"no option {a}")
        else:
            args.append(a)
    if len(args) < command.least:
        raise Usage("too few arguments")
    return args, opt


def _usage(name):
    """The lines about one command in the text at the top of this file."""
    found = re.search(rf"^  lv {name}\b.*\n(?:   .*\n)*", __doc__ or "", re.M)
    return found[0].rstrip() if found else ""


def _full_speed():
    """Keep this process on the fast cores. After some 2 s Windows moves a program without a window of its own to the
    efficiency cores, which take twice as long."""
    if sys.platform != "win32":
        return
    import ctypes
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    # ProcessPowerThrottling: version 1, the execution speed is ours to say, and it is not throttled
    kernel.SetProcessInformation(ctypes.c_void_p(kernel.GetCurrentProcess()), 4, (ctypes.c_uint32 * 3)(1, 1, 0), 12)


def main(argv):
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf8")
    _full_speed()
    name, *rest = argv or [""]
    if not (command := COMMANDS.get(name)):
        if name and name not in ("-h", "--help"):
            print(f"no command {name}\n")
        print((__doc__ or "").strip())
        return 0 if name in ("-h", "--help") else 2
    if {"-h", "--help"} & set(rest):
        print(_usage(name))
        return 0
    try:
        return command.run(*_parse(command, rest)) or 0
    except Usage as e:
        print(f"lv {name}: {e}. Nothing is done.\n{_usage(name)}")
        return 2
    except (Fail, NoAnswer, ValueError, OSError, ET.ParseError) as e:
        print(e)
        return 1


if __name__ == "__main__":
    sys.stdout.flush()
    code = main(sys.argv[1:])
    sys.stdout.flush()
    os._exit(code)
