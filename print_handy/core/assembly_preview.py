"""One picture of several parts in their declared places (#2230, G7).

Offline: numpy and Pillow, no OpenSCAD, no display. Two views (three-quarter
and top) are drawn with a depth buffer, so a part behind another is hidden by
it; plate_thumbnail's back-to-front order is not enough for parts that touch.
Each part has its own color and a legend names it. The picture has a fixed
size, and the work is limited: past :data:`MAX_PIXELS`, or once ``expired()``
says so, :class:`TooMuchWork` is raised instead of a partial picture.
"""
from __future__ import annotations

import io
from pathlib import Path

TILE_PX = 480
MAX_PIXELS = 120_000_000    # pixels tested over both views
_CHUNK_PIXELS = 500_000     # tested at once, which bounds the memory
_BACKGROUND = (24, 28, 34)
_REFERENCE = (150, 156, 165)
_COLORS = ((52, 140, 214), (232, 142, 44), (84, 172, 96), (206, 84, 84), (152, 118, 196),
           (190, 160, 60), (70, 178, 178), (216, 120, 170), (120, 140, 80), (160, 110, 80),
           (110, 130, 200), (220, 190, 150))


class TooMuchWork(RuntimeError):
    """The picture would take more time or pixels than one may."""


def _placed(path, transform):
    """The part's triangles in assembly coordinates, as an (n, 3, 3) array."""
    import numpy as np
    from .assembly_check import _rotation_rows
    from .orca_adapter import read_stl_triangles
    from .plate_thumbnail import _triangle_array
    rows = np.array(_rotation_rows(transform.get("rotate_deg") or (0.0, 0.0, 0.0)))
    move = np.array(transform.get("translate_mm") or (0.0, 0.0, 0.0), dtype=float)
    return _triangle_array(read_stl_triangles(Path(path))) @ rows.T + move


