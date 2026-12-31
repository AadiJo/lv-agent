---
name: labview
description: Read, search, write, check, run, probe, lay out, picture, compare and merge LabVIEW VIs from a shell with the `lv` command. Use for any .vi or .ctl file - to explain one, edit one, add a comment, make a new one, find out why it is broken, see its front panel or charts, watch the values on its wires, see what changed in git, or solve a merge conflict.
---

# LabVIEW from a shell

`lv` (`lv.exe` on Windows) lies next to this file. If you have a tool named `lv`, from `lv mcp`, call it instead of a shell, with the same arguments: `{"args": ["read", "X.vi"]}`. It starts no process, so each command is some 20 ms faster. The first command that needs LabVIEW starts it without a window, which takes about 10 s. It stays open for the next ones and quits 10 minutes after the last; `lv quit` closes it at once. It opens each VI in the `.lvproj` around it, which adds some seconds to the first command in a project. So worktrees of one project can use it in turn, and no restart is needed between them. Run `lv quit` before you delete a worktree: LabVIEW keeps files of an open project locked. On Linux `lv` always uses a LabVIEW of its own without a window, and does not see one that the user has open: ask the user to save and close a VI there before you write it, and to open it again after. When LabVIEW has a VI in memory from outside your worktree that it can take for one of yours, by its name or because it is of another copy of the repository, `lv` fails and says what clears that, for example `lv refresh --cache`. A LabVIEW the user has open, or has opened a window in, is used as it is, left open, and shows your edits at once, but opens VIs without their project: there `lv` also fails while such a VI is open. Folders without a `.lvproj` share one memory too: `lv quit` between two copies of them. Its windows keep their place, size and scroll position.

| command | does | LabVIEW |
|---|---|---|
| `lv read X.vi [--outline] [--under UID] [-o F.xml]` | VI as text. A big VI prints its outline, read the parts with `--under`. `lv read X.ctl` prints the type of a typedef | no |
| `lv grep PATTERN [DIR\|FILE...] [--files]` | the lines that match in every VI and `.ctl` of the project, with their uids. Case does not matter. The first run on a project reads each file (about 6 s for 1400), after that 0.1 s | no |
| `lv write F.xml X.vi [--replace]` | text to VI, only if LabVIEW accepts it and no caller breaks. Several pairs in one call are faster | yes |
| `lv check X.vi\|DIR` | would it run, and if not, LabVIEW's Error List | yes |
| `lv run X.vi "gain=2.5" "names=[\"a\"]" [--seconds N]` | set controls, run, print indicators, charts and graphs as JSON. After N s (30) it reads, then aborts | yes |
| `lv run ... --probe UID[.OUTPUT]` | also every value that passed on that wire (repeat for more wires). The VI itself is not changed | yes |
| `lv run ... --png F.png`, `--data F.json` | picture of the panel after the run, all values uncut | yes |
| `lv see X.vi [--diagram] [-o F.png]` | picture of the panel or diagram, as LabVIEW draws it. Read the PNG | yes |
| `lv see X.vi --under UID[,UID...] [--mark UID[,UID...]] [-o F.png]` | picture of the piece that holds these objects: a structure, one case or event frame even when it is hidden, a node and what is around it. `--mark` draws a red box by hand around each object named | yes |
| `lv see X.vi --changed [--since REV] [-o F.png]` | picture of what your edit changed: the piece with everything that is new or different since the last commit, each in a red box | yes |
| `lv mock F.xml [X.vi] [-o F.png]` | picture of code that is not there yet, LabVIEW draws it. When X.vi exists, the same piece before and after, and a page with a switch between them. X.vi is only read | yes |
| `lv layout X.vi ["OP ..." ...] [-o F.png]` | where every object and wire is; with operations, move things and make room. The code stays the same | for operations |
| `lv refresh X.vi\|DIR [--discard]`, `lv refresh --cache` | reload VIs in the open LabVIEW after git or another tool changed them; clear the compiled code | open |
| `lv find TEXT...` | terminal names of a node, path and pane of a subVI. Never guess either | no |
| `lv diff X.vi`, `lv diff REV:X.vi X.vi`, `lv diff A.vi B.vi` | what changed in the code and panel, one line each: since the last commit, since a commit or branch, between two files | no |
| `lv merge X.vi`, `lv merge BASE.vi OURS.vi THEIRS.vi [-o M.vi]` | three-way merge: the VI git has in conflict, or any three files | yes |

