# lv

A command line for LabVIEW, made for coding agents. It reads, writes, checks, runs, probes, lays out, pictures, compares and
merges `.vi` files. No server runs: the first command that needs LabVIEW starts it without a window, and it quits 10 minutes
after the last one.

![The diagram of one example, written by lv and drawn by LabVIEW](docs/example.png)

## Set it up

Give your agent this line:

> Read https://github.com/AadiJo/lv-agent/blob/main/SETUP.md and set this up on my PC.

[SETUP.md](SETUP.md) covers LabVIEW itself, NI's FRC add-ons, the LabVIEW preferences and the skill links. If LabVIEW 2026 Q3
is there already, `git clone` and `setup.ps1 -Install` do the rest.

It needs Windows on x64 and 64-bit LabVIEW 2026 Q3 or newer. It brings its own Python. The commands work from PowerShell,
cmd, Git Bash and WSL.

## What it does

```
lv read  Drive.vi                      the VI as text
lv write Drive.xml Drive.vi --replace  the text as a VI, saved only if LabVIEW accepts it
lv check Robot\                        every VI that would not run, with LabVIEW's reasons
lv run   Scale.vi "in=[1,2]" --probe 7 run it, print the indicators, and each value on a wire
lv see   Drive.vi --changed            a picture of what the edit changed, with a hand-drawn red box around it
lv grep  "Drive Conditions"            the matching lines in every VI and .ctl of the project
lv diff  main:Drive.vi Drive.vi        what changed in the code
lv merge Drive.vi                      three-way merge of a VI that git has in conflict
lv layout, lv refresh, lv find         make space and route wires, reload in an open LabVIEW, terminal names
```

[SKILL.md](SKILL.md) is the full manual. An agent reads it before it touches a VI.

- A new VI goes through LabVIEW's Clean Up Diagram and gets its front panel lined up.
- An edit keeps the place and look of what it did not touch: nodes, wires, colours, decorations, typedef links, the icon. Nothing that was on the diagram moves; new code goes to a free spot, or where `near="UID"` or `below="UID"` says. `push="right"` or `push="down"` on new code makes room for it between old objects, as Ctrl+drag does.
- Every write is loaded into LabVIEW first, together with the VIs that call it. If LabVIEW refuses it, the old file stays.
- A new comment or a changed constant goes into the file as it is, in 2 to 3 s, with no rebuild.
- A VI that is open in LabVIEW shows the edit at once. Its windows keep their place, size and scroll position.

## Limits

I ran it over the 222 VIs of two FRC robot projects: read each one, build it again from its text, and load that into LabVIEW.

| VIs | result |
|---|---|
| 185 that ran before | 148 rebuilt and accepted, 1 had nothing to rebuild, 1 refused by LabVIEW, 32 refused by `lv`, 3 global VIs that `lv` leaves alone |
| 37 that were broken before | 13 rebuilt with no new error, 23 refused by `lv`, 1 global VI |

A refused VI stays as it was, and the message names the part that `lv` cannot build. Reading worked for all 222.

I compared pictures of 158 of the rebuilt VIs with the originals. The front panels are the same pixel for pixel, apart from one
label that LabVIEW spaces a pixel narrower. The diagrams have the same objects in the same places. 153 of them differ by fewer
than 1,000 pixels. In those I looked at, LabVIEW had drawn a wire, a name or a constant a few pixels differently.

It says what it cannot do instead of dropping code, and leaves the file alone. Keep your VIs in git all the same.
Breakpoints do not survive an edit. The rest of the limits are at the end of [SKILL.md](SKILL.md#limits).

## How it works

lv's modules are in [`src/`](src). The `lv` command starts [`lvstart.py`](lvstart.py), and [`lv.py`](src/lv.py) holds the commands. The text format and the offline reader and composer come from
[Zuehlke/labview-mcp](https://github.com/Zuehlke/labview-mcp), without its server; [vendor/README.md](vendor/README.md)
lists each change. [`lvfile.py`](src/lvfile.py) calls them, and takes a VI file apart and puts it back together.
[`lvedit.py`](src/lvedit.py) edits a VI with as small a change of its file as it can. [`lvkeep.py`](src/lvkeep.py) puts the old
layout and look back after an edit from what [`lvold.py`](src/lvold.py) reads of the old VI, [`lvlayout.py`](src/lvlayout.py)
moves objects and wires, [`lvdiagram.py`](src/lvdiagram.py) reads and writes where things sit on a diagram,
[`lvplace.py`](src/lvplace.py) works out where LabVIEW draws each of them, with what [`bench/places.py`](bench/places.py)
learned from LabVIEW, [`lvwire.py`](src/lvwire.py) reads and builds the path of a wire, [`lvmerge.py`](src/lvmerge.py) compares and merges,
[`lvtext.py`](src/lvtext.py) is the text, in its full and its short form. [`lvrun.py`](src/lvrun.py) runs a VI,
[`lvsee.py`](src/lvsee.py) pictures a piece of one, [`lvproject.py`](src/lvproject.py) finds VIs in a project, in LabVIEW's
libraries and in git. [`lvsession.py`](src/lvsession.py) is the LabVIEW that the commands use, and [`lvswap.py`](src/lvswap.py)
puts a new version in the place of a VI, or leaves the old one. LabVIEW is driven over ActiveX. The small VIs in
[`helpers/`](helpers) do what ActiveX cannot, `lv` builds them from text on first use.

## Licence

[MIT](LICENSE) for the code of this project. The bundled software has its own licences, see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

This project is not made, endorsed or supported by NI or Emerson. LabVIEW is a trademark of National Instruments. LabVIEW is
not in this repository, the setup downloads it and the FRC add-ons from NI under NI's terms. Twelve files of one add-on are
here, see [vendor/README.md](vendor/README.md).
