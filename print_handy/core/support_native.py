"""Dispatch to the native support clearance kernel (#2154).

Support clearance (``support_clearance``) read every mesh of a 3MF through an
ElementTree DOM and a per-vertex Python ``collect``, then cast its ray grid
in numpy. On a large painted model (800k triangles) the reading was most of
its time. Two fast readers now serve ``support_clearance.leaves`` and the
kernel serves the ray raster's per-triangle loop:

- the kernel's model reader (``native/bounds/src/support.rs``) cuts each
  mesh body out of a ``.model`` member and returns its vertices and
  triangles as arrays; ElementTree parses only what is left, so objects,
  components, build items and every structural error stay ElementTree's own;
- ``mesh_fast.archive_tables``, the streaming reader the slicer path uses,
  for a member the kernel declines or when the kernel is not built;
- the raster loop (``support_raster``), fed the per-triangle cell boxes
  that ``support_clearance._raster_python`` computes, with the oracle's
  exact expressions.

The ElementTree reader (``support_clearance._leaves_python``) and the numpy
raster (``support_clearance._raster_python``) stay forever as the fallback
and the test oracle. A reader answers exactly what the oracle answers or
declines (``Decline``), and a decline runs the next reader; any other error
on a fast reader runs the oracle, which then raises or returns as it always
did. Input outside the raster's contract (a non-finite coordinate, storage
that is not float64) takes the numpy raster.

The kernel is used under the bounds extension's rules
(``print_handy.gcode.bounds``): only when the extension imports, reports the
expected ``SUPPORT_KERNEL_VERSION`` and passes a golden self-check, and never
when ``PRINT_HANDY_BOUNDS_IMPL=python``, which also turns the ``mesh_fast``
reader off so the original code runs alone. A kernel fault is logged and
disables the kernel for the rest of the process;
``PRINT_HANDY_BOUNDS_IMPL=native`` turns a missing, mismatched or failing
kernel into an error (``NativeRequired``) instead.
"""
import logging
import math
import os
import xml.etree.ElementTree as ET

import numpy as np

logger = logging.getLogger(__name__)

# The support kernel's semantics version; bump with any change to a contract.
SUPPORT_KERNEL_VERSION = 1
_NEVER_SWALLOW = (KeyboardInterrupt, SystemExit, GeneratorExit)
_CORE_MESH = '{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}mesh'
# Cell indices go through float64 -> int64 in the oracle; beyond this the
# conversion is outside the range both sides compute alike.
_INDEX_LIMIT = float(2 ** 62)

_module = None
_broken = False


class Decline(Exception):
    """A fast reader cannot serve this input exactly; the next reader decides."""


class NativeRequired(RuntimeError):
    """``PRINT_HANDY_BOUNDS_IMPL=native`` and the kernel is missing or failed."""


def _setting():
    return os.environ.get("PRINT_HANDY_BOUNDS_IMPL", "auto").strip().lower()