## A small edit

A comment, a constant, one node: four commands, and nothing else. Do not read files the task does not name, do not check or picture the VI before the edit, and do not run `lv check` after a write that says "LabVIEW accepts it".

```
lv grep "Drive Conditions" [X.vi]             which VI, which uid. Name the file when you know it
lv read "TeleOp Default.vi" -o edit.xml       the text; change it with your editor
lv write edit.xml "TeleOp Default.vi" --replace   1 to 3 s for an edit in place, about 10 s for a rebuild
lv see "TeleOp Default.vi" --changed -o change.png
```

Then delete `edit.xml`, look at the picture, and put it in your answer. For a new control or indicator add `lv see X.vi -o panel.png`, the front panel.

New code that the user wants at a certain place takes the same four commands. Put `below="UID"` or `near="UID"` on one new element: `<Node _name="Equal?" uid="2002" below="61" .../>` goes under loop 61, and the new elements wired to it go with it. Nothing that was on the diagram moves. When the code belongs between objects that stand close together, add `push="right"` or `push="down"`: `<Node _name="Not" uid="2003" near="1381" push="right" inputs="x:1381" outputs=".not. x?"/>` goes at the right of 1381 and moves what lies past it out of the way.

A comment is `<FreeLabel comment="text"/>`, with `\0A` for a new line. Give a new one `near="UID"` and leave its uid out: it goes to the nearest free spot beside that object, in the same loop or frame. `lv write` prints the uid it got and where it is, in the pixels of `lv layout`. Without `near` it goes above the code, or in the structure it stands in, at the first free spot. `near` takes a node, a constant, a terminal or a structure, not a tunnel.

## Edit a VI

1. `lv read X.vi -o X.xml`, change the text, `lv write X.xml X.vi --replace`.
2. `lv run` it with inputs you know the answer to. "LabVIEW accepts it" only says that it compiles.

