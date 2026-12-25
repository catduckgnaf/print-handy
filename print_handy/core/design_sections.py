"""Where placed parts have material, looked at along straight lines (#2335).

A grid of parallel lines is laid over a rectangle and every triangle is drawn
onto it, so an area is a count of grid cells. The build option comparison uses
this for the open area of a declared vent. It measures shape only.
"""
from __future__ import annotations

import math

GRID_CELLS = 256  # along the longer side of the rectangle
# Moves the lines off the round coordinates designs are drawn on.
_LINE_SHIFT = 0.0137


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


__all__ = ["GRID_CELLS", "grid", "look_along", "placed_triangles"]
