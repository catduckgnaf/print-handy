"""Where placed parts have material, looked at along straight lines (#2335).

A grid of parallel lines is laid over a rectangle and every triangle is drawn
onto it, so an area is a count of grid cells. The build option comparison uses
this for the open area of a declared vent. It measures shape only.

The smallest section along a declared load path is cut exactly instead: each
plane across the path is followed around the triangles it meets, so a thin wall
is not lost between grid lines.
"""
from __future__ import annotations

import itertools
import math

GRID_CELLS = 256  # along the longer side of the rectangle
# Moves the lines off the round coordinates designs are drawn on.
_LINE_SHIFT = 0.0137
MAX_PLANES = 384
TOUCH_MM = 0.05   # sections of two parts this close count as one piece
END_TIE_MM = 1.0  # at an end of the path, strands about equally near it are all on it (a pin hole)
CHUNK = 512       # points compared at once, so a detailed outline does not fill the memory


class SectionError(ValueError):
    """A plane's cut through a part does not close, so its area is not known."""


def placed_triangles(part):
    """An (n, 3, 3) array of a measured part's triangles in assembly coordinates."""
    import numpy as np

    from .assembly_check import apply_transform
    from .orca_adapter import read_stl_triangles
    triangles = np.asarray([[tuple(p) for p in tri] for tri in read_stl_triangles(part["path"])],
                           dtype=float)
    transform = part["report"].transform
    if not transform:
        return triangles
    origin = np.array(apply_transform(transform, (0.0, 0.0, 0.0)))
    turn = np.array([np.array(apply_transform(transform, axis)) - origin
                     for axis in ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))])
    return triangles @ turn + origin


def grid(lo, hi, cells=GRID_CELLS):
    """(u of each column of lines, v of each row, area of one cell) over a rectangle."""
    import numpy as np
    size = [hi[i] - lo[i] for i in range(2)]
    step = max(size) / cells
    counts = [max(1, math.ceil(size[i] / step - 1e-9)) for i in range(2)]
    lines = [lo[i] + (np.arange(counts[i]) + 0.5 + _LINE_SHIFT) * size[i] / counts[i]
             for i in range(2)]
    return lines[0], lines[1], size[0] * size[1] / (counts[0] * counts[1])


def look_along(triangles, us, vs, start, stop):
    """(inside at ``start``, meets a surface before ``stop``) for each line, as [v, u] masks.

    ``triangles`` are (u, v, depth) and belong to one closed solid. A line that
    runs exactly along the shared edge of two triangles counts for one of them.
    """
    import numpy as np
    inside = np.zeros((len(vs), len(us)), dtype=bool)
    crossed = np.zeros_like(inside)
    low, high = triangles.min(axis=1), triangles.max(axis=1)
    near = ((high[:, 0] >= us[0]) & (low[:, 0] <= us[-1]) & (high[:, 1] >= vs[0])
            & (low[:, 1] <= vs[-1]) & (low[:, 2] < stop))
    for tri in triangles[near]:
        (x0, y0, z0), (x1, y1, z1), (x2, y2, z2) = tri.tolist()
        turn = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
        if turn == 0:
            continue  # seen edge on
        i0, i1 = np.searchsorted(us, (min(x0, x1, x2), max(x0, x1, x2)))
        j0, j1 = np.searchsorted(vs, (min(y0, y1, y2), max(y0, y1, y2)))
        if i0 >= i1 or j0 >= j1:
            continue
        u, v = us[i0:i1][None, :], vs[j0:j1][:, None]
        hit = np.ones((j1 - j0, i1 - i0), dtype=bool)
        for a, b in (((x0, y0), (x1, y1)), ((x1, y1), (x2, y2)), ((x2, y2), (x0, y0))):
            # Both triangles of an edge do the same sum, so no line falls between them.
            swap = a > b
            (ax, ay), (bx, by) = (b, a) if swap else (a, b)
            left = ((bx - ax) * (v - ay) - (by - ay) * (u - ax) > 0) != swap
            hit &= left if turn > 0 else ~left
        if not hit.any():
            continue
        along_u = ((z1 - z0) * (y2 - y0) - (z2 - z0) * (y1 - y0)) / turn
        along_v = ((x1 - x0) * (z2 - z0) - (x2 - x0) * (z1 - z0)) / turn
        depth = z0 + along_u * (u - x0) + along_v * (v - y0)
        inside[j0:j1, i0:i1] ^= hit & (depth <= start)
        crossed[j0:j1, i0:i1] |= hit & (depth > start) & (depth < stop)
    return inside, crossed


def _welded(triangles):
    """(points, corner numbers of each triangle) with equal corners made one."""
    import numpy as np
    points, numbers = np.unique(np.round(triangles.reshape(-1, 3), 4), axis=0, return_inverse=True)
    corners = numbers.reshape(-1, 3)
    whole = ((corners[:, 0] != corners[:, 1]) & (corners[:, 1] != corners[:, 2])
             & (corners[:, 2] != corners[:, 0]))
    return points, corners[whole]