- **Nothing that was on the diagram moves or changes size** unless you ask with `push`, and wires keep their corners. The output says so: "1 object(s) added, 2 wire end(s) joined in place, layout kept", or after a rebuild "58 objects where they were, 3 new, 54 wires as they were". What is new goes to the nearest free spot beside what it is wired to.
- **Say where new code goes when the user did.** `below="UID"` puts a new element under that object, `near="UID"` at the free spot under or above it, then beside it. The uid is that of an object in the same loop, frame or top level as the new element. New elements wired to it follow it, so one `below` or `near` places a group. They are not kept in the VI.
- **Make room where the code belongs** with `push` on one new element. It is Ctrl+drag in the same write. `push="right"` puts the element at the right of its `near` object and moves everything from there on to the right. Without `near` it goes after the object that feeds it, or takes the place of the object it feeds. `push="down"` puts it under its `near` or `below` object, or under what it is wired to, and moves what is lower down. The objects move as far as the new code needs and no further: with room there already, nothing moves. Old wires stretch over the gap and keep their corners. The loop or frame around it grows, and what stands beside a structure that grew moves on too. The output counts it: "45 objects where they were, 13 pushed right up to 61 px, 1 new". The user sees their code shift, so use it when the place of the new code matters more than that. Tunnels on a border stay where they are.
- A structure with no free spot inside grows to the right or down for the new code, and a `note:` says so. An edit in place makes that room as Ctrl+drag does: what lay past the point moves on, and nothing overlaps. In a rebuild what is beside the structure stays, so it can lie under the structure now: write the edit with `push` instead, or move it with `lv layout`.
- `near`, `below` and `push` are for new elements. On one that was on the diagram they do nothing and a `note:` says so: `lv layout X.vi "move UID X,Y"` moves an old object.
- When the old layout cannot be kept, the write stops and writes nothing. `lv write --relayout` then lays the whole diagram out anew, which moves everything the user drew: ask first.
- An edit in place keeps every uid. In a rebuild nodes, structures, constants and controls keep theirs, and tunnels, shift registers and Feedback Nodes get new ones: read the VI again before the next edit or a `--probe` on one of those. So does a control or constant whose typedef link LabVIEW had to put back. A new element needs a uid that is not in the text yet, and a `note:` tells the uid it got.
- Most edits go in where the diagram lies, and nothing else in the file is touched: the output says "in place, layout kept". Those are constants and comments (new ones, new words, removed ones), nodes, calls and constants that come or go, also property and invoke nodes and typedef constants, structures that go, any wire between what is there, and the description of the VI. The rest rebuilds the diagram, which takes longer, since each caller is checked too: a new structure, tunnel, shift register, Feedback Node, control or indicator, a call of a `.vim`, an object that moves into another structure, a constant that gets a new label or type, and every edit with `push`. In a rebuild the icon, VI properties, colors, decorations, tab controls, labels, typedef links and the look of each control stay. So do wire labels, the case or frame on show, the look of comments, and the polymorphic selector of a call whose instance is unchanged. So do the arrow from a comment to an object or a wire, as long as that is still there, pictures and lines on the diagram, and where the diagram is scrolled to. In the text `about="UID"` on a `FreeLabel` names the object its arrow points to; you cannot draw a new arrow. A control or constant whose type changes gets the standard look.
- `lv write` prints a `note:` for everything it had to leave out. Pass it on.
- A `note:` about an overlap names a spot that your edit made worse: "wire 12 runs behind Add #7", "Comment #30 covers Add #7". Fix it with `lv layout` (below) or say why it stays. An overlap that was there before is not listed. A rebuild that made none says "no new overlaps": do not list the layout to check.
- "Beep.vi #314 lies outside Case Structure #976, so nobody can see it" means that the code runs but the border hides it, and a picture shows its wire leading to nothing. With "It was so before this edit" it is not your doing: tell the user, and leave it unless they ask. `lv layout` moves it back in with `move`, or makes the structure bigger with `space`.
- A new VI comes out clean: the diagram through Clean Up Diagram, the panel lined up with controls left and indicators right, the window sized to fit. Do not place things by hand first, look at it, then change what you do not like.
- It refuses a VI with unsaved changes in LabVIEW, or one that is running there. `--discard` throws away the user's work: ask first.
- The user may have the VI open. Its windows stay where they are and show the new code after the write. Do not close, reopen or `lv refresh` a VI that you wrote with `lv write`.
- `lv run` really runs the VI. Do not run code that moves hardware, deploys, or writes files unless the user asked for that.

## Show the user some code

Do not describe a diagram when you can show it. LabVIEW does not have to be open, and the VI is not changed.

- **Show the piece, not the whole diagram.** After an edit that is `lv see X.vi --changed`. For code you explain, take the uids from `lv read` and run `lv see X.vi --under UID[,UID...]`. `--diagram` is for a question about the diagram as a whole.
- **Mark what you talk about.** `--mark UID[,UID...]` draws a red box around each object, as a pen would. Use it when the object is small in the picture (a constant, a short comment, one node among many) or when the picture has more than about ten objects. `--changed` marks by itself.
- **A big picture hides a small change.** When the picture is over about 1400 px on a side, the tool prints a note. Then take one picture per object, `lv see X.vi --under UID --mark UID`, and show those instead of the big one, or next to it.
- **Look at each picture before you send it.** The change must be in it, and a person must find it in two seconds. If not, crop closer or mark it. Under each picture say what the red box is around.
- Objects in different frames of one Case Structure cannot be in one picture. The tool names those it left out, take a picture of each.
- LabVIEW leaves some old comments out of printed pictures, the ones with an arrow handle that a template brought. The tool says so. Quote their words from `lv read`.

## Show a proposal

When you suggest LabVIEW code, or the user asks how something could be better, show the VI with the change in it. Never draw a diagram in ASCII, Mermaid or pseudocode: `lv mock` has LabVIEW draw the real one, and nothing of the user's is changed.

```sh
lv read "X.vi" -o fix.xml        # then edit fix.xml to what you propose
lv mock fix.xml "X.vi" -o fix.png    # fix.before.png, fix.png and the page fix.html
```

