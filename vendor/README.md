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

`pywin32/` is from the PyPI wheel of pywin32 312 for Python 3.14, cut down to what `lv` loads: `pythoncom`, `pywintypes`,
`win32com.client` and `win32com.server`, and the Python files of `win32/lib`.
