"""The corners of a wire: LabVIEW's two forms of them, the joints it tells and the table in the VI file. No LabVIEW here.

Points are (x, y) in absolute diagram pixels, except in `stretch` and `bend`, which take the (y, x) of the file.
"""
from collections.abc import Container, Iterator
from typing import NamedTuple

import lvfile  # noqa: F401  first: it sets the path to the engine
import wire_tree
from lvdiagram import Box

type Point = tuple[int, int]

N, S, W, E = (0, -1), (0, 1), (-1, 0), (1, 0)
START = {N: 1, W: 2, S: 4, E: 8}
THICK = 2       # pixels that a piece of a wire reaches to each side of its line


def paths(joints: list[int]) -> list[list[Point]]:
    """Corners of a wire from its source to each end, out of the numbers of LabVIEW's Joints[]: x, y, kind, links and
    the index of the next joint up, down, left and right. A later path starts at the branch point it leaves from."""
    js = [joints[i:i + 8] for i in range(0, len(joints), 8)]
    if not js:
        return []
    out, seen = [], set()

    def go(i, line):
        seen.add(i)
        line.append(tuple(js[i][:2]))
        rest = [n for n in js[i][4:] if n >= 0 and n not in seen]
        ends = not rest or i and js[i][2]                     # a wire can run on through a terminal
        if ends:
            out.append(line)
        for k, n in enumerate(rest):
            go(n, line if k == 0 and not ends else [tuple(js[i][:2])])
    go(0, [])
    return [[p for k, p in enumerate(l) if k in (0, len(l) - 1) or not _straight(l[k - 1], p, l[k + 1])] for l in out]


def _straight(a, b, c):
    return a[0] == b[0] == c[0] or a[1] == b[1] == c[1]


def _through(src, corners, end):
    """The right-angled line from src through the corners to end. It leaves and arrives level where it can."""
    line = [src]
    for p in corners:
        if p[0] != line[-1][0] and p[1] != line[-1][1]:
            line.append((p[0], line[-1][1]))
        line.append(p)
    a, b = line[-1], end
    if a[0] != b[0] and a[1] != b[1]:
        if len(line) > 1 and line[-2][0] == a[0]:  # it came vertically: level, vertical, level
            mid = (a[0] + b[0]) // 2
            line += [(mid, a[1]), (mid, b[1])]
        else:
            line.append((a[0], b[1]))
    line.append(b)
    line = [p for k, p in enumerate(line) if k == 0 or p != line[k - 1]]
    k = 1
    while k < len(line) - 1:
        if _straight(*line[k - 1:k + 2]):
            del line[k]
        else:
            k += 1
    return line


def _two_ended(line):
    """The wire table of one line: joints, first direction, then a direction and a length per middle segment."""
    size = lambda a, b: abs(a[0] - b[0]) + abs(a[1] - b[1])
    num = lambda v: f"{v:02X}" if v < 255 else f"FF{v:04X}"
    steps = list(zip(line, line[1:]))
    way = [((b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1])) for a, b in steps]
    return (f"{len(line):02X}{START[way[0]]:02X}" + "".join("01" if d in (N, W) else "00" for d in way[1:])
            + "".join(num(size(*s)) for s in steps[:-1]))


def table(src: Point, ends: list[Point], corners: int | list[Point]) -> str:
    """The wire table from src to its ends. One number: the column of the vertical part, any wire. Points: one end only."""
    if len(ends) == 1:
        if isinstance(corners, int):
            corners = [(corners, src[1]), (corners, ends[0][1])]
        return _two_ended(_through(src, corners, ends[0]))
    if not isinstance(corners, int):
        raise ValueError("a wire with several ends takes one number, the x of its vertical part")
    t = wire_tree.encode([(y - src[1], x - src[0]) for x, y in ends], corners - src[0])
    if not t:
        left, right = src[0] + 1, min(x for x, _ in ends) - 1
        raise ValueError(f"x={corners} does not work, " + (f"it can be {left} to {right}" if left <= right else "an end lies left of the source. Use the automatic route"))
    return t


def _overshoots(lines):
    """Whether a wire from left to right runs past its last end, or back past its source."""
    left, right = lines[0][0][0], [l[-1][0] for l in lines]
    xs = [x for l in lines for x, _ in l]
    return left < min(right) and (max(xs) > max(right) or min(xs) < left)


