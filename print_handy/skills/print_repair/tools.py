"""The print repair skill's callable tools: JSON schemas and a bounded dispatcher (#1777).

Each tool is a deterministic Print Handy function with an OpenAI-compatible
function schema. A model picks and sequences them; ``Session.run`` executes
one call and returns a JSON-able dict. Tools only read model files inside
the session's workspace (the job folder): a ``mesh`` argument is a path
relative to it, and anything outside, absent, or of another type is refused
before any work. Every mesh is loaded and welded once per session.

Diagnosis tools are read-only. A repair tool writes a new mesh only when the
geometry actually changes, and reports that volume change. A repair that
cannot be done returns an error and does not leave a copy behind.
``slice_probe`` slices a file with the printer's current profile through the
slicer the caller gives the session; the fix session runs it on the original
and on each repaired copy to check the repair (#1777).
"""
from __future__ import annotations

import json
import logging
import math
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import numpy as np

from ...core import layer_scan, mesh_diagnosis, mesh_repair, plane_cut, support_clearance

logger = logging.getLogger(__name__)

MESH_SUFFIXES = ('.stl', '.3mf')
MAX_MESH_BYTES = 512 * 1024 * 1024
MAX_ITEMS = 60


class ToolError(ValueError):
    """A tool call that cannot run: unknown tool, bad arguments, or a refused path."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict
    run: Callable[..., dict]

    def schema(self) -> dict:
        return {'type': 'function',
                'function': {'name': self.name, 'description': self.description,
                             'parameters': self.parameters}}


_MESH = {'type': 'string',
         'description': 'Model file (STL or 3MF) as a path inside the job folder, for example "source/part.stl".'}
_LAYER = {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 1.0,
          'description': 'Layer height in mm of the job profile (default 0.2).'}
_FIRST = {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 1.0,
          'description': 'First layer height in mm (default: the layer height).'}
_REGION = {'type': 'array', 'items': {'type': 'number'}, 'minItems': 4, 'maxItems': 4,
           'description': 'XY box [xmin, ymin, xmax, ymax] in mm, in the model file\'s coordinates.'}


def _params(properties, required=('mesh',)):
    return {'type': 'object', 'properties': properties, 'required': list(required),
            'additionalProperties': False}


def _clip(items, key):
    items = list(items)
    out = {key: items[:MAX_ITEMS]}
    if len(items) > MAX_ITEMS:
        out[f'{key}_not_listed'] = len(items) - MAX_ITEMS
    return out


def _island_scan(session, mesh, layer_mm=layer_scan.DEFAULT_LAYER_MM, first_layer_mm=None):
    result = layer_scan.island_scan(session.mesh(mesh), layer_mm, first_layer_mm=first_layer_mm)
    out = {k: result[k] for k in ('layers', 'layer_mm', 'pitch_mm')}
    out['island_count'] = len(result['islands'])
    out.update(_clip(result['islands'], 'islands'))
    out['open_layers'] = len(result['open_layers'])
    return out


def _overhang_scan(session, mesh, layer_mm=layer_scan.DEFAULT_LAYER_MM, first_layer_mm=None,
                   angle_deg=layer_scan.DEFAULT_ANGLE_DEG, min_area_mm2=layer_scan.MIN_OVERHANG_MM2):
    result = layer_scan.overhang_scan(session.mesh(mesh), layer_mm, first_layer_mm=first_layer_mm,
                                      angle_deg=angle_deg, min_area_mm2=min_area_mm2)
    overhangs = sorted(result['overhangs'], key=lambda o: -o['area_mm2'])
    out = {k: result[k] for k in ('layers', 'layer_mm', 'pitch_mm', 'angle_deg')}
    out['overhang_count'] = len(overhangs)
    out.update(_clip(overhangs, 'overhangs'))
    return out


def _bodies(session, mesh):
    result = mesh_diagnosis.bodies(session.mesh(mesh))
    out = {'count': result['count']}
    out.update(_clip(result['bodies'], 'bodies'))
    return out


def _watertight(session, mesh):
    report = mesh_diagnosis.edge_report(session.mesh(mesh))
    return {k: report[k] for k in ('watertight', 'manifold', 'shells', 'boundary_edges',
                                    'winding_inconsistencies', 'degenerate_triangles',
                                    'boundary_edge_midpoints')}


def _nonmanifold_edges(session, mesh):
    report = mesh_diagnosis.edge_report(session.mesh(mesh))
    return {'non_manifold_edges': report['non_manifold_edges'],
            'non_manifold_edge_midpoints': report['non_manifold_edge_midpoints']}


def _underside_profile(session, mesh, region, z_range=None):
    return mesh_diagnosis.underside_profile(session.mesh(mesh), region, z_range)


def _clearance_report(session, mesh, first_layer_mm=None):
    path = session.path(mesh)
    if first_layer_mm is None:
        first_layer_mm = support_clearance.profile_first_layer_mm(source=path)
    report = support_clearance.analyze(path, first_layer_mm=first_layer_mm)
    drop = ('footprint', 'fixes', 'material')
    findings = [{k: v for k, v in f.items() if k not in drop} for f in report.get('findings', [])]
    regions = [{k: v for k, v in r.items() if k not in drop} for r in report.get('regions', [])]
    out = {'risky': bool(support_clearance.risky(report)), 'codes': support_clearance.codes(report),
           'first_layer_mm': first_layer_mm}
    out.update(_clip(findings, 'findings'))
    out.update(_clip(regions, 'regions'))
    return out


def probe_result(meta, usage) -> dict:
    """What ``slice_probe`` reports from one slice: the slicer's warnings, time and grams.

    ``meta`` is the provenance ``orca_adapter.slice_model`` returns and
    ``usage`` the ``cost_parse.ParsedUsage`` of its output. Warnings are the
    slicer's own texts (support and other notices from result.json) and the
    post-slice guard's, each once, in that order.
    """
    meta = meta if isinstance(meta, dict) else {}
    parsed = meta.get('slice_warnings') if isinstance(meta.get('slice_warnings'), dict) else {}
    guard = meta.get('slice_guard') if isinstance(meta.get('slice_guard'), dict) else {}
    warnings = []
    for text in (list(parsed.get('support_texts') or []) + list(parsed.get('info') or [])
                 + list(guard.get('warnings') or [])):
        text = str(text).strip()
        if text and text not in warnings:
            warnings.append(text)
    time_s = getattr(usage, 'time_seconds', None)
    grams = getattr(usage, 'total_grams', None)
    out = {'sliced': True,
           'support_needed': bool(parsed.get('support_needed')),
           'supports_on': bool(meta.get('supports_on')),
           'time_s': None if time_s is None else round(float(time_s)),
           'grams': None if grams is None else round(float(grams), 1)}
    out.update(_clip(warnings, 'warnings'))
    return out


def _slice_probe(session, mesh):
    path = session.path(mesh)
    if session.slicer is None:
        raise ToolError('slicing is not available in this session')
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    if key not in session._probes:
        result = session.slicer(path)
        if not isinstance(result, dict):
            raise ToolError('the slicer returned no result')
        session._probes[key] = result
    return dict(session._probes[key])


# ---------------------------------------------------------------- repair tools

def _dest(session, original_rel: str, suffix: str, *, stl: bool = False) -> tuple[Path, str]:
    """A new workspace path for a repair copy. Never the source path."""
    src = session.path(original_rel)
    ext = '.stl' if stl else src.suffix
    dest = src.parent / f'{src.stem}{suffix}{ext}'
    n = 1
    while dest.exists() or dest.resolve() == src.resolve():
        dest = src.parent / f'{src.stem}{suffix}-{n}{ext}'
        n += 1
    return dest, str(dest.relative_to(session.workspace))


def _discard(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning('could not remove an unused repair copy')


def _fail(dest: Path | None, error: str) -> dict:
    """A repair that did not happen: no file, and not ok."""
    _discard(dest)
    return {'ok': False, 'error': error}


def _mesh_differs(src: Path, dest: Path) -> bool:
    """True when the two files are not the same triangles (a format rewrite is not a change)."""
    try:
        before = np.asarray(mesh_repair.load_triangles(src), dtype=float)
        after = np.asarray(mesh_repair.load_triangles(dest), dtype=float)
    except Exception:
        logger.exception('could not compare repair meshes geometrically; falling back to byte comparison')
        try:
            return src.read_bytes() != dest.read_bytes()
        except OSError:
            return False
    if before.shape != after.shape:
        return True
    return not np.allclose(before, after, rtol=0, atol=1e-3)


def _ok_if_changed(src: Path, dest: Path, rel: str, *, volume_key: str, volume: float) -> dict:
    """ok only when the volume change is real or the triangles actually differ."""
    delta = float(volume)
    if not dest.is_file() or (abs(delta) <= 1e-3 and not _mesh_differs(src, dest)):
        return _fail(dest, 'the repair did not change the mesh, so nothing was changed')
    return {'ok': True, 'new_mesh': rel, volume_key: round(delta, 3)}


def _unavailable(session, mesh: str, name: str) -> dict:
    session.path(mesh)  # same path refusal as a tool that does run
    return _fail(None, f'{name} is not available yet, so nothing was changed')


def _trim_below_plane(session, mesh, region, z):
    """Drop solid below ``z`` when that sag is inside ``region``.

    ``plane_cut.cut`` splits the whole mesh. That is this tool only when
    every vertex below the plane is inside the region; a partial trim would
    cut design that was not asked for, so it is refused and nothing is written.
    """
    src = session.path(mesh)
    try:
        tris = mesh_repair.load_triangles(src)
    except mesh_repair.FixError as exc:
        return _fail(None, str(exc))
    except Exception as exc:
        return _fail(None, f'could not read the mesh: {exc}')
    if len(tris) == 0:
        return _fail(None, 'the mesh has no triangles to trim, so nothing was changed')
    xmin, ymin, xmax, ymax = (float(value) for value in region)
    if not (xmin < xmax and ymin < ymax):
        return _fail(None, 'region must be an XY box with positive area, so nothing was changed')
    z = float(z)
    below = tris[:, :, 2] < z - 1e-6
    if not bool(below.any()):
        return _fail(None, 'nothing sags below that plane, so nothing was changed')
    xs, ys = tris[:, :, 0], tris[:, :, 1]
    outside = ((xs < xmin - 1e-6) | (xs > xmax + 1e-6)
               | (ys < ymin - 1e-6) | (ys > ymax + 1e-6))
    if bool((below & outside).any()):
        return _fail(None, 'geometry below the plane sits outside the region, and a partial '
                     'trim is not available, so nothing was changed')
    # Triangles can cross the plane with all their *below* vertices inside
    # the requested region and an above-plane vertex far outside. A whole-
    # mesh cut also removes the portion between those vertices and the plane.
    # Check the intersection points, which together with the below vertices
    # are the vertices of each clipped polygon (a convex shape).
    for edge in range(3):
        first = tris[:, edge, :]
        second = tris[:, (edge + 1) % 3, :]
        first_low = first[:, 2] < z - 1e-6
        second_low = second[:, 2] < z - 1e-6
        crossing = first_low != second_low
        if not bool(crossing.any()):
            continue
        a, b = first[crossing], second[crossing]
        ratio = (z - a[:, 2]) / (b[:, 2] - a[:, 2])
        xy = a[:, :2] + ratio[:, None] * (b[:, :2] - a[:, :2])
        if bool(((xy[:, 0] < xmin - 1e-6) | (xy[:, 0] > xmax + 1e-6)
                 | (xy[:, 1] < ymin - 1e-6) | (xy[:, 1] > ymax + 1e-6)).any()):
            return _fail(None, 'the cut crosses geometry outside the requested region; '
                         'nothing was changed')
    try:
        cut = plane_cut.cut(tris, 2, z)
    except mesh_repair.FixError as exc:
        return _fail(None, str(exc))
    except Exception as exc:
        logger.exception('trim_below_plane failed')
        return _fail(None, f'trim_below_plane failed: {type(exc).__name__}: {exc}')
    if cut is None:
        return _fail(None, 'the plane does not separate any geometry, so nothing was changed')
    removed = abs(float(plane_cut.volume(*cut.lower)))
    points, faces = cut.upper
    if removed <= 1e-3 or len(faces) == 0:
        return _fail(None, 'the trim would not remove a measurable volume, so nothing was changed')
    dest, rel = _dest(session, mesh, '-trimmed', stl=True)
    try:
        support_clearance._write_binary_stl(dest, points[faces])
    except Exception as exc:
        return _fail(dest, f'could not write the trimmed mesh: {exc}')
    return _ok_if_changed(src, dest, rel, volume_key='volume_removed_mm3', volume=removed)


def _validate_region(region) -> tuple[tuple[float, float, float, float] | None, str | None]:
    vals = [float(v) for v in region]
    if not all(math.isfinite(v) for v in vals):
        return None, 'region coordinates must be finite numbers, so nothing was changed'
    xmin, ymin, xmax, ymax = vals
    if not (xmin < xmax and ymin < ymax):
        return None, 'region must be an XY box with positive area, so nothing was changed'
    return (xmin, ymin, xmax, ymax), None


def _require_closed_source(tris) -> str | None:
    points, faces = mesh_repair.weld(tris)
    if not len(faces) or not _closed(faces, len(points)):
        return 'source mesh is not a closed manifold solid, so nothing was changed'
    return None


def _find_overhang_z(tris, region: tuple[float, float, float, float], z0: float) -> float | None:
    """Area-weighted Z of the lowest downward-facing overhang underside inside ``region``."""
    xmin, ymin, xmax, ymax = region
    pad = 0.5
    v0 = tris[:, 0]
    cross = np.cross(tris[:, 1] - v0, tris[:, 2] - v0)
    dbl_area = np.linalg.norm(cross, axis=1)
    good = dbl_area > 1e-8
    if not bool(good.any()):
        return None
    nz = np.zeros(len(tris), dtype=float)
    nz[good] = cross[good, 2] / dbl_area[good]
    centroids = tris.mean(axis=1)
    mask = (
        good
        & (nz < -0.5)
        & (centroids[:, 0] >= xmin - pad) & (centroids[:, 0] <= xmax + pad)
        & (centroids[:, 1] >= ymin - pad) & (centroids[:, 1] <= ymax + pad)
        & (centroids[:, 2] > z0 + 0.4)
    )
    if not bool(mask.any()):
        return None
    zs = centroids[mask, 2]
    weights = dbl_area[mask]
    flat_mask = nz[mask] < -0.7
    if bool(flat_mask.any()):
        zs = zs[flat_mask]
        weights = weights[flat_mask]
    low = float(zs.min())
    band = zs <= low + 1.0
    return float(np.average(zs[band], weights=weights[band]))


def _extrude_prism(poly_2d: list[tuple[float, float]], span: tuple[float, float], *, axis: str) -> np.ndarray:
    """Closed outward-oriented triangle mesh extruding a convex 2D polygon along Y or X."""
    pts2 = list(poly_2d)
    area2 = sum(pts2[i][0] * pts2[(i + 1) % len(pts2)][1] - pts2[(i + 1) % len(pts2)][0] * pts2[i][1]
                for i in range(len(pts2)))
    if area2 < 0:
        pts2.reverse()
    s0, s1 = float(span[0]), float(span[1])
    n = len(pts2)
    verts = []
    for a, b in pts2:
        verts.append((a, s0, b) if axis == 'y' else (s0, a, b))
    for a, b in pts2:
        verts.append((a, s1, b) if axis == 'y' else (s1, a, b))
    points = np.asarray(verts, dtype=float)
    faces = []
    for i in range(1, n - 1):
        faces.append((0, i, i + 1))
        faces.append((n, n + i + 1, n + i))
    for i in range(n):
        j = (i + 1) % n
        faces.append((i, i + n, j + n))
        faces.append((i, j + n, j))
    face_arr = np.asarray(faces, dtype=int)
    tris = points[face_arr]
    if mesh_repair.signed_volume(tris) < 0:
        tris = tris[:, [0, 2, 1]]
    return tris


def _frustum_tris(x0, x1, y0, y1, z0, bx0, bx1, by0, by1, z1) -> np.ndarray:
    """Closed outward-oriented hexahedral frustum from [bx0,bx1]x[by0,by1] at z0 to [x0,x1]x[y0,y1] at z1."""
    points = np.asarray([
        (bx0, by0, z0), (bx1, by0, z0), (bx1, by1, z0), (bx0, by1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ], dtype=float)
    faces = np.asarray([
        (0, 2, 1), (0, 3, 2),
        (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4),
        (1, 2, 6), (1, 6, 5),
        (2, 3, 7), (2, 7, 6),
        (3, 0, 4), (3, 4, 7),
    ], dtype=int)
    tris = points[faces]
    if mesh_repair.signed_volume(tris) < 0:
        tris = tris[:, [0, 2, 1]]
    return tris


def _body_count(tris) -> int:
    """Connected solids in a triangle soup, joined through shared welded vertices."""
    points, faces = mesh_repair.weld(tris)
    if not len(faces):
        return 0
    faces = np.asarray(faces)
    edges_a = np.concatenate((faces[:, 0], faces[:, 1]))
    edges_b = np.concatenate((faces[:, 1], faces[:, 2]))
    labels = layer_scan._components(len(points), edges_a, edges_b)
    return int(len(np.unique(labels[np.unique(faces)])))


def _union_added_solid(orig_tris: np.ndarray, add_csg: np.ndarray):
    """Union ``add_csg`` into ``orig_tris`` via OpenSCAD; refuse when OpenSCAD is absent."""
    import subprocess
    exe = shutil.which('openscad')
    if not exe:
        return None, 'openscad is required to union repair geometry cleanly, so nothing was changed'
    with tempfile.TemporaryDirectory(prefix='ph-repair-union-') as tmpdir:
        tmp = Path(tmpdir)
        orig_stl = tmp / 'orig.stl'
        add_stl = tmp / 'add.stl'
        out_stl = tmp / 'out.stl'
        scad = tmp / 'union.scad'
        support_clearance._write_binary_stl(orig_stl, orig_tris)
        support_clearance._write_binary_stl(add_stl, add_csg)
        scad.write_text('union() {\n  import("orig.stl", convexity=10);\n  import("add.stl", convexity=10);\n}\n',
                        encoding='utf-8')
        proc = subprocess.run([exe, '-o', str(out_stl), '--export-format', 'binstl', str(scad)],
                              capture_output=True, text=True, timeout=180, cwd=tmp)
        combined_out = (proc.stdout or '') + '\n' + (proc.stderr or '')
        if (proc.returncode != 0 or 'ERROR:' in combined_out or 'CGAL error' in combined_out
                or not out_stl.is_file() or out_stl.stat().st_size < 84):
            return None, f'could not union repair geometry cleanly: {combined_out.strip() or "openscad failed"}'
        merged = mesh_repair.load_triangles(out_stl)
        err = _require_closed_source(merged)
        if err:
            return None, 'the unioned repair mesh was not watertight, so nothing was changed'
        # Watertight is not enough: a repair solid that does not touch the
        # part unions into a separate body and supports nothing. The repair
        # must join the part, so the union may not add a body: one body in,
        # one body out, and a source that already has several bodies keeps
        # its count.
        if _body_count(merged) > _body_count(orig_tris):
            return None, ('the repair geometry did not connect to the part (it would print as a '
                          'separate piece), so nothing was changed')
        if mesh_repair.signed_volume(merged) <= 0:
            merged = merged[:, [0, 2, 1]]
        return merged, None


def _gusset_45(session, mesh, overhang_region, wall_x):
    """Add a self-supporting 45-degree gusset under a cantilever."""
    src = session.path(mesh)
    try:
        tris = mesh_repair.load_triangles(src)
    except mesh_repair.FixError as exc:
        return _fail(None, str(exc))
    except Exception as exc:
        return _fail(None, f'could not read the mesh: {exc}')
    if len(tris) == 0:
        return _fail(None, 'the mesh has no triangles, so nothing was changed')
    closed_err = _require_closed_source(tris)
    if closed_err:
        return _fail(None, closed_err)
    region, reg_err = _validate_region(overhang_region)
    if reg_err:
        return _fail(None, reg_err)
    wall_x = float(wall_x)
    if not math.isfinite(wall_x):
        return _fail(None, 'wall_x must be a finite number, so nothing was changed')
    xmin, ymin, xmax, ymax = region
    if wall_x <= xmin + 1e-3:
        dir_x, far_x = 1.0, xmax
    elif wall_x >= xmax - 1e-3:
        dir_x, far_x = -1.0, xmin
    else:
        return _fail(None, 'wall_x sits inside overhang_region; specify the supporting wall edge, '
                     'so nothing was changed')
    span = abs(far_x - wall_x)
    if span <= 0.2:
        return _fail(None, 'overhang span from wall_x is too small, so nothing was changed')
    z0 = float(tris[:, :, 2].min())
    z_top = _find_overhang_z(tris, region, z0)
    if z_top is None:
        return _fail(None, 'no overhang underside found in overhang_region, so nothing was changed')
    height = z_top - z0
    if height <= 0.2:
        return _fail(None, 'overhang sits too close to the plate for a gusset, so nothing was changed')

    def _profile(wx: float, zt: float):
        sp = abs(far_x - wx)
        if zt - sp >= z0 + 1e-4:
            return [(wx, zt - sp), (far_x, zt), (wx, zt)]
        foot_x = far_x - dir_x * min(sp, zt - z0)
        return [(wx, z0), (foot_x, z0), (far_x, zt), (wx, zt)]

    inset_x = min(0.15, span * 0.25)
    inset_z = min(0.15, height * 0.1)
    add_csg = _extrude_prism(_profile(wall_x - dir_x * inset_x, z_top + inset_z), (ymin, ymax), axis='y')

    merged, err = _union_added_solid(tris, add_csg)
    if merged is None:
        return _fail(None, err or 'gusset_45 failed, so nothing was changed')
    before = abs(float(mesh_repair.signed_volume(tris)))
    after = abs(float(mesh_repair.signed_volume(merged)))
    delta = after - before
    dest, rel = _dest(session, mesh, '-gusset', stl=True)
    try:
        support_clearance._write_binary_stl(dest, merged)
    except Exception as exc:
        return _fail(dest, f'could not write the gusset mesh: {exc}')
    return _ok_if_changed(src, dest, rel, volume_key='volume_added_mm3', volume=delta)


def _detect_wall_side(tris, region: tuple[float, float, float, float], z0: float, z_top: float) -> str | None:
    """Identify which side of ``region`` abuts supporting wall material below ``z_top``."""
    xmin, ymin, xmax, ymax = region
    cx = tris[:, :, 0].mean(axis=1)
    cy = tris[:, :, 1].mean(axis=1)
    cz = tris[:, :, 2].mean(axis=1)
    z_ok = (cz >= z0 + 0.1) & (cz <= z_top - 0.2)
    if not bool(z_ok.any()):
        return None
    tol = 0.8
    counts = {
        'xmin': int((z_ok & (np.abs(cx - xmin) <= tol) & (cy >= ymin - tol) & (cy <= ymax + tol)).sum()),
        'xmax': int((z_ok & (np.abs(cx - xmax) <= tol) & (cy >= ymin - tol) & (cy <= ymax + tol)).sum()),
        'ymin': int((z_ok & (np.abs(cy - ymin) <= tol) & (cx >= xmin - tol) & (cx <= xmax + tol)).sum()),
        'ymax': int((z_ok & (np.abs(cy - ymax) <= tol) & (cx >= xmin - tol) & (cx <= xmax + tol)).sum()),
    }
    best_side = max(counts, key=counts.get)
    best = counts[best_side]
    if best == 0:
        return None
    runner_up = max(v for k, v in counts.items() if k != best_side)
    return best_side if best >= max(2, runner_up * 2) else None


def _fill_under_lip(session, mesh, region):
    """Fill under a lip with a 45-degree ramp down to the build plate."""
    src = session.path(mesh)
    try:
        tris = mesh_repair.load_triangles(src)
    except mesh_repair.FixError as exc:
        return _fail(None, str(exc))
    except Exception as exc:
        return _fail(None, f'could not read the mesh: {exc}')
    if len(tris) == 0:
        return _fail(None, 'the mesh has no triangles, so nothing was changed')
    closed_err = _require_closed_source(tris)
    if closed_err:
        return _fail(None, closed_err)
    box_region, reg_err = _validate_region(region)
    if reg_err:
        return _fail(None, reg_err)
    xmin, ymin, xmax, ymax = box_region
    z0 = float(tris[:, :, 2].min())
    z_top = _find_overhang_z(tris, box_region, z0)
    if z_top is None:
        return _fail(None, 'no lip underside found in region, so nothing was changed')
    height = z_top - z0
    if height <= 0.2:
        return _fail(None, 'lip underside sits too close to the plate, so nothing was changed')

    side = _detect_wall_side(tris, box_region, z0, z_top)
    inset_z = min(0.15, height * 0.1)
    if side in ('xmin', 'xmax'):
        span = xmax - xmin
        inset_w = min(0.15, span * 0.25)
        wall = xmin if side == 'xmin' else xmax
        outer = xmax if side == 'xmin' else xmin
        dir_x = 1.0 if side == 'xmin' else -1.0

        def _x_prof(w, zt):
            h = zt - z0
            if h <= abs(outer - w) + 1e-4:
                foot = outer - dir_x * h
                return [(w, z0), (foot, z0), (outer, zt), (w, zt)]
            return [(w, zt - abs(outer - w)), (outer, zt), (w, zt)]

        add_csg = _extrude_prism(_x_prof(wall - dir_x * inset_w, z_top + inset_z), (ymin, ymax), axis='y')
    elif side in ('ymin', 'ymax'):
        span = ymax - ymin
        inset_w = min(0.15, span * 0.25)
        wall = ymin if side == 'ymin' else ymax
        outer = ymax if side == 'ymin' else ymin
        dir_y = 1.0 if side == 'ymin' else -1.0

        def _y_prof(w, zt):
            h = zt - z0
            if h <= abs(outer - w) + 1e-4:
                foot = outer - dir_y * h
                return [(w, z0), (foot, z0), (outer, zt), (w, zt)]
            return [(w, zt - abs(outer - w)), (outer, zt), (w, zt)]

        add_csg = _extrude_prism(_y_prof(wall - dir_y * inset_w, z_top + inset_z), (xmin, xmax), axis='x')
    else:
        dx = xmax - xmin
        dy = ymax - ymin
        taper_x = min(height, max(0.0, (dx - min(1.0, dx * 0.5)) / 2.0))
        taper_y = min(height, max(0.0, (dy - min(1.0, dy * 0.5)) / 2.0))
        bx0, bx1 = xmin + taper_x, xmax - taper_x
        by0, by1 = ymin + taper_y, ymax - taper_y
        add_csg = _frustum_tris(xmin, xmax, ymin, ymax, z0, bx0, bx1, by0, by1, z_top + inset_z)

    merged, err = _union_added_solid(tris, add_csg)
    if merged is None:
        return _fail(None, err or 'fill_under_lip failed, so nothing was changed')
    before = abs(float(mesh_repair.signed_volume(tris)))
    after = abs(float(mesh_repair.signed_volume(merged)))
    delta = after - before
    dest, rel = _dest(session, mesh, '-lip-fill', stl=True)
    try:
        support_clearance._write_binary_stl(dest, merged)
    except Exception as exc:
        return _fail(dest, f'could not write the lip-fill mesh: {exc}')
    return _ok_if_changed(src, dest, rel, volume_key='volume_added_mm3', volume=delta)


def _closed(faces, n_points) -> bool:
    boundary, nonmanifold, inconsistent = mesh_repair.edge_stats(faces, n_points)
    return boundary == 0 and nonmanifold == 0 and inconsistent == 0


def _has_component_below(tris, height: float) -> bool:
    """True when any connected body sits entirely at or below ``height``."""
    points, faces = mesh_repair.weld(tris)
    if not len(faces):
        return False
    parent = list(range(len(points)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b, c in faces.tolist():
        ra, rb, rc = find(a), find(b), find(c)
        if ra != rb:
            parent[rb] = ra
        if ra != rc:
            parent[rc] = ra
    cutoff = float(height) + max(plane_cut.ON_PLANE_MM, 1e-4)
    max_z: dict[int, float] = {}
    zs = points[:, 2]
    for v in np.unique(faces).tolist():
        root = find(v)
        vz = float(zs[v])
        prev = max_z.get(root)
        if prev is None or vz > prev:
            max_z[root] = vz
    return any(z <= cutoff for z in max_z.values())


def _straighten_below(tris, height: float):
    """Replace geometry below ``height`` with vertical walls of that section.

    The bottom stays at the mesh's current minimum Z. Returns
    ``((points, faces, volume_mm3), None)`` or ``(None, error)``.
    """
    z = tris[:, :, 2]
    z0 = float(np.min(z))
    z1 = float(np.max(z))
    if height <= z0 + 1e-4:
        return None, 'nothing sits below that height, so nothing was changed'
    if height >= z1 - 1e-4:
        return None, 'that height is not inside the part, so nothing was changed'
    if _has_component_below(tris, float(height)):
        return None, 'another separate body sits completely below that height, so nothing was changed'
    try:
        cut = plane_cut.cut(tris, 2, float(height))
    except mesh_repair.FixError as exc:
        return None, str(exc)
    if cut is None or not cut.capped:
        return None, 'could not separate a base at that height, so nothing was changed'
    points = np.asarray(cut.upper[0], dtype=float)
    faces = np.asarray(cut.upper[1], dtype=int)
    on_plane = np.max(np.abs(points[faces, 2] - float(height)), axis=1) <= max(plane_cut.ON_PLANE_MM, 1e-4)
    if not bool(np.any(on_plane)):
        return None, 'the cut left no base to straighten, so nothing was changed'
    cap = faces[on_plane]
    keep = faces[~on_plane]
    low_of = -np.ones(len(points), dtype=int)
    extra = []
    for vid in np.unique(cap).tolist():
        low_of[vid] = len(points) + len(extra)
        point = points[vid].copy()
        point[2] = z0
        extra.append(point)
    points = np.vstack([points, np.asarray(extra, dtype=float)])
    bottom = []
    walls = []
    edge_count = {}
    directed = []
    for tri in cap:
        a, b, c = (int(v) for v in tri)
        la, lb, lc = int(low_of[a]), int(low_of[b]), int(low_of[c])
        bottom.append((la, lb, lc))
        for u, v in ((a, b), (b, c), (c, a)):
            key = (u, v) if u < v else (v, u)
            edge_count[key] = edge_count.get(key, 0) + 1
            directed.append((u, v))
    for u, v in directed:
        key = (u, v) if u < v else (v, u)
        if edge_count[key] != 1:
            continue
        lu, lv = int(low_of[u]), int(low_of[v])
        walls.append((u, v, lv))
        walls.append((u, lv, lu))
    if not walls:
        return None, 'the straight base would not be a closed mesh, so nothing was changed'
    built = np.vstack([keep, np.asarray(bottom, dtype=int), np.asarray(walls, dtype=int)])
    if not _closed(built, len(points)):
        flipped = np.vstack([
            keep,
            np.asarray([(c, b, a) for a, b, c in bottom], dtype=int),
            np.asarray([(c, b, a) for a, b, c in walls], dtype=int),
        ])
        if not _closed(flipped, len(points)):
            return None, 'the straight base would not be a closed mesh, so nothing was changed'
        built = flipped
    volume = abs(float(mesh_repair.signed_volume(points[built])))
    return (points, built, volume), None


def _straight_base(session, mesh, height):
    """Replace the bottom with vertical walls of the section at ``height``."""
    src = session.path(mesh)
    try:
        tris = mesh_repair.load_triangles(src)
    except mesh_repair.FixError as exc:
        return _fail(None, str(exc))
    except Exception as exc:
        return _fail(None, f'could not read the mesh: {exc}')
    if len(tris) == 0:
        return _fail(None, 'the mesh has no triangles, so nothing was changed')
    built, error = _straighten_below(tris, float(height))
    if built is None:
        return _fail(None, error or 'the straight base failed, so nothing was changed')
    points, faces, volume = built
    before = abs(float(mesh_repair.signed_volume(tris)))
    delta = volume - before
    dest, rel = _dest(session, mesh, '-straight-base', stl=True)
    try:
        support_clearance._write_binary_stl(dest, points[faces])
    except Exception as exc:
        return _fail(dest, f'could not write the straight base: {exc}')
    if delta >= 0:
        return _ok_if_changed(src, dest, rel, volume_key='volume_added_mm3', volume=delta)
    return _ok_if_changed(src, dest, rel, volume_key='volume_removed_mm3', volume=-delta)


def _extend_underside(session, mesh, mm):
    """Move a low underside onto the plate. A no-op write is not a repair."""
    src = session.path(mesh)
    dest, rel = _dest(session, mesh, '-extended')
    try:
        report = support_clearance.extend_underside(src, dest_path=dest, gap_mm=float(mm))
    except Exception as exc:
        return _fail(dest, f'extend_underside failed: {exc}')
    added = float(report.get('added_volume_mm3') or 0.0)
    modified = int(report.get('modified_vertices') or 0)
    if modified <= 0 and abs(added) <= 1e-3:
        return _fail(dest, 'no underside at that height was extended, so nothing was changed')
    return _ok_if_changed(src, dest, rel, volume_key='volume_added_mm3', volume=added)


def _sink(session, mesh, mm):
    """Sink the model by ``mm``. The original file is not opened for writing."""
    src = session.path(mesh)
    dest, rel = _dest(session, mesh, '-sunk')
    try:
        report = support_clearance.sink_model(src, dest_path=dest, dz=float(mm))
    except Exception as exc:
        return _fail(dest, f'sink failed: {exc}')
    removed = float(report.get('removed_volume_mm3') or 0.0)
    return _ok_if_changed(src, dest, rel, volume_key='volume_removed_mm3', volume=removed)


def _rotation_matrix(axis: str, degrees: float) -> np.ndarray:
    """The 3x3 rotation about X, Y or Z by ``degrees`` (right-handed), with exact quarter turns."""
    turns = float(degrees) / 90.0
    if abs(turns - round(turns)) < 1e-9:
        c, s = [(1.0, 0.0), (0.0, 1.0), (-1.0, 0.0), (0.0, -1.0)][int(round(turns)) % 4]
    else:
        rad = math.radians(float(degrees))
        c, s = math.cos(rad), math.sin(rad)
    if axis == 'x':
        return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]])
    if axis == 'y':
        return np.array([[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]])
    return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])


def _reorient(session, mesh, axis, degrees):
    """Turn the model about one axis, keep its XY center and set it back on the plate.

    Rotation never changes the volume, so the copy is a repair only when the
    triangles move (0 degrees or a full turn is refused as no change). The result gives
    the rotation as a row-major 3x3 matrix and the size before and after, so
    the model can compare candidates with the scans and ``slice_probe``.
    """
    src = session.path(mesh)
    try:
        tris = mesh_repair.load_triangles(src)
    except mesh_repair.FixError as exc:
        return _fail(None, str(exc))
    except Exception as exc:
        return _fail(None, f'could not read the mesh: {exc}')
    if len(tris) == 0:
        return _fail(None, 'the mesh has no triangles, so nothing was changed')
    points = np.asarray(tris, dtype=float).reshape(-1, 3)
    lo, hi = points.min(axis=0), points.max(axis=0)
    center = (lo + hi) / 2.0
    matrix = _rotation_matrix(axis, degrees)
    if np.allclose(matrix, np.eye(3)):
        # 0 or a full turn leaves the model where it was; setting a floating
        # model down on the plate is not a reorientation, so no copy is written.
        return _fail(None, 'the repair did not change the mesh, so nothing was changed')
    turned = (points - center) @ matrix.T
    new_lo, new_hi = turned.min(axis=0), turned.max(axis=0)
    offset = np.array([center[0] - (new_lo[0] + new_hi[0]) / 2.0,
                       center[1] - (new_lo[1] + new_hi[1]) / 2.0,
                       -new_lo[2]])
    turned = turned + offset
    dest, rel = _dest(session, mesh, '-reoriented', stl=True)
    try:
        support_clearance._write_binary_stl(dest, turned.reshape(-1, 3, 3))
    except Exception as exc:
        return _fail(dest, f'could not write the reoriented copy: {exc}')
    out = _ok_if_changed(src, dest, rel, volume_key='volume_change_mm3', volume=0.0)
    if out.get('ok'):
        out['rotation'] = [round(float(v), 6) + 0.0 for v in matrix.reshape(-1)]
        out['size_before_mm'] = [round(float(v), 3) for v in (hi - lo)]
        out['size_after_mm'] = [round(float(v), 3) for v in (new_hi - new_lo)]
    return out


def _repair_mesh(session, mesh):
    """Run ``mesh_repair.repair`` (not ``repair_mesh``). Failure writes nothing."""
    src = session.path(mesh)
    dest, rel = _dest(session, mesh, '-repaired', stl=True)
    try:
        report = mesh_repair.repair(src, dest)
    except Exception as exc:
        return _fail(dest, str(exc))
    before = (report.get('before') or {}).get('signed_volume_mm3')
    after = (report.get('after') or {}).get('signed_volume_mm3')
    delta = 0.0 if before is None or after is None else float(after) - float(before)
    out = _ok_if_changed(src, dest, rel, volume_key='volume_change_mm3', volume=delta)
    if out.get('ok'):
        out['note'] = 'mesh repaired'
    return out


TOOLS: dict[str, Tool] = {tool.name: tool for tool in (
    Tool('island_scan',
         'Find floating regions: parts of a printed layer with no overlap with the layer below, '
         'with Z (above the bed), area and XY bounds. A slicer prints these into the air unless '
         'supported.',
         _params({'mesh': _MESH, 'layer_mm': _LAYER, 'first_layer_mm': _FIRST}), _island_scan),
    Tool('overhang_scan',
         'Find overhangs: new area of a layer further than the self-supporting angle (45 degrees '
         'by default) beyond the layer below, joined across layers, with Z range, area, bounds, '
         'size and whether the overhang starts floating. Cantilevers, lips and bridges show here.',
         _params({'mesh': _MESH, 'layer_mm': _LAYER, 'first_layer_mm': _FIRST,
                  'angle_deg': {'type': 'number', 'exclusiveMinimum': 0, 'exclusiveMaximum': 90,
                                'description': 'Self-supporting angle from horizontal (default 45).'},
                  'min_area_mm2': {'type': 'number', 'minimum': 0,
                                   'description': 'Smallest per-layer area reported (default 1 mm2).'}}),
         _overhang_scan),
    Tool('bodies',
         'List the separate solids in the model, with faces, bounds, area and volume.',
         _params({'mesh': _MESH}), _bodies),
    Tool('watertight',
         'Is the mesh closed and manifold? Counts of open edges, winding problems and degenerate '
         'triangles, and where the first open edges are.',
         _params({'mesh': _MESH}), _watertight),
    Tool('nonmanifold_edges',
         'Count the edges shared by more than two faces and say where the first ones are.',
         _params({'mesh': _MESH}), _nonmanifold_edges),
    Tool('underside_profile',
         'Is the downward-facing surface over a region a flat floating underside (needs support '
         'or a fix) or a sloped flare that holds itself up (a low-clearance finding there is a '
         'false positive)? Reports the area-weighted slope.',
         _params({'mesh': _MESH, 'region': _REGION,
                  'z_range': {'type': 'array', 'items': {'type': 'number'}, 'minItems': 2, 'maxItems': 2,
                              'description': 'Only faces within [zmin, zmax] mm above the bed.'}},
                 required=('mesh', 'region')),
         _underside_profile),
    Tool('clearance_report',
         'Print Handy\'s support clearance check: undersides too close to the plate or a part '
         'below for slicer supports to fit, below-bed geometry, ineffective modeled supports.',
         _params({'mesh': _MESH, 'first_layer_mm': _FIRST}), _clearance_report),
    Tool('slice_probe',
         'Slice the model with the printer\'s current profile and report the slicer\'s warnings '
         '(floating regions, missing support), the estimated print time in seconds and the '
         'filament in grams. Slow: use it to confirm a problem or compare a repaired copy.',
         _params({'mesh': _MESH}), _slice_probe),
    # Repair tools
    Tool('trim_below_plane',
         'Remove geometry sagging below a face plane in the given region. Writes a new copy '
         'only when the cut removes volume.',
         _params({'mesh': _MESH, 'region': _REGION,
                  'z': {'type': 'number',
                        'description': 'Z of the face plane in the model file, millimeters.'}},
                 required=('mesh', 'region', 'z')),
         _trim_below_plane),
    Tool('gusset_45',
         'Add a self-supporting 45-degree gusset under a cantilever. Writes a new copy.',
         _params({'mesh': _MESH, 'overhang_region': _REGION,
                  'wall_x': {'type': 'number',
                             'description': 'X of the wall the gusset grows from, millimeters.'}},
                 required=('mesh', 'overhang_region', 'wall_x')),
         _gusset_45),
    Tool('fill_under_lip',
         'Fill under a lip with a 45-degree ramp to the plate. Writes a new copy.',
         _params({'mesh': _MESH, 'region': _REGION}, required=('mesh', 'region')),
         _fill_under_lip),
    Tool('straight_base',
         'Replace the bottom with a straight-walled base of the given height. Writes a new copy.',
         _params({'mesh': _MESH,
                  'height': {'type': 'number', 'exclusiveMinimum': 0,
                             'description': 'Height of the straight base, millimeters.'}},
                 required=('mesh', 'height')),
         _straight_base),
    Tool('extend_underside',
         'Extend a low underside down to the plate. Writes a new copy only when vertices move.',
         _params({'mesh': _MESH,
                  'mm': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 5,
                         'description': 'Underside height to extend to the plate, millimeters (at most 5).'}},
                 required=('mesh', 'mm')),
         _extend_underside),
    Tool('sink',
         'Sink the model so the underside meets the plate (clips below). Writes a new copy.',
         _params({'mesh': _MESH,
                  'mm': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 5,
                         'description': 'How far to sink the model, millimeters (at most 5).'}},
                 required=('mesh', 'mm')),
         _sink),
    Tool('reorient',
         'Turn the model about the X, Y or Z axis by the given degrees, keep its XY center and '
         'set it back on the plate. Writes a new copy and reports the rotation matrix and the '
         'size before and after. Compare the copy with overhang_scan, clearance_report and '
         'slice_probe before recommending it.',
         _params({'mesh': _MESH,
                  'axis': {'type': 'string', 'enum': ['x', 'y', 'z'],
                           'description': 'Axis to turn about, in the model file\'s frame.'},
                  'degrees': {'type': 'number', 'minimum': -360, 'maximum': 360,
                              'description': 'Angle in degrees, right-handed about the axis '
                                             '(90 turns +Y toward +Z about X).'}},
                 required=('mesh', 'axis', 'degrees')),
         _reorient),
    Tool('repair_mesh',
         'Deterministic mesh repair (holes, inverted normals, non-manifold). Writes a new copy.',
         _params({'mesh': _MESH}),
         _repair_mesh),
)}


# Read-only tools: they measure the model and never write a file. A fix
# session sends their results back to the model so it can pick a repair from
# what was found (#1777, #1778).
DIAGNOSIS_TOOLS = frozenset(('island_scan', 'overhang_scan', 'bodies', 'watertight',
                             'nonmanifold_edges', 'underside_profile', 'clearance_report',
                             'slice_probe'))

# These repair implementations are still under construction. They may be called
# explicitly (and safely return unavailable), but must not be advertised to
# the model as executable geometry edits.
UNAVAILABLE_REPAIRS = frozenset()


def openai_tools() -> list[dict]:
    """Only tools actually implemented and available to the model."""
    return [tool.schema() for tool in TOOLS.values()
            if tool.name not in UNAVAILABLE_REPAIRS]


def _check_type(name, key, value, schema):
    kind = schema.get('type')
    if kind == 'string' and not isinstance(value, str):
        raise ToolError(f'{name}: {key} must be a string')
    if 'enum' in schema and value not in schema['enum']:
        raise ToolError(f'{name}: {key} must be one of ' + ', '.join(map(str, schema['enum'])))
    if kind == 'number':
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ToolError(f'{name}: {key} must be a number')
        if not math.isfinite(value):
            raise ToolError(f'{name}: {key} must be a finite number')
        if 'exclusiveMinimum' in schema and not value > schema['exclusiveMinimum']:
            raise ToolError(f'{name}: {key} must be above {schema["exclusiveMinimum"]}')
        if 'minimum' in schema and not value >= schema['minimum']:
            raise ToolError(f'{name}: {key} must be at least {schema["minimum"]}')
        if 'maximum' in schema and not value <= schema['maximum']:
            raise ToolError(f'{name}: {key} must be at most {schema["maximum"]}')
        if 'exclusiveMaximum' in schema and not value < schema['exclusiveMaximum']:
            raise ToolError(f'{name}: {key} must be below {schema["exclusiveMaximum"]}')
    if kind == 'array':
        if not isinstance(value, list):
            raise ToolError(f'{name}: {key} must be a list')
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', len(value)):
            raise ToolError(f'{name}: {key} has the wrong number of values')
        for item in value:
            _check_type(name, key, item, schema.get('items', {}))


def _arguments(tool, arguments):
    if isinstance(arguments, (str, bytes)):
        try:
            arguments = json.loads(arguments or '{}')
        except ValueError as exc:
            raise ToolError(f'{tool.name}: arguments are not valid JSON') from exc
    if not isinstance(arguments, dict):
        raise ToolError(f'{tool.name}: arguments must be an object')
    schema = tool.parameters
    unknown = sorted(set(arguments) - set(schema['properties']))
    if unknown:
        raise ToolError(f'{tool.name}: unknown argument(s) {", ".join(unknown)}')
    missing = [key for key in schema['required'] if key not in arguments]
    if missing:
        raise ToolError(f'{tool.name}: missing argument(s) {", ".join(missing)}')
    for key, value in arguments.items():
        _check_type(tool.name, key, value, schema['properties'][key])
    return arguments


class Session:
    """One repair conversation's tool runner over one workspace (the job folder)."""

    def __init__(self, workspace, slicer=None):
        self.workspace = Path(workspace).resolve()
        if not self.workspace.is_dir():
            raise ToolError('the workspace folder does not exist')
        self._meshes: dict[Any, layer_scan.Mesh] = {}
        # ``slicer(path) -> probe_result(...)`` for ``slice_probe``; it raises
        # ToolError with a sentence the model and the user can read. None
        # means the session cannot slice. Results are kept per file version.
        self.slicer = slicer
        self._probes: dict[Any, dict] = {}

    def path(self, relative) -> Path:
        """A model file inside the workspace, or ToolError."""
        if not isinstance(relative, str) or not relative.strip():
            raise ToolError('mesh must be a file path inside the job folder')
        candidate = Path(relative)
        if candidate.is_absolute() or candidate.drive:
            raise ToolError('mesh must be a path relative to the job folder')
        resolved = (self.workspace / candidate).resolve()
        if not resolved.is_relative_to(self.workspace):
            raise ToolError('mesh must stay inside the job folder')
        if resolved.suffix.lower() not in MESH_SUFFIXES:
            raise ToolError('mesh must be an STL or 3MF file')
        if not resolved.is_file():
            raise ToolError(f'{relative} does not exist in the job folder')
        if resolved.stat().st_size > MAX_MESH_BYTES:
            raise ToolError(f'{relative} is larger than {MAX_MESH_BYTES // (1024 * 1024)} MB')
        return resolved

    def mesh(self, relative) -> layer_scan.Mesh:
        """The welded mesh of a workspace file, loaded once per file version."""
        path = self.path(relative)
        stat = path.stat()
        key = (str(path), stat.st_size, stat.st_mtime_ns)
        if key not in self._meshes:
            self._meshes[key] = layer_scan.load(path)
        return self._meshes[key]

    def run(self, name, arguments=None) -> dict:
        """Run one tool call: ``{'ok': True, 'result': ...}`` or ``{'ok': False, 'error': ...}``.

        Bad calls (unknown tool, bad arguments, refused paths, input a tool
        cannot measure) come back as errors the model can read and correct.
        A repair result with ``ok`` false is an error too: a no-op must not
        look like a successful tool call. An unexpected failure is logged
        and reported without its traceback.
        """
        tool = TOOLS.get(name)
        try:
            if tool is None:
                raise ToolError(f'unknown tool {name!r}')
            args = _arguments(tool, {} if arguments is None else arguments)
            result = tool.run(self, **args)
        except (ToolError, layer_scan.ScanError) as exc:
            return {'ok': False, 'error': str(exc)}
        except Exception as exc:
            logger.exception('print repair tool %s failed', name)
            return {'ok': False, 'error': f'{name} failed: {type(exc).__name__}: {exc}'}
        if isinstance(result, dict) and result.get('ok') is False:
            error = str(result.get('error') or f'{name} did not change the file')
            return {'ok': False, 'error': error, 'result': result}
        return {'ok': True, 'result': result}