def _loops(points, corners, depth):
    """The closed outlines, as (n, 2) arrays, where a plane cuts one closed solid.

    ``points`` are (u, v, depth). An outline around material runs
    counterclockwise and one around a hole clockwise.
    """
    import numpy as np
    above = points[:, 2] > depth
    side = above[corners]
    cut = side.any(axis=1) & ~side.all(axis=1)
    corners, side = corners[cut], side[cut]
    if not len(corners):
        return []
    after, side_after = np.roll(corners, -1, axis=1), np.roll(side, -1, axis=1)
    row = np.arange(len(corners))
    down, up = np.argmax(side & ~side_after, axis=1), np.argmax(~side & side_after, axis=1)
    # Each crossed edge is (its corner below, its corner above), the same from both triangles.
    start = np.stack((after[row, down], corners[row, down]), axis=1)
    end = np.stack((corners[row, up], after[row, up]), axis=1)
    low, high = points[start[:, 0]], points[start[:, 1]]
    share = ((depth - low[:, 2]) / (high[:, 2] - low[:, 2]))[:, None]
    places = low[:, :2] + share * (high[:, :2] - low[:, :2])
    number = {tuple(edge): i for i, edge in enumerate(start.tolist())}
    follow = [number.get(tuple(edge)) for edge in end.tolist()]
    if len(number) != len(start) or None in follow or len(set(follow)) != len(follow):
        raise SectionError("a cut through a part does not close")
    out, seen = [], [False] * len(follow)
    for first in range(len(follow)):
        loop, at = [], first
        while not seen[at]:
            seen[at] = True
            loop.append(at)
            at = follow[at]
        if loop:
            out.append(places[loop])
    return out


def _signed_area(loop):
    import numpy as np
    ahead = np.roll(loop, -1, axis=0)
    return float((loop[:, 0] * ahead[:, 1] - ahead[:, 0] * loop[:, 1]).sum()) / 2.0


def _around(loop, point):
    """Whether an outline goes around a point."""
    import numpy as np
    ahead = np.roll(loop, -1, axis=0)
    spans = (loop[:, 1] > point[1]) != (ahead[:, 1] > point[1])
    a, b = loop[spans], ahead[spans]
    u = a[:, 0] + (point[1] - a[:, 1]) * (b[:, 0] - a[:, 0]) / (b[:, 1] - a[:, 1])
    return bool((u > point[0]).sum() % 2)


def _distance(points, loop):
    """The least distance from any of the points to an outline."""
    import numpy as np
    way = np.roll(loop, -1, axis=0) - loop
    size = np.maximum((way ** 2).sum(axis=1), 1e-18)
    best = math.inf
    for first in range(0, len(points), CHUNK):
        offset = points[first:first + CHUNK, None, :] - loop[None, :, :]
        share = np.clip((offset * way).sum(axis=2) / size, 0.0, 1.0)
        best = min(best, float(((offset - share[:, :, None] * way) ** 2).sum(axis=2).min()))
    return math.sqrt(best)


def _cross(one, other):
    """Whether two outlines cross."""
    import numpy as np
    way, ahead = np.roll(one, -1, axis=0) - one, np.roll(other, -1, axis=0)
    other_way = ahead - other

    def turn(a, b):
        return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]

    for first in range(0, len(one), CHUNK):
        start, along = one[first:first + CHUNK, None, :], way[first:first + CHUNK, None, :]
        sides = turn(along, other[None] - start) * turn(along, ahead[None] - start)
        others = (turn(other_way[None], start - other[None])
                  * turn(other_way[None], start + along - other[None]))
        if ((sides < 0) & (others < 0)).any():
            return True
    return False


def _pieces(loops):
    """[(area, [outline, its holes...])] of one solid's cut."""
    areas = [_signed_area(loop) for loop in loops]
    if sum(areas) < 0:  # a mesh drawn inside out
        areas = [-area for area in areas]
    pieces = [[area, [loop]] for area, loop in zip(areas, loops, strict=True) if area > 0]
    for area, loop in zip(areas, loops, strict=True):
        if area < 0:
            around = [piece for piece in pieces if _around(piece[1][0], loop[0])]
            if not around:
                raise SectionError("a cut through a part has a hole outside its outline")
            piece = min(around, key=lambda p: abs(_signed_area(p[1][0])))
            piece[0] += area
            piece[1].append(loop)
    return pieces


def _inside(loops, point):
    return sum(_around(loop, point) for loop in loops) % 2 == 1


def _apart(one, other):
    """Whether the rectangles around two pieces, whose first outline is the outer one, are apart."""
    a, b = one[0], other[0]
    return bool((a.min(axis=0) - TOUCH_MM > b.max(axis=0)).any()
                or (b.min(axis=0) - TOUCH_MM > a.max(axis=0)).any())


