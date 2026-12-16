r"""Checks that `lv grep` leaves out no file that holds a hit: reads every file of a project and asks lvskip for each word
in the texts, and for one random piece of each word, which files can hold it.

  python bench\skips.py DIR OUT.json      DIR: a folder with VIs. OUT: each miss, and how many files each word leaves

No LabVIEW. Run it with vendor\labview-mcp\tools\pylabview\runtime\python.exe."""
import json
import random
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import lvproject    # noqa: E402
import lvskip       # noqa: E402


def main(folder: Path, out: Path) -> int:
    import resolve  # noqa: TID251  lvfile puts the engine on the path
    files = lvproject.files_in(folder, ".vi", ".ctl")
    texts = lvproject.texts(files, re.compile(""))                          # no word to go by: it reads them all
    holders: dict[str, set[str]] = {}
    for f, text in texts.items():
        for word in lvskip.WORD.findall(text.translate(lvskip.FOLD).lower()):
            holders.setdefault(word, set()).add(str(f))
    anchors = resolve.Resolver().roots
    reader = lvskip.reader_words(anchors)
    project = lvskip.Project(map(str, files), anchors, lambda some, panel_only: {f: lvskip.look(f, panel_only) for f in some})
    rng = random.Random(1)
    asked = set(holders)
    for word in sorted(w for w in holders if len(w) > 4):
        start = rng.randrange(len(word) - 3)
        asked.add(word[start:rng.randint(start + 4, len(word))])
    left: dict[str, int] = {}
    misses: dict[str, list[str]] = {}
    for word in sorted(asked):
        if core := lvskip.core(word, reader):
            found = project.holding(core)
            left[word] = len(found)
            if missed := set().union(*(h for w, h in holders.items() if word in w)) - found:
                misses[word] = sorted(missed)
    out.write_text(json.dumps({"misses": misses, "files that a word leaves": left}, indent=1), encoding="utf8")
    print(f"{len(files)} files, {sum(not t for t in texts.values())} not readable. {len(asked)} words, {len(left)} of them can leave "
          f"files out, {len(misses)} leave out a file that holds them")
    return bool(misses)


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).absolute(), Path(sys.argv[2])))