def _view(tris, colors, top, expired):
    """One (TILE_PX, TILE_PX, 3) view and the number of pixels it tested."""
    import numpy as np
    from .plate_thumbnail import _basis
    right, up, forward = (np.array(v) for v in _basis(top))
    x, y, depth = tris @ right, -(tris @ up), tris @ forward
    span = max(np.ptp(x), np.ptp(y), 1e-6)
    scale = TILE_PX * 0.88 / span
    x = (x - (x.min() + x.max()) / 2) * scale + TILE_PX / 2
    y = (y - (y.min() + y.max()) / 2) * scale + TILE_PX / 2
    normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    light = np.array([-0.35, -0.5, 0.8]) / np.linalg.norm([-0.35, -0.5, 0.8])
    shade = 0.45 + 0.55 * np.abs(normals @ light) / np.where(lengths > 0, lengths, 1.0)
    painted = np.clip(colors * shade[:, None], 0, 255).astype(np.uint8)

    area = (x[:, 1] - x[:, 0]) * (y[:, 2] - y[:, 0]) - (y[:, 1] - y[:, 0]) * (x[:, 2] - x[:, 0])
    left, over = np.floor(x.min(axis=1)).astype(int), np.floor(y.min(axis=1)).astype(int)
    # The box each triangle is tested in, rounded up so equal boxes go together.
    wide = np.ceil(x.max(axis=1)).astype(int) - left + 1
    high = np.ceil(y.max(axis=1)).astype(int) - over + 1
    sizes = np.array([1, 2, 4, 8, 16, 32, 64, 128, 256, TILE_PX + 2])
    wide, high = (sizes[np.searchsorted(sizes, v)] for v in (wide, high))
    seen = np.abs(area) > 1e-9      # edge on, it covers nothing
    tested = int((wide * high)[seen].sum())
    if tested > MAX_PIXELS:
        raise TooMuchWork("its parts are too detailed to draw here")
    nearest = np.full(TILE_PX * TILE_PX, np.inf)
    owner = np.full(TILE_PX * TILE_PX, -1)
    for w, h in np.unique(np.stack([wide, high], axis=1)[seen], axis=0):
        members = np.flatnonzero(seen & (wide == w) & (high == h))
        step = max(1, _CHUNK_PIXELS // int(w * h))
        for start in range(0, len(members), step):
            if expired():
                raise TooMuchWork("the time limit for drawing ran out")
            ids = members[start:start + step]
            px = left[ids, None, None] + np.arange(w)[None, None, :]
            py = over[ids, None, None] + np.arange(h)[None, :, None]
            cx, cy = px + 0.5, py + 0.5

            def corner(values, n, ids=ids):
                return values[ids, n][:, None, None]
            weights = [((corner(x, b) - cx) * (corner(y, c) - cy)
                        - (corner(y, b) - cy) * (corner(x, c) - cx)) / area[ids][:, None, None]
                       for b, c in ((1, 2), (2, 0), (0, 1))]
            inside = (np.minimum(np.minimum(*weights[:2]), weights[2]) >= -1e-9)
            inside &= (px >= 0) & (px < TILE_PX) & (py >= 0) & (py < TILE_PX)
            far = sum(weight * corner(depth, n) for n, weight in enumerate(weights))[inside]
            at = (py * TILE_PX + px)[inside]
            which = np.broadcast_to(ids[:, None, None], inside.shape)[inside]
            closer = far < nearest[at]
            far, at, which = far[closer], at[closer], which[closer]
            # Written farthest first, so the nearest one of this batch stays.
            order = np.argsort(-far, kind="stable")
            nearest[at[order]], owner[at[order]] = far[order], which[order]
    image = np.empty((TILE_PX * TILE_PX, 3), dtype=np.uint8)
    image[:] = _BACKGROUND
    image[owner >= 0] = painted[owner[owner >= 0]]
    return image.reshape(TILE_PX, TILE_PX, 3), tested


def render(parts, *, title, expired=lambda: False) -> bytes:
    """A PNG of ``parts``, each ``(name, STL path, assembly_transform, is reference)``."""
    import numpy as np
    from PIL import Image, ImageDraw
    meshes = [_placed(path, transform) for _name, path, transform, _ref in parts]
    if not all(len(mesh) and np.isfinite(mesh).all() for mesh in meshes):
        raise ValueError("a part has no triangles or no finite place")
    colors, count = [], 0
    for *_rest, reference in parts:
        colors.append(_REFERENCE if reference else _COLORS[count % len(_COLORS)])
        count += not reference
    tris = np.concatenate(meshes)
    paint = np.concatenate([np.tile(np.array(color, dtype=float), (len(mesh), 1))
                            for mesh, color in zip(meshes, colors, strict=True)])
    views = [_view(tris, paint, top, expired)[0] for top in (False, True)]

    head, row = 24, 18
    sheet = Image.new("RGB", (TILE_PX * 2, head + TILE_PX + row * ((len(parts) + 1) // 2) + 8),
                      _BACKGROUND)
    draw = ImageDraw.Draw(sheet)

    def write(at, text):
        # Pillow's built-in font may hold Latin letters only.
        draw.text(at, str(text).encode("ascii", "replace").decode(), fill=(235, 238, 242))
    for number, view in enumerate(views):
        sheet.paste(Image.fromarray(view), (number * TILE_PX, head))
    size = np.ptp(tris.reshape(-1, 3), axis=0)
    write((8, 6), f"{title}: " + " x ".join(f"{round(float(v), 1):g}" for v in size) + " mm")
    write((TILE_PX + 8, 6), "Top view")
    for number, ((name, *_mid, reference), color) in enumerate(zip(parts, colors, strict=True)):
        x, y = 8 + number % 2 * TILE_PX, head + TILE_PX + 4 + number // 2 * row
        draw.rectangle([x, y, x + 11, y + 11], fill=color)
        write((x + 18, y), str(name)[:60] + (" (reference, not printed)" if reference else ""))
    out = io.BytesIO()
    sheet.save(out, format="PNG")
    return out.getvalue()


__all__ = ["MAX_PIXELS", "TILE_PX", "TooMuchWork", "render"]
