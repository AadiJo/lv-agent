# Vendored

`labview-mcp/` is the offline part of https://github.com/Zuehlke/labview-mcp at v3.7.2 (commit 7d8972fd, MIT): the
AIXML reader and composer, their tables, the node reference and the Python 3.14 runtime. Its MCP server is not here.

Changes in `scripts/aixml-pylabview/`, each marked `lv-agent patch`:

1. `elementwise_join`: arithmetic on arrays of clusters and nested clusters keeps its shape.
2. `Select` takes its output type from `t`/`f`.
3. `vi2aixml.py` tells `Format Into String` from `Format Into File` by the output when the input is not wired.
4. A chart's `History Data` gets the strict type that LabVIEW writes; without it LabVIEW called the VI broken.
5. `move_obj` takes a graph's legend along when the graph moves.
6. `docs/aixml-reference.md` has a row for `Format Into String`.
7. `Composer.keep`: `lvkeep.py` puts objects and wires back where the old VI had them, right after the composer's own
   layout and routing.
8. `Composer.reserved`: the text's own uids. No part takes one before its owner, so an object keeps its uid.
9. `vi2aixml.py` calls a loop tunnel indexing by its `TunnelType` only. An inner DCO alone is a plain tunnel: all 94 cases in
   222 VIs had a scalar source.
10. The skeleton's own parts give way to the text's uids, so a new VI has the numbers of its text, low ones too.
11. `lvheap.rebuild` leaves out the compiled code (`VICD`), which pylabview cannot write back. LabVIEW compiles again on load.
12. More of `Composer.keep`: controls and constants that the text did not change are cut from the old VI, then
    decorations, tab pages, panel scroll position, VI properties, typedef links and polymorphic calls are put back. The place
    of an array or cluster constant is also worked out inside a typedef's holder.
13. A value that leaves a flat sequence through its top or bottom edge still does so after an edit.
14. A loop with "Continue if True" also looks like one: its terminal had the picture of "Stop if True".
15. `vi2aixml.py` reads a comment tied to an object as a `FreeLabel` with `about="uid"`, so an edit keeps it.
16. An edited VI keeps the old place, size and scroll position of the diagram window.
17. An array constant still shows as many elements after an edit.
18. `pylabview/LVmisc.py`: an extended-precision number that is 0, infinite or at the end of its range took 16384 divisions
    of a 4932-digit decimal, 18 s for a VI with a few of them. The loop now compares instead of making an integer each time.
19. `vi2aixml.py` finds the VI names in an Express VI's instance from their end, not with a pattern tried at each byte.
20. The name tables are read once per process, and pylabview looks a code up in its enum instead of building a set of it.
21. `resolve.py` keeps its index of LabVIEW's folders in `%LOCALAPPDATA%\lv-agent\install.json`, good until a folder in it changes.
22. `lvheap.extract` keeps what pylabview made of a VI in `%LOCALAPPDATA%\lv-agent\bundles`, 300 MB at most, found by the VI's
    bytes, its file name and the version of pylabview: the next read, layout or compose of the same VI does not parse it again.
    Since 28 only for the VIs that the native reader leaves to pylabview.
23. `worker.py` loads `traceback` only when it has to show one.
24. `aixml2vi.py` splits a large table in one step where nothing in it is nested or quoted, and packs each value of it once.
25. The composer lists the folder of its 4700 parts once per process and reads each part once.
26. `pylabview/readRSRC.py` no longer puts the current folder first on the import path. It runs inside lv's process.
27. `aixml2vi.build()` composes one file and returns the report. It was the second half of `main()`. `Composer` takes `keep`
    and `reserved` as arguments, before they were set on the class.
28. `viread.py` and `native/` are new. `native/viread.dll` makes of a VI's bytes the same files as `pylabview -x`, in memory,
    without pylabview. It leaves a VI with anything that it does not know to pylabview: files of LabVIEW 2019 and before, and
    constructs that no VI of the corpus of `bench/` has. `lvheap.extract` asks it first and returns a `Taken`, the path of the
    main XML with the files in memory. `lvheap.Bundle` reads from that, and inside `lvheap.in_memory()` nothing is written to
    the folder before somebody needs it. `native/build.ps1` builds the DLL with gcc and writes `viread_tables.h` from
    pylabview's own enums, so run it again after a change of pylabview's read side.
29. `lvpack.py` and `native/heapenc.dll` are new. They write the same file as `pylabview -c`, straight from the trees, and leave
    a VI with anything that they do not know to pylabview. `lvheap.rebuild` and `aixml2vi.build` ask them first.
    `native/build.ps1` builds this DLL too. `python.exe lvpack.py --tables` writes `lvpack_tables.py` from pylabview's enums.
30. Linux: `resolve.py` finds LabVIEW and its add-ons under `/usr/local/natinst`. `native/build.sh` builds `viread.so` and
    `heapenc.so` from the same sources, and `viread.py` and `lvpack.py` load them there.
31. An absolute path of Linux, `/home/x`, is composed and read as one, on every system. Before it lost its `/`.
32. `viread` keeps the print settings that LabVIEW on Linux writes, 32 bytes longer, as a raw section, as pylabview does, and reads
    the `DSEF` links to external functions.

The changes to pylabview, 18, 20 and 26, are entries in `tools/pylabview/patches/patches.json`, which `provision.ps1` applies when it
builds the runtime again. `bench/patches.py` checks that the runtime here has those patches and nothing else.

`pywin32/` is from the PyPI wheel of pywin32 312 for Python 3.14, cut down to what `lv` loads: `pythoncom`, `pywintypes`,
`win32com.client` and `win32com.server`, and the Python files of `win32/lib`.

`systemcore-deploy/` has the files that `setup.ps1` puts on top of NI's add-on of that name, from release
v2027.0.0-alpha-8.3 of https://github.com/ni/wpilib-labview (BSD-3-Clause). The rest of the add-on comes from the release.

- `SC Ask Robot`, `SC Choose Project`, `SC Choose Version`, `SC Deploy Dialog`, `SC Get Project` and `SC Pick Deploy`: NI
  saved them in LabVIEW 2027, so LabVIEW 2026 cannot open them, and the Systemcore menu needs them. LabVIEW 2027 saved them
  for 2026. The diagrams and panels are the same.
- `Stop`, `Start` and `Restart` in `Deployed Project Status`, `Systemcore.txt` and the script `systemcore-deploy`: from NI's
  commit 9a34c556, which is newer than the release. The three VIs are changed: they take the open project, as the other
  commands of the menu do, and show the answer of the script. The robot's own software has to know the three commands too.
  `Systemcore.txt` has no line for `Use the Robot Image's Add-ons.vi`, which is not in NI's release for Windows.

Once a release of NI has all this, the folder can go.
