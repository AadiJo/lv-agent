# Speed of lv, 15 December 2026

Before is 6437e5e, after is 7c90ab6. Windows 11, LabVIEW 2026 64-bit open all the time. `bench.py` made the numbers and compared
the results: 28 of 28 commands and 1354 of 1354 VIs give the same output, files and pictures.

## Commands

Seconds, median of 3, one process per command. "First" has nothing kept of the VIs, "again" has read them before. `big` is NI's
example Display Continuous Probability Distributions, the others use `examples/scale.xml`.

| | before | after, first | after, again | times faster, again |
|---|---:|---:|---:|---:|
| read small | 0.32 | 0.29 | 0.28 | 1.2 |
| read small -o | 0.32 | 0.27 | 0.18 | 1.8 |
| read big | 1.44 | 1.48 | 0.39 | 3.7 |
| read big --outline | 1.45 | 1.49 | 0.39 | 3.7 |
| grep first run | 50.17 | 23.42 | 21.79 | 2.3 |
| grep again | 0.59 | 0.53 | 0.46 | 1.3 |
| find node | 0.57 | 0.43 | 0.26 | 2.2 |
| find VI | 0.39 | 0.36 | 0.22 | 1.8 |
| diff files | 0.44 | 0.35 | 0.33 | 1.3 |
| diff big | 2.82 | 2.75 | 0.64 | 4.4 |
| write new | 2.59 | 1.28 | 1.10 | 2.4 |
| write in place | 1.52 | 0.50 | 0.45 | 3.4 |
| write rebuild | 2.55 | 0.95 | 0.84 | 3.0 |
| check | 1.26 | 0.23 | 0.25 | 5.0 |
| run | 1.21 | 0.35 | 0.29 | 4.2 |
| run --probe | 1.69 | 0.68 | 0.67 | 2.5 |
| run --png | 1.26 | 0.39 | 0.29 | 4.3 |
| see panel | 1.08 | 0.23 | 0.24 | 4.5 |
| see --diagram | 1.10 | 0.25 | 0.25 | 4.4 |
| see --under | 1.67 | 0.50 | 0.46 | 3.6 |
| see --changed | 1.49 | 0.63 | 0.58 | 2.6 |
| layout list | 1.70 | 0.37 | 0.28 | 6.1 |
| layout space | 1.96 | 0.57 | 0.56 | 3.5 |
| refresh | 1.46 | 0.23 | 0.23 | 6.4 |
| merge | 1.52 | 0.42 | 0.32 | 4.7 |
| big: layout list | 6.44 | 2.68 | 1.68 | 3.8 |
| big: see --diagram | 1.66 | 0.80 | 0.79 | 2.1 |
| big: write in place | 9.90 | 5.45 | 3.60 | 2.7 |

`bench.py cli DIR OUT.json [--first]`

## Single VIs and a new PC

| | before | after, first | after, again |
|---|---:|---:|---:|
| `lv read LVfloatExt.vi` (extended-precision constants) | 15.34 | 0.37 | 0.25 |
| `lv read "Nested Malleable VIs - Lesson 5.vi"` (Express VIs) | 3.33 | 0.88 | 0.83 |
| first `lv write` with an empty `%LOCALAPPDATA%\lv-agent` | 4.21 | 2.33 | |

## Every VI of NI's examples

Seconds of all 16 processes together. "extract" is always a first read, the steps after it find what it kept.

| | before | after | times faster |
|---|---:|---:|---:|
| extract | 357 | 309 | 1.2 |
| read | 503 | 198 | 2.5 |
| scene | 378 | 105 | 3.6 |
| outside | 262 | 51 | 5.1 |
| write new | 778 | 457 | 1.7 |
| write over | 923 | 520 | 1.8 |
| rebuild | 679 | 395 | 1.7 |

`bench.py files DIR OUT.json`

## Where the time was

- Extended-precision constants: pylabview divided a 4932-digit decimal up to 16384 times for one number. 19.4 s of one VI.
- Parsing the same VI again: a layout or a write read it several times, and so did the next command. pylabview is Python, and a
  large VI takes it 1 to 1.5 s. lv now keeps the result by the content of the file.
- A second Python per VI, and `tasklist` at 0.2 s a call, up to several times a command.
- Windows moves a program without a window to the efficiency cores after some 2 s. Python then takes twice as long.
- The index of LabVIEW's folders, the name tables and the list of 4700 parts, read over and over.

## What did not help

- Python's garbage collector: the same time without it, and 470 MB instead of 126 MB.
- LabVIEW on the fast cores while it starts: 6.4 s against 6.9 s in 7 starts each, which spread from 3 to 15 s.

## What is left

- The first read of a large VI, 1.4 s as before, and a rebuild: pylabview's own loops, with no single slow spot.
- The first `lv grep` on a project, 22 s for 1423 files on 16 processes: the same parser.
- LabVIEW's start. A start of its own took 3 to 15 s here, 18 s the first time. With LabVIEW closed the commands were not timed.
