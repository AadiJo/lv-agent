# Vendored

`labview-mcp/` is the offline part of https://github.com/Zuehlke/labview-mcp at v3.7.2 (commit 7d8972fd, MIT): the
AIXML reader and composer, their tables, the node reference and the Python 3.14 runtime. Its MCP server is not here.

Changes in `scripts/aixml-pylabview/`, each marked `lv-agent patch`:

1. `elementwise_join`: arithmetic on arrays of clusters and nested clusters keeps its shape.
2. `Select` takes its output type from `t`/`f`.

`pywin32/` is from the PyPI wheel of pywin32 312 for Python 3.14, cut down to what `lv` loads: `pythoncom`, `pywintypes`,
`win32com.client` and `win32com.server`, and the Python files of `win32/lib`.
