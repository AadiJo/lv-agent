"""Checks that the bundled pylabview is its vendored source plus patches.json, as provision.ps1 builds it: a change made
only in the bundle is lost the next time somebody provisions it. Prints the files that differ."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "vendor/labview-mcp/tools/pylabview"
SOURCE, BUNDLE = HERE / "vendor/pylabview", HERE / "runtime/app/pylabview"


def differences() -> list[str]:
    files = {f"pylabview/{f.name}": f.read_bytes() for f in SOURCE.iterdir() if f.is_file()}
    wrong = []
    for p in json.loads((HERE / "patches/patches.json").read_text(encoding="utf8"))["patches"]:
        old, find = files[p["file"]], p["find"].encode()
        if (n := old.count(find)) != 1:
            wrong.append(f"patch {p['id']}: its text is {n} times in {p['file']}")
        files[p["file"]] = old.replace(find, p["replace"].encode())
    return wrong + [f"{name}: the bundle has something else than the source with its patches"
                    for name, data in files.items() if (BUNDLE.parent / name).read_bytes() != data]


if __name__ == "__main__":
    raise SystemExit("\n".join(differences()) or None)