For a VI that does not exist yet, write its text and leave out `X.vi`, or name the path where it would be so that its subVIs are found.

A subVI that is still to be written is a `Placeholder`. Other elements take its outputs as they do those of a `Call`:

```xml
<Placeholder _name="Check Freshness.vi" uid="9001" icon="Take Map Packet.vi">
 <In _name="stamp" type="double" in="11"/>
 <Out _name="fresh?" type="bool"/>
</Placeholder>
```

Say what each part of the change is for. The page shows the objects it names close up, before beside after, with your words over them. Name what is new and what changed by the uids in your text, and write one or two sentences, for somebody who knows the robot and not the code:

```xml
<Change title="Skip old poses" uids="9001,20">A pose that is 200 ms old pulls the robot back.</Change>
```

- `icon` copies the icon of a VI of the project or of LabVIEW, by name or path. Use it when the new subVI is a variant of that one or belongs to its family. Without it the icon is the name. Either way a dashed orange edge says that the VI is not there yet.
- At most seven `In` and seven `Out`, `error in` and `error out` not counted.
- Look at both pictures first, and move what overlaps with `near`, `below` or `push`. Red boxes are around what goes or changes, green ones around what is new or different.
- Show the page: with a tool that renders HTML in the chat when you have one (`html_render`), else link it and put both pictures in your answer, before above after. Say which subVIs do not exist yet.
- Do not write the change into the VI until the user says so. Then make each placeholder a real VI and a `Call`, and use `lv write`.

## Compare and merge

`lv diff` lines start with `-` (gone), `+` (new) or `~` (changed, old -> new). Moved objects, colors and recompiles are not listed. The uids are those of the second file, so `lv see X.vi --under UID` shows the place, and `lv see X.vi --changed` shows all of them.

When git reports a conflict in a `.vi`, the file on disk is still the version of ours. `lv merge X.vi` takes the three versions from git and writes the merge to X.vi, if nothing clashes and LabVIEW accepts it. Then `git add X.vi`. In a rebase, git calls the branch you rebase onto "ours".

With conflicts it writes no VI. It prints each one with the values of base, ours and theirs, and leaves `X.merge.xml`, which has ours at those places. Decide each, edit the XML, then `lv write X.merge.xml X.vi --replace` and delete the XML. Ask the user when both sides changed the same thing on purpose. Merge the `.ctl` typedefs and subVIs a VI uses before the VI itself.

## Tidy the diagram

`lv layout X.vi` lists each object as `x,y width x height` and each wire's corners, in pixels of the whole diagram, then everything that overlaps and everything that lies outside its structure. Operations run in order, all in one call:

- `"space X,Y DX,DY"` is Ctrl+drag: from that point everything right of it moves by DX, everything below by DY, and structures grow. Choose a point inside a loop or case to widen it; a point left of it or above it moves it as a whole. Wires that LabVIEW would send round come out straight, so no `route` is needed after it.
- `"move UID X,Y"` a node, constant, terminal or structure with its contents. `"panel UID X,Y"` a control on the front panel.
- `"route WIRE"` lets LabVIEW route one wire again. `"route WIRE X"` puts its vertical part at column X. `"route WIRE X,Y X,Y"` leads a wire with one end through these points.
- `"clean"` is LabVIEW's Clean Up Diagram. It moves everything. A new VI has had it already, do not use it on a diagram someone drew.

Make the space first, then write the code that goes there.

## The text

```xml
<VI _name="scale.vi" description="Scales a list.">
 <Control _name="in" type="array{double}" uid="1" value="[]" conIdx="0"/>
 <Control _name="error in" type="cluster{bool.status,int32.code,string.source}" uid="2" value="[false,0,]" conIdx="11"/>
 <Constant type="double" uid="3" value="2"/>
 <Structure _name="For Loop" uid="4" count="4.value" label="one item per turn">
  <Tunnel _id="In1" uid="5" mode="index" in="1"/>
  <Tunnel _id="In2" uid="6" in="3"/>
  <Node _name="Multiply" uid="7" inputs="x:5,y:6" outputs="x*y"/>
  <Tunnel _id="Out1" uid="8" mode="index" in="7"/>
 </Structure>
 <Indicator _name="out" type="array{double}" uid="9" value="[]" conIdx="4" in="8"/>
 <Indicator _name="error out" type="cluster{bool.status,int32.code,string.source}" uid="10" value="[false,0,]" conIdx="15" in="2"/>
</VI>
```