def detour(before: list[int], after: list[int]) -> tuple[Point, list[Point], int] | None:
    """LabVIEW's make-space sends some wires past their target and back. For such a wire, its source, its ends and the
    column that keeps the old distance from the vertical part to the first end. None for a wire that is fine."""
    old, new = paths(before), paths(after)
    if not (old and new and _overshoots(new)) or _overshoots(old):
        return None
    src, ends = new[0][0], [l[-1] for l in new]
    end, near = old[0][-1][0], min(x for x, _ in ends)
    col = next((x for (x, _), (x2, _) in reversed(list(zip(old[0], old[0][1:]))) if x == x2), (old[0][0][0] + end) // 2)
    return src, ends, min(max(ends[0][0] - (end - col), src[0] + 1), near - 1)


def pieces(joints: list[int]) -> Iterator[Box]:
    """The straight pieces of a wire as rectangles, as thick as `hits` needs to see them at all."""
    for line in paths(joints):
        for (x, y), (x2, y2) in zip(line, line[1:]):
            yield Box(min(y, y2) - THICK, min(x, x2) - THICK, max(y, y2) + THICK, max(x, x2) + THICK)


class _Walk(NamedTuple):
    """A wire table, walked from its source."""
    spot: list[Point]                                         # the joints
    pieces: list[tuple[int, int, Point, int]]                 # (from joint, to joint, direction, length)
    last: list[int]                                           # the joints where an end is
    sizes: int                                                # so many lengths are in the table, at its end


def _step(p: Point, d: Point, size: int) -> Point:
    return p[0] + d[0] * size, p[1] + d[1] * size


def _walk(table: str, ends: list[Point]) -> _Walk | None:
    """`ends` are the wire's hotpoints (y, x), the source first. None for a table that this cannot read."""
    raw = bytes.fromhex(table)
    spot, pieces, last = [ends[0]], [], []
    if len(ends) == 2:                                        # [n] [start] [n-2 turns] [n-2 lengths]: the last is not written
        n, flat = raw[0], raw[1] in (2, 8)
        back = [raw[1] in (1, 2)] + [b == 1 for b in raw[2:n]]
        sizes = _lengths(raw[n:])
        if len(back) != n - 1 or len(sizes) != n - 2:
            return None
        for i in range(n - 1):
            d = (0, -1 if back[i] else 1) if (i % 2 == 0) == flat else (-1 if back[i] else 1, 0)
            size = sizes[i] if i < n - 2 else abs(ends[1][0] - spot[-1][0]) + abs(ends[1][1] - spot[-1][1])
            pieces.append((i, i + 1, d, size))
            spot.append(_step(spot[-1], d, size))
        return _Walk(spot, pieces, [n - 1], n - 2)
    read = wire_tree.parse(table)                             # a tree, read as wire_tree.walk reads it
    if not read:
        return None
    _, codes, sizes, mask, marks = read
    first = wire_tree.starting(mask)
    if sizes is None or first is None:
        return None
    j, d, stack = 0, first[0], [(0, first[1:])] if len(first) > 1 else []
    for joint, code in enumerate(codes + [None]):
        if joint >= len(sizes):
            return None
        pieces.append((j, len(spot), d, sizes[joint]))
        spot.append(_step(spot[j], d, sizes[joint]))
        j = len(spot) - 1
        if code is not None and joint in marks or code in (None, 3):
            last.append(j)
        if code == 3:
            while stack and not stack[-1][1]:
                stack.pop()
            if not stack:
                return None
            j, dirs = stack[-1]
            d = dirs.pop(0)
        elif code in wire_tree.BRANCH:
            dirs = wire_tree.leaving(code, d)
            d = dirs.pop(0)
            stack.append((j, dirs))
        elif code in (0, 1):
            d = ((1, 0) if code == 0 else (-1, 0)) if d[1] else ((0, 1) if code == 0 else (0, -1))
        elif code not in (None, 2):
            return None
    return _Walk(spot, pieces, last, len(sizes)) if len(pieces) == len(sizes) and len(last) == len(ends) - 1 else None


def joints(table: str, ends: list[Point]) -> list[int] | None:
    """The numbers of LabVIEW's Joints[] for a wire that has this table and these hotpoints (y, x), the source first.
    None when the table does not lead to them: LabVIEW draws such a wire anew."""
    if len(bytes.fromhex(table)) < 2 or table.startswith(("00", "01")):
        (y, x), (y2, x2) = ends[0], ends[-1]
        if ends[0] == ends[-1]:                               # two things that touch
            return [x, y, 1, 0, -1, -1, -1, -1]
        if len(ends) != 2 or y != y2 and x != x2:
            return None
        way = (y2 > y) - (y2 < y), (x2 > x) - (x2 < x)
        walk = _Walk([*ends], [(0, 1, way, 0)], [1], 0)
    elif not (walk := _walk(table, ends)) or sorted(walk.spot[j] for j in walk.last) != sorted(ends[1:]):
        return None
    links = [[-1] * 4 for _ in walk.spot]                     # up, down, left, right
    for a, b, d, _ in walk.pieces:
        k = ((-1, 0), (1, 0), (0, -1), (0, 1)).index(d)
        links[a][k], links[b][k ^ 1] = b, a
    out = []
    for j, ((y, x), to) in enumerate(zip(walk.spot, links)):
        out += [x, y, int(not j or j in walk.last), min(sum(n >= 0 for n in to), 3), *to]
    return out


def stretch(table: str | None, ends: list[Point], axis: int, line: int, by: int, held: Container[int] = ()) -> tuple[list[Point], str | None] | None:
    """A wire after a push: what is at or past `line` on `axis` (0 down, 1 right) moved on by `by`, so each piece that
    crosses the line is that much longer. `ends` are the wire's old hotpoints (y, x), the source first. The ends
    numbered in `held` stay where they are, and so does what the wire has level with them.
    Returns (the ends, the table) as they are now, or None for a wire that it cannot lead to those ends."""
    raw = bytes.fromhex(table or "")
    moved = lambda i, k, v: v + by * (k == axis and v >= line and i not in held)
    now: list[Point] = [(moved(i, 0, y), moved(i, 1, x)) for i, (y, x) in enumerate(ends)]
    pack = lambda sizes: b"".join(bytes([v]) if v < 255 else bytes([255, v >> 8, v & 255]) for v in sizes)
    if len(ends) == 2 and (len(raw) < 2 or raw[0] < 2):       # one straight piece: it gets longer, or goes along whole
        along = abs(ends[0][1 - axis] - ends[1][1 - axis]) <= 2
        return (now, table) if along or now[0][axis] - ends[0][axis] == now[1][axis] - ends[1][axis] else None
    walk = _walk(table or "", ends)
    if not walk:
        return None
    spot, pieces, _, sizes = walk
    last: dict[int, int] = {}                                 # joint -> end
    head = raw[:len(raw) - len(pack([p[3] for p in pieces[:sizes]]))]
    for j in walk.last:                                       # which end each one is
        end = [i for i in range(1, len(ends)) if abs(spot[j][0] - ends[i][0]) + abs(spot[j][1] - ends[i][1]) <= 2 and i not in last.values()]
        if not end:
            return None
        last[j] = end[0]
    past = [p[axis] >= line for p in spot]
    stay = {j for j, i in last.items() if i in held} | ({0} if 0 in held else set())
    while stay:                                               # what is level with an end that stays, stays
        j = stay.pop()
        if past[j]:
            past[j] = False
            stay |= {b if a == j else a for a, b, d, _ in pieces if j in (a, b) and not d[axis]}
    out = [size + by * d[axis] * (past[b] - past[a]) for a, b, d, size in pieces]
    if min(out, default=1) < 1:
        return None
    spot[0] = now[0]
    for (a, b, d, _), size in zip(pieces, out):
        spot[b] = _step(spot[a], d, size)
    if any(abs(spot[j][0] - now[i][0]) + abs(spot[j][1] - now[i][1]) > 2 for j, i in last.items()):
        return None
    return now, (head + pack(out[:sizes])).hex().upper()


def _lengths(raw):
    """The lengths at the end of a wire table: one byte each, FF and two bytes from 255 on."""
    sizes, i = [], 0
    while i < len(raw):
        if raw[i] == 255:
            sizes.append(raw[i + 1] << 8 | raw[i + 2])
            i += 3
        else:
            sizes.append(raw[i])
            i += 1
    return sizes


def bend(table: str | None, dy: int, dx: int, first=False) -> str | None:
    """A two-ended wire table whose far end moved by (dy, dx), the corners kept: the last piece that way takes it up,
    or the first one with `first`, which is how a start that moved by (-dy, -dx) is told.
    None when it needs other corners."""
    raw = bytes.fromhex(table or "")
    if len(raw) < 2 or raw[0] < 2:
        return None
    n, start = raw[0], raw[1]
    flat = start in (2, 8)
    back = [start in (1, 2)] + [b == 1 for b in raw[2:n]]
    sizes = _lengths(raw[n:])
    if len(back) != n - 1 or len(sizes) != n - 2:
        return None
    for d, level in ((dx, True), (dy, False)):
        if not d:
            continue
        own = [k for k in range(n - 1) if (k % 2 == 0) == (flat == level)]
        if not own:
            return None
        k = own[0] if first else own[-1]
        if k == n - 2:                                        # the last piece's length is not written
            continue
        sizes[k] += -d if back[k] else d
        if sizes[k] < 1:
            return None
    out = bytes([n, start]) + bytes(int(b) for b in back[1:])
    for v in sizes:
        out += bytes([v]) if v < 255 else bytes([255, v >> 8, v & 255])
    return out.hex().upper()