# Golden self-check. The member exercises a BOM-less declaration, two meshes,
# a body-level prefixed attribute and paint data, a non-mesh tag that keeps
# its text, and plain decimals of every shape; the expected values are the
# Python oracle's (float() and int() of the attribute text), recorded once.
_SELF_MODEL = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
    b' xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06">\n'
    b' <metadata name="Title">a &amp; b &gt; c</metadata>\n'
    b' <resources>\n'
    b'  <object id="1" type="model"><mesh>\n'
    b'   <vertices><vertex x="0" y="-0" z="1.5"/><vertex x=".25" y="1." z="-2e-3"/>'
    b'<vertex x="10" y=\'3.000000000000000000001\' z="+7"/></vertices>\n'
    b'   <triangles><triangle v1="0" v2="1" v3="02" paint_color="4C"'
    b' slic3rpe:mmu_segmentation="8"/></triangles>\n'
    b'  </mesh></object>\n'
    b'  <object id="2" type="model"><mesh><vertices><vertex x="1E2" y="2" z="3"/></vertices>'
    b'<triangles></triangles></mesh></object>\n'
    b' </resources>\n'
    b' <build><item objectid="1"/></build>\n'
    b'</model>\n'
)
_SELF_STRUCTURE = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
    b' xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06">\n'
    b' <metadata name="Title">a &amp; b &gt; c</metadata>\n'
    b' <resources>\n'
    b'  <object id="1" type="model"><mesh></mesh></object>\n'
    b'  <object id="2" type="model"><mesh></mesh></object>\n'
    b' </resources>\n'
    b' <build><item objectid="1"/></build>\n'
    b'</model>\n'
)
_SELF_TABLES = (
    ([0.0, -0.0, 1.5, 0.25, 1.0, -0.002, 10.0, 3.0, 7.0], [0, 1, 2]),
    ([100.0, 2.0, 3.0], []),
)
# Four triangles on a 6 x 5 grid: a large one with corners outside the grid
# listed first (the oracle visits it last, in the larger size bucket), two
# smaller faces, and a degenerate sliver that no ray may hit.
_SELF_TRIS = (
    ((-2.0, -1.0, 0.0), (7.0, 0.5, 3.0), (2.0, 6.0, 1.0)),
    ((0.0, 0.0, 1.0), (4.0, 0.0, 1.0), (0.0, 3.0, 2.5)),
    ((1.0, 1.0, 2.0), (1.0, 4.5, 2.0), (5.5, 1.0, 0.25)),
    ((0.0, 0.0, 0.0), (1.0, 1.0, 0.0), (2.0, 2.0, 0.0)),
)
_SELF_RASTER = (
    (0, 1, 2, 3, 4, 6, 7, 8, 12, 13, 18, 7, 8, 9, 10, 11, 13, 14, 15, 16, 19, 20, 25, 0, 1, 2,
     3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 19, 20, 21, 22, 25, 26, 27),
    (1.0, 1.0, 1.0, 1.0, 1.0, 1.5, 1.5, 1.5, 2.0000000000000004, 1.9999999999999998, 2.5, 2.0,
     1.6111111111111112, 1.2222222222222223, 0.8333333333333333, 0.4444444444444444, 2.0,
     1.611111111111111, 1.2222222222222223, 0.8333333333333333, 2.0, 1.611111111111111, 2.0,
     0.631578947368421, 0.9736842105263157, 1.3157894736842106, 1.6578947368421053, 2.0,
     0.5789473684210527, 0.9210526315789473, 1.263157894736842, 1.605263157894737,
     1.9473684210526314, 2.2894736842105265, 0.5263157894736842, 0.8684210526315789,
     1.2105263157894737, 1.5526315789473684, 1.8947368421052633, 2.236842105263158,
     0.8157894736842104, 1.1578947368421053, 1.5, 1.8421052631578947, 0.763157894736842,
     1.1052631578947367, 1.4473684210526316),
    (1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 0, 0, 0, 0, 0, 0, 0,
     0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
)
_SELF_GRID = ((-0.5, -0.5), 1.0, 6, 5)


def _tables(raw):
    """``[(vertices (n, 3) float64, faces (m, 3) int64)]`` from the kernel's bytes."""
    return [(np.frombuffer(v, dtype='<f8').reshape(-1, 3), np.frombuffer(t, dtype='<i8').reshape(-1, 3))
            for v, t in raw]


def _self_check(module):
    read = module.support_read_model(_SELF_MODEL)
    if read is None or bytes(read[0]) != _SELF_STRUCTURE:
        raise ValueError("native support model reader self-check mismatch (structure)")
    got = [(v.tolist(), t.reshape(-1).tolist()) for v, t in _tables(read[1])]
    want = [(np.asarray(v, dtype=float).reshape(-1, 3).tolist(), t) for v, t in _SELF_TABLES]
    if got != want or any(math.copysign(1.0, a) != math.copysign(1.0, b)
                          for (gv, _), (wv, _) in zip(got, want, strict=True)
                          for ga, wa in zip(gv, wv, strict=True) for a, b in zip(ga, wa, strict=True)):
        raise ValueError("native support model reader self-check mismatch (tables)")
    (lo, cell, w, h) = _SELF_GRID
    hits = _raster_native(module, np.asarray(_SELF_TRIS, dtype=np.float64), np.asarray(lo), cell, w, h)
    if hits is None or tuple(tuple(a.tolist()) for a in hits) != _SELF_RASTER:
        raise ValueError("native support raster self-check mismatch")


def _load():
    """The verified native module, or None. Cached; a failure is not retried."""
    global _module, _broken
    if _module is not None or _broken:
        return _module
    try:
        from . import _bounds_native as module
        version = getattr(module, "SUPPORT_KERNEL_VERSION", None)
        if version != SUPPORT_KERNEL_VERSION:
            raise ValueError(f"native support kernel version {version!r} != expected {SUPPORT_KERNEL_VERSION}")
        _self_check(module)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        _broken = True
        if _setting() == "native":
            raise NativeRequired(f"native support kernel required but unavailable: {exc}") from exc
        logger.debug("native support kernel unavailable, using Python: %s", exc)
        return None
    _module = module
    return module


def _reset_cache():
    """Forget the cached module verdict (tests only)."""
    global _module, _broken
    _module = None
    _broken = False


def available():
    """True when the native kernel will be used for eligible input."""
    if _setting() == "python":
        return False
    module = _load()
    return module is not None and not _broken


def _call(name, *args):
    """Run one kernel function, or return None for "use Python".

    None under the ``python`` setting, when the kernel is unavailable or was
    disabled (``auto``), and after a kernel fault (``auto``), which disables
    it for the rest of the process. Under ``native`` an unavailable,
    disabled or faulting kernel raises NativeRequired instead.
    """
    global _broken
    setting = _setting()
    if setting == "python":
        return None
    required = setting == "native"
    if _broken:
        if required:
            raise NativeRequired("native support kernel required but unavailable: "
                                 "disabled after an earlier failure in this process")
        return None
    module = _load()
    if module is None:
        return None
    try:
        return getattr(module, name)(*args)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        _broken = True
        if required:
            raise NativeRequired(f"native support kernel required but failed: {exc!r}") from exc
        logger.warning("native support kernel failed in %s (%r); using Python", name, exc)
        return None


def native_reader(archive, name):
    """A model member through the kernel's reader: ``(root, mesh arrays)``, or Decline."""
    result = _call("support_read_model", archive.read(name))
    if result is None:
        raise Decline(f"the native model reader does not serve {name}")
    structure, raw = result
    root = ET.fromstring(structure)
    found = [e for e in root.iter() if isinstance(e.tag, str) and e.tag.rsplit('}', 1)[-1] == 'mesh']
    if len(found) != len(raw) or any(len(e) for e in found):
        raise Decline(f"the native model reader's meshes do not match the structure of {name}")
    tables = _tables(raw)
    by_element = {id(e): tables[k] for k, e in enumerate(found)}

    def mesh_arrays(obj, mesh, _alive=found):
        # ``_alive`` keeps every keyed element alive, so no id() is reused.
        table = by_element.get(id(mesh))
        if table is None:
            raise Decline(f"no native table for a mesh of object {obj.get('id')} in {name}")
        return table

    return root, mesh_arrays


def tables_reader(archive, name):
    """A model member through ``mesh_fast.archive_tables``: ``(root, mesh arrays)``, or Decline."""
    from . import mesh_fast
    structure, tables = mesh_fast.archive_tables(archive, name)
    if tables is None:
        raise Decline(f"mesh_fast does not serve {name}")
    root = ET.fromstring(structure)

    def mesh_arrays(obj, mesh):
        table = tables.get(obj.get('id'))
        if mesh.tag != _CORE_MESH or len(mesh) or table is None:
            raise Decline(f"no mesh_fast table for the mesh of object {obj.get('id')} in {name}")
        return table.vertices, table.triangles

    return root, mesh_arrays


def leaf_readers():
    """The fast readers ``support_clearance.leaves`` tries, in order (none under ``python``)."""
    if _setting() == "python":
        return []
    readers = [tables_reader]
    if not _broken and _load() is not None:
        readers.insert(0, native_reader)
    elif _setting() == "native":
        raise NativeRequired("native support kernel required but unavailable")
    return readers


def _raster_native(module, tris, lo, cell, w, h):
    """The oracle's per-triangle boxes in numpy, then the kernel's loop; None declines."""
    xy = tris[:, :, :2]
    f0 = np.ceil((xy[:, :, 0].min(1) - lo[0]) / cell - 0.5)
    f1 = np.floor((xy[:, :, 0].max(1) - lo[0]) / cell - 0.5)
    g0 = np.ceil((xy[:, :, 1].min(1) - lo[1]) / cell - 0.5)
    g1 = np.floor((xy[:, :, 1].max(1) - lo[1]) / cell - 0.5)
    if any(len(f) and not (np.abs(f) < _INDEX_LIMIT).all() for f in (f0, f1, g0, g1)):
        return None
    i0, i1, j0, j1 = (f.astype(np.int64) for f in (f0, f1, g0, g1))
    sx, sy = i1 - i0 + 1, j1 - j0 + 1
    size = np.maximum(sx, sy)
    keep = size > 0
    bucket = np.zeros(len(tris), np.int64)
    bucket[keep] = np.ceil(np.log2(np.maximum(size[keep], 1))).astype(np.int64)
    if not keep.any():
        return np.zeros(0, np.int64), np.zeros(0), np.zeros(0, np.int64)
    if int(bucket.max()) > 62:
        return None
    side = np.left_shift(np.int64(1), bucket)
    kept = np.nonzero(keep)[0]
    order = kept[np.argsort(bucket[kept], kind='stable')].astype(np.int64)
    cells, zs, ids = module.support_raster(
        np.ascontiguousarray(tris).reshape(-1), i0, j0, sx, sy, side, order,
        float(lo[0]), float(lo[1]), float(cell), int(w), int(h))
    return (np.frombuffer(cells, dtype='<i8').astype(np.int64), np.frombuffer(zs, dtype='<f8').astype(np.float64),
            np.frombuffer(ids, dtype='<i8').astype(np.int64))


def raster(tris, lo, cell, w, h):
    """``support_clearance._raster_python``'s three arrays from the kernel, or None.

    None (the numpy raster decides) under the ``python`` setting, when the
    kernel is unavailable or failed (``auto``), and for input outside its
    contract under every setting: storage that is not (n, 3, 3) float64, or
    a coordinate, grid origin or pitch that is not finite.
    """
    if _setting() == "python":
        return None
    tris = np.asarray(tris)
    lo = np.asarray(lo)
    if (tris.dtype != np.float64 or tris.ndim != 3 or tris.shape[1:] != (3, 3)
            or lo.dtype != np.float64 or lo.shape != (2,)
            or not isinstance(cell, float) or not math.isfinite(cell)
            or type(w) is not int or type(h) is not int
            or not np.isfinite(lo).all() or not np.isfinite(tris).all()):
        return None
    return _call_raster(tris, lo, cell, w, h)


def _call_raster(tris, lo, cell, w, h):
    global _broken
    required = _setting() == "native"
    if _broken:
        if required:
            raise NativeRequired("native support kernel required but unavailable: "
                                 "disabled after an earlier failure in this process")
        return None
    module = _load()
    if module is None:
        return None
    try:
        return _raster_native(module, tris, lo, cell, w, h)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        _broken = True
        if required:
            raise NativeRequired(f"native support kernel required but failed: {exc!r}") from exc
        logger.warning("native support raster failed (%r); using Python", exc)
        return None