- A wire is named where it starts: `uid`, or `uid.output` when the element has several outputs. `inputs="terminal:wire,..."`, nothing after the colon is unwired. List every terminal with the exact name `lv find` gives.
- The common nodes, which need no `lv find`. Their inputs are `x`, or `x` and `y`.

  | inputs | node and its output |
  |---|---|
  | `x` | `Not` `.not. x?`, `Increment` `x+1`, `Decrement` `x-1`, `Negate` `-x`, `Equal To 0?` `x = 0?` |
  | `x`, `y` | `And` `x .and. y?`, `Or` `x .or. y?`, `Not And` `.not. (x .and. y)?`, `Equal?` `x = y?`, `Not Equal?` `x != y?`, `Greater?` `x > y?`, `Less?` `x < y?`, `Greater Or Equal?` `x >= y?`, `Less Or Equal?` `x <= y?`, `Add` `x+y`, `Subtract` `x-y`, `Multiply` `x*y`, `Divide` `x/y` |
  | `t`, `s`, `f` | `Select` `s? t\3Af` |
- In names and text write `:` as `\3A`, `,` as `\2C`, a backslash as `\5C`, a new line as `\0A`.
  Any other `\XX` that `lv read` prints is the character with hex code XX, such as `\5D` for `]`: keep that form when you edit.
- Types: `double single int32 uint16 bool string path`, `array{double}`, `array.2{double}` for 2D, `cluster{double.x,string.name}`, `uint16{Off,On}` for an enum (its value is the index).
- **Loops.** The iteration number is the wire named in `count`. A tunnel with `mode="index"` indexes. A While Loop ends with `<Condition uid="20" value="stop" inputs="value:WIRE"/>`.
- **Shift register.** `<ShiftReg uid="30"><Left uid="31" inputs="value:START" outputs="value"/><Right uid="32" inputs="value:NEXT" outputs="value"/></ShiftReg>`. Inside the loop read `31`, after the loop `32`.
- **Case.** `selectin` is the full wire, `"2.value"`. Every tunnel stands once on the Structure and once in each `CaseFrame`, each with its own uid, inputs before the frames and outputs after them. One frame has `default=""`, except on error and boolean selectors with both frames.
- **Graphs** are `style` on an Indicator: `graph21717` chart (`double`, inside the loop), `graph21703` waveform graph (`array{double}`, `array.2{double}`), `graph21716` XY graph (`cluster{array{double}.X,array{double}.Y}`, or an array of that). Make that cluster with `<Node _name="Bundle" inputs="element:X,element:Y" outputs="output cluster"/>`.
- **SubVI.** `<Call target="Name.vi" uid="40" inputs="..." outputs="..."/>`.

Copy the shapes of a working file when the task is close to one of these in `examples/`: `loop-chart`, `accumulate-across-a-loop`, `cluster-array-loop`, `find-by-key`, `record-update`, `error-case`, `string-command-queue`, `panel-close-event`, `control-group-disable`, `graph-plot-names`, `text-table-read`, `text-table-write`, `log-append`, `path-beside-vi`.

## House style

`error in` on conIdx 11 and `error out` on 15. Inputs left, outputs right. A description on the VI and on each control, a `label` on each structure. Wire every error.

## Limits

- A rebuild needs the text to express the whole VI. When it cannot, `lv write` refuses the edit instead of dropping something: about one in four VIs of a real robot project. An edit in place has no such limit, so write the change as one that goes in place, or make it in LabVIEW. A global VI takes constant edits only. The pages of a tab control are not in the text: what is on them stays, a new control goes below the tab control.
- Breakpoints do not survive an edit.
- A probe works on the diagram of the VI you run, not inside its subVIs. Run the subVI by itself.
- `waiting in a dialog` means that the VI opened one. It is on the user's screen until the run ends, all else runs unseen. An empty path on a file node does that.