def _touch(one, other):
    """Whether two pieces of one plane, given as outlines, touch."""
    if _apart(one, other):
        return False
    return any(min(_distance(p, q), _distance(q, p)) <= TOUCH_MM for p in one for q in other)


def _overlap(one, other):
    """Whether pieces of two neighboring planes lie over each other."""
    if _apart(one, other):
        return False
    for a, b in ((one, other), (other, one)):
        if any(_inside(b, point) for point in a[0][::max(1, len(a[0]) // 32)]):
            return True
    return any(_cross(p, q) for p in one for q in other) or _touch(one, other)


def _strands(solids, depth):
    """[(area, distance from the path, its pieces)] of the material in one plane.

    Pieces that touch, of the same part or another, are one strand.
    """
    import numpy as np
    rest = [piece for points, corners in solids for piece in _pieces(_loops(points, corners, depth))]
    path, out = np.zeros((1, 2)), []
    while rest:
        joined, rest = [rest[0]], rest[1:]
        for piece in joined:  # grows while it is read
            touches = [_touch(piece[1], other[1]) for other in rest]
            joined += [other for other, near in zip(rest, touches, strict=True) if near]
            rest = [other for other, near in zip(rest, touches, strict=True) if not near]
        off = min(0.0 if _inside(loops, path[0]) else min(_distance(path, loop) for loop in loops)
                  for _area, loops in joined)
        out.append((sum(area for area, _loops_ in joined), off, [loops for _area, loops in joined]))
    return out


def _carried(planes, links):
    """The strands of each plane that material reaches from the first plane, as sets of numbers."""
    nearest = min(off for _area, off, _pieces_ in planes[0])
    reached = [{i for i, strand in enumerate(planes[0]) if strand[1] <= nearest + END_TIE_MM}]
    for pairs in links:
        reached.append({after for before, after in pairs if before in reached[-1]})
    return reached


def _planes(depths, length):
    """The depths to cut at: beside and between the corners, where a section can be smallest."""
    import numpy as np
    inner = depths[(depths > 0) & (depths < length)]
    levels = np.unique(np.round(np.concatenate(([0.0, length], inner)), 3))
    spans = [(a, b) for a, b in itertools.pairwise(levels.tolist()) if b - a > 0.002]
    if len(spans) > MAX_PLANES:
        return ((np.arange(MAX_PLANES) + 0.5) * length / MAX_PLANES).tolist()
    middles = [(a + b) / 2.0 for a, b in spans]
    if 3 * len(spans) > MAX_PLANES:
        return middles
    return sorted([*middles, *(a + 0.001 for a, _b in spans), *(b - 0.001 for _a, b in spans)])


def smallest_section(solids, start, end, expired=lambda: False):
    """(area in mm2, how far along it is, greatest distance of the material from the path).

    ``solids`` are :func:`placed_triangles` arrays of closed solids and the
    planes stand across the straight line from ``start`` to ``end``. Material
    counts when it runs from one end to the other, also where it splits around
    a hole. The distance is None when a plane met no material, and the area is then 0.
    Raises TimeoutError once ``expired()``.
    """
    import numpy as np
    start = np.asarray(start, dtype=float)
    way = np.asarray(end, dtype=float) - start
    length = float(np.sqrt((way ** 2).sum()))
    way /= length
    u = np.cross(np.eye(3)[int(np.argmin(np.abs(way)))], way)
    u /= np.sqrt((u ** 2).sum())
    frame = np.stack((u, np.cross(way, u), way), axis=1)
    cut = [_welded((triangles - start) @ frame) for triangles in solids]
    depths = np.concatenate([points[:, 2] for points, _corners in cut]) if cut else np.zeros(0)
    where, planes = _planes(depths, length), []
    for depth in where:
        if expired():
            raise TimeoutError
        planes.append(_strands(cut, depth))
        if not planes[-1]:
            return 0.0, depth, None
    links = []
    for one, other in itertools.pairwise(planes):
        if expired():
            raise TimeoutError
        links.append({(i, j) for i, a in enumerate(one) for j, b in enumerate(other)
                      if any(_overlap(p, q) for p in a[2] for q in b[2])})
    # Strands around a hole split and meet again, so both ends reach them. A rib that
    # stops on the way is reached from one end only and carries nothing across.
    there = _carried(planes, links)
    back = _carried(planes[::-1], [{(j, i) for i, j in pairs} for pairs in links[::-1]])[::-1]
    best, away = None, 0.0
    for depth, strands, numbers in zip(where, planes, map(set.intersection, there, back), strict=True):
        if not numbers:
            raise SectionError("the material does not run along the path from end to end")
        area = sum(strands[i][0] for i in numbers)
        away = max(away, min(strands[i][1] for i in numbers))
        if best is None or area < best[0] - 1e-6:
            best = area, depth
    return best[0], best[1], away


__all__ = ["GRID_CELLS", "SectionError", "grid", "look_along", "placed_triangles", "smallest_section"]
