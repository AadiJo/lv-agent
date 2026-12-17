r"""Checks that `lv grep` leaves out no file that holds a hit: reads every file of a project and asks lvskip which
files can hold each word in the texts, each two words that follow each other, and one random piece of each phrase.

  python bench\skips.py DIR OUT.json      DIR: a folder with VIs. OUT: each miss, and how many files each phrase leaves

No LabVIEW. Run it with vendor\labview-mcp\tools\pylabview\runtime\python.exe."""
import itertools
import json
import random
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import lvproject    # noqa: E402
import lvskip       # noqa: E402


def main(folder: Path, out: Path) -> int:
    import resolve  # noqa: TID251  lvfile puts the engine on the path
    files = lvproject.files_in(folder, ".vi", ".ctl")
    texts = lvproject.texts(files, re.compile(""))                          # no word to go by: it reads them all
    holders: dict[str, set[str]] = {}
    for f, text in texts.items():
        for phrase in lvskip.PHRASE.findall(text.translate(lvskip.FOLD).lower()):
            holders.setdefault(phrase, set()).add(str(f))
    anchors = resolve.Resolver().roots
    reader = lvskip.reader_phrases(anchors)
    project = lvskip.Project(map(str, files), anchors, lambda some, panel_only: {f: lvskip.look(f, panel_only) for f in some})
    rng = random.Random(1)
    asked: dict[str, set[str]] = {}         # phrase -> the files whose text has it, as far as this has seen
    for phrase, found_in in holders.items():
        words = phrase.split()
        start = rng.randrange(max(1, len(phrase) - 3))
        pieces = {*words, *map(" ".join, itertools.pairwise(words)), phrase[:60].strip(), phrase[start:rng.randint(start + 4, start + 30)].strip()}
        for piece in pieces:
            asked.setdefault(piece, set()).update(found_in)
    left: dict[str, int] = {}
    misses: dict[str, list[str]] = {}
    for phrase, found_in in sorted(asked.items()):
        if core := lvskip.core(phrase, reader):
            found = project.holding(core)
            left[phrase] = len(found)
            if missed := found_in - found:
                misses[phrase] = sorted(missed)
    out.write_text(json.dumps({"misses": misses, "files that a phrase leaves": left}, indent=1), encoding="utf8")
    print(f"{len(files)} files, {sum(not t for t in texts.values())} not readable. {len(asked)} words and phrases, {len(left)} of them can "
          f"leave files out, {len(misses)} leave out a file that holds them")
    return bool(misses)


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).absolute(), Path(sys.argv[2])))
