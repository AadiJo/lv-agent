# Third-party notices

The code of this project is under the [MIT licence](LICENSE). It bundles the software below. The licence texts are in this
repository, at the places named here.

| software | version | licence | text |
|---|---|---|---|
| [labview-mcp](https://github.com/Zuehlke/labview-mcp), Copyright (c) 2026 Zühlke | 3.7.2, commit 7d8972fd, changed | MIT | [LICENSE](vendor/labview-mcp/LICENSE) |
| [pylabview](https://github.com/mefistotelis/pylabview), Copyright (C) 2013 Jessica Creighton, 2019-2020 Mefistotelis | commit 69768647, patched by labview-mcp | MIT | [LICENSE-pylabview.txt](vendor/labview-mcp/tools/pylabview/vendor/LICENSE-pylabview.txt) |
| [Tom Thumb font](vendor/labview-mcp/tools/pylabview/vendor/pylabview/assets/tom-thumb.txt) by Robey Pointer, part of pylabview | | MIT, CC0 or CC BY 3.0 | notice in the file |
| [CPython](https://www.python.org), Copyright (c) Python Software Foundation | 3.14.5 | PSF-2.0 | [python-3.14.5.txt](licenses/python-3.14.5.txt) |
| [Pillow](https://python-pillow.github.io) and the image libraries in it | 12.2.0 | MIT-CMU, and those of the libraries | [pillow-12.2.0.txt](licenses/pillow-12.2.0.txt) |
| [pywin32](https://github.com/mhammond/pywin32), Copyright (c) Mark Hammond, Greg Stein and others | 312, only the parts that are used | BSD-3-Clause | [win32](vendor/pywin32/win32/License.txt), [win32com](vendor/pywin32/win32com/License.txt) |
| [ni/wpilib-labview](https://github.com/ni/wpilib-labview), Copyright (c) National Instruments Corp. | 12 files of `systemcore-deploy`, commit 9a34c556, 10 of them changed | BSD-3-Clause | [LICENSE](vendor/systemcore-deploy/LICENSE) |

[vendor/README.md](vendor/README.md) lists what was changed in labview-mcp and in NI's add-on. Each changed spot in labview-mcp
is marked `lv-agent patch`.

## Inside the Python runtime

`vendor/labview-mcp/tools/pylabview/runtime` is the Windows build of CPython, as labview-mcp ships it. It also has:

| software | licence | text |
|---|---|---|
| `libcrypto-3.dll`: OpenSSL 3.0 | Apache-2.0 | [openssl-3.0.txt](licenses/openssl-3.0.txt) |
| `libffi-8.dll`: libffi | MIT | [python-3.14.5.txt](licenses/python-3.14.5.txt) |
| `_bz2.pyd`: bzip2 | bzip2 licence | [python-3.14.5.txt](licenses/python-3.14.5.txt) |
| `_lzma.pyd`: liblzma of XZ Utils | 0BSD | [liblzma.txt](licenses/liblzma.txt) |
| `pyexpat.pyd`: Expat; `_decimal.pyd`: libmpdec; `python314.dll`: zlib and others | MIT; BSD-2-Clause; zlib | [python-3.14.5-incorporated.rst](licenses/python-3.14.5-incorporated.rst) |
| `vcruntime140.dll` and the Microsoft code linked into the binaries | Microsoft Distributable Code terms | [python-3.14.5.txt](licenses/python-3.14.5.txt) |

## Inside `viread.dll` and `heapenc.dll`

Both are in `vendor/labview-mcp/scripts/aixml-pylabview/native`, next to their source. gcc links these into them:

| software | licence | text |
|---|---|---|
| zlib 1.3.1, only in `viread.dll` | zlib | [zlib-1.3.1.txt](licenses/zlib-1.3.1.txt) |
| the MinGW-w64 runtime | several permissive licences | [mingw-w64-runtime.txt](licenses/mingw-w64-runtime.txt) |

## From NI

The only NI software in this repository is the 12 files of ni/wpilib-labview in the table above. `setup.ps1` downloads LabVIEW,
NI Package Manager and the release of the add-ons from NI. NI's licence agreements apply to LabVIEW and NI Package Manager.

The part templates in `vendor/labview-mcp/scripts/aixml-pylabview/parts` describe single controls, constants and nodes as
LabVIEW saves them in a VI. labview-mcp collected them from VIs and publishes them under its MIT licence.

LabVIEW and National Instruments are trademarks of National Instruments. This project is not made, endorsed or supported by NI
or Emerson.
