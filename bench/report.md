# Speed of lv, 15 December 2026

Before is 6437e5e, after is 7c90ab6. Windows 11, LabVIEW 2026 64-bit, open unless the heading says closed. `bench.py` made the numbers
and compared the results: 28 of 28 commands and 1354 of 1354 VIs give the same output, files and pictures.

## Commands with LabVIEW open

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

## Commands with LabVIEW closed

Seconds. Each command starts a LabVIEW of its own and quits it at the end. The other commands (read, grep, find, diff) do not use
LabVIEW, so the table above holds for them.

| | before | range | after, again | range |
|---|---:|---:|---:|---:|
| write new | 13.7 | 11.8 to 15.4 | 10.7 | 9.2 to 12.2 |
| write in place | 9.6 | 9.2 to 9.9 | 10.0 | 7.0 to 12.9 |
| write rebuild | 15.2 | 13.2 to 17.3 | 16.3 | 13.7 to 18.6 |
| check | 10.6 | 9.3 to 11.6 | 11.0 | 9.9 to 12.9 |
| run | 13.4 | 11.3 to 17.1 | 7.0 | 6.9 to 7.0 |
| run --probe | 11.6 | 11.3 to 11.9 | 10.2 | 8.7 to 11.7 |
| run --png | 11.0 | 9.3 to 14.1 | 12.7 | 9.2 to 17.2 |
| see panel | 11.0 | 9.2 to 12.8 | 9.9 | 9.3 to 10.4 |
| see --diagram | 10.5 | 10.1 to 11.1 | 12.1 | 11.4 to 12.8 |
| see --under | 10.1 | 8.2 to 12.0 | 10.7 | 10.3 to 11.1 |
| see --changed | 13.1 | 10.6 to 17.1 | 11.9 | 8.4 to 15.3 |
| layout list | 11.8 | 10.2 to 14.3 | 10.8 | 10.5 to 11.1 |
| layout space | 11.9 | 11.3 to 12.4 | 12.0 | one run |
| refresh | 0.5 | 0.4 to 0.5 | 0.2 | 0.1 to 0.3 |
| merge | 8.7 | 6.8 to 9.7 | 9.2 | 7.0 to 13.0 |
| big: layout list | 14.7 | 13.0 to 15.6 | 14.9 | 12.6 to 17.2 |
| big: see --diagram | 11.0 | 10.5 to 11.8 | 13.0 | 10.9 to 15.9 |
| big: write in place | 13.2 | 11.6 to 15.7 | 12.4 | 10.3 to 16.5 |

Mean of up to 3 runs. 14 of 108 runs are left out, because a second LabVIEW or a busy second bench ran at the same time. In some of
the others one or two processes of that bench were there too, so read single rows with care.

Over the 17 commands that start LabVIEW the mean is 11.8 s before and 11.4 s after. That is within the spread, so there is no
measured gain here: LabVIEW's start and exit take most of the time, and they vary more than lv saves. `refresh` does not start
LabVIEW.

`bench.py cli DIR OUT.json --runs 1`, three times for each version with no LabVIEW open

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
- LabVIEW's start: some 11 s for every command while LabVIEW is closed. With LabVIEW open the same commands take 0.2 to 4 s.
