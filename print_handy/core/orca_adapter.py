"""Offline Orca adapter. Geometry conversion never imports project machine settings."""
from array import array
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile

import numpy as np

from .. import logs, printers, settings
from ..printers.base import start_code_problems
from . import author_settings, compat_registry, mesh_fast, painted_geometry, resources, slice_warnings, source_colors
from .compact_geometry import IndexedTriangles
from . import slice_guard as sg, slicer_gate
from .slice_guard import pre_slice, post_slice
from .slice_failure import SliceFailure
from .failure_report import slicer_evidence
from .threemf_canonical import default_core_namespace, require_millimeter

logger = logging.getLogger(__name__)

_S = settings.current()
TEMPLATES = _S['orca']['templates']
BED = _S['printer']['bed_mm']
MAX_HEIGHT_MM = _S['printer']['max_print_height_mm']
FILAMENT_SLOTS = _S['printer']['filament_slots']
NOZZLE_MM = _S['printer']['nozzle_diameter_mm']
# PRINT_HANDY_ORCA_CMD selects a native OrcaSlicer binary without changing the home Flatpak default.
# ORCA_FLATPAK_APP_ID selects a different installed Flatpak app while preserving that default.
FLATPAK_APP_ID = 'com.orcaslicer.OrcaSlicer'
_RETIRED_FLATPAK_APP_ID = 'io.github.softfever.OrcaSlicer'  # refused rather than rewritten


def _orca_command():
    """Return the effective command, honoring runtime overrides for test tracks."""
    override = os.environ.get('PRINT_HANDY_ORCA_CMD')
    command = list(_S['orca']['command'])
    app_id = os.environ.get('ORCA_FLATPAK_APP_ID')
    if app_id == _RETIRED_FLATPAK_APP_ID:
        raise ValueError(f"retired OrcaSlicer Flatpak app ID {app_id} is not supported; "
                         f"use {FLATPAK_APP_ID} in ORCA_FLATPAK_APP_ID")
    if command and Path(command[0]).name == 'flatpak' and len(command) > 2 and command[1] == 'run':
        # 2.4.0 hard cut (#1849): refuse the retired Flatpak ID explicitly.
        # Quietly rewriting it hides stale machine settings and defeats the
        # operator's ability to identify the missing Flatpak installation.
        if _RETIRED_FLATPAK_APP_ID in command[2:]:
            raise ValueError(
                f"retired OrcaSlicer Flatpak app ID {_RETIRED_FLATPAK_APP_ID} is not supported; "
                f"use {FLATPAK_APP_ID} in [orca].command or ORCA_FLATPAK_APP_ID")
        if override:
            return [override]
        if app_id:
            if command[2].startswith('--'):
                return [command[0], 'run', command[2], app_id, *command[3:]]
            return [command[0], 'run', app_id, *command[3:]]
        if command[2] == 'com.orcaslicer.OrcaSlicer':
            commit = os.environ.get('ORCA_FLATPAK_COMMIT')
            if commit:
                return [command[0], 'run', f'--commit={commit}', *command[2:]]
    return [override] if override else command


ORCA_COMMAND = _orca_command()
BAMBU_COMMAND = list(_S['bambu']['command'])
_FLASH_STUDIO_CLI_CACHE: dict = {}


def _flash_studio_command(printer):
    """Return the configured Flash Studio executable, or None for normal Orca behavior."""
    configured = printer.config.get('slicer', {}).get('flash_studio_path', '')
    if not configured:
        return None
    vendor = printer.model.vendor
    if vendor is None or vendor.key not in ('flashforge', 'flashforge_stock'):
        # Both Flashforge routes list flash_studio as a verified slicer
        # (the stock adapter included, P2-76).
        raise RuntimeError('[slicer] flash_studio_path is only supported for Flashforge printers')
    path = Path(configured).expanduser()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise RuntimeError(f'[slicer] flash_studio_path is configured but is not an executable file: {path}')
    return [str(path.resolve())]


def _check_flash_studio_cli(command):
    """Fail closed unless this exact executable advertises every flag used for this slice."""
    executable = Path(command[0])
    stat = executable.stat()
    cache_key = (str(executable.resolve()), stat.st_mtime_ns, stat.st_size)
    required = {arg.split('=', 1)[0] for arg in command[1:] if arg.startswith('--')}
    supported = _FLASH_STUDIO_CLI_CACHE.get(cache_key)
    if supported is None:
        slicer_gate.wait()
        try:
            help_result = subprocess.run([str(executable), '--help'], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f'Flash Studio CLI help check failed for {executable}: {exc}') from exc
        help_text = help_result.stdout + '\n' + help_result.stderr
        if help_result.returncode:
            raise RuntimeError(f'Flash Studio CLI help check failed ({help_result.returncode}) for {executable}')
        supported = set(re.findall(r'--[A-Za-z][A-Za-z0-9-]*', help_text))
        _FLASH_STUDIO_CLI_CACHE[cache_key] = supported
    missing = sorted(required - supported)
    if missing:
        raise RuntimeError('Flash Studio CLI does not advertise required headless option(s): '
                           + ', '.join(missing))


# Margin semantics: this is bed-edge clearance only; object-to-object spacing
# is a separate packing gap. Apply edge clearance once by shrinking the usable bed,
# never by also dilating each object's footprint. Feature clearance is added below.
MULTI_COPY_EDGE_MM = _S['layout']['multi_copy_edge_mm']
SINGLE_COPY_EDGE_MM = _S['layout']['single_copy_edge_mm']
NS = {'c': 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'}
IDENTITY = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def export_geometry(source, target, scale=1.0, rotation=None, bed=None, mirror=None):
    """Flatten 3MF build/component transforms exactly; preserve every triangle/order.

    No mesh repair, merging or per-part rearrangement. An optional operator-selected
    rigid rotation, then uniform scale, is applied before rigid centering on the bed (bed, default the configured one).
    A source with negative/modifier volumes goes through color_geometry, centered on the same bed.
    STL float32 rounding is recorded by hashes. Non-mm and nonprintable builds refuse.
    """
    scale = float(scale) if scale is not None else 1.0
    if not scale > 0:
        raise ValueError('scale must be greater than 0')
    _check_rotation(rotation)
    mirror = _check_mirror(mirror)
    if mirror is not None and (has_cutters(source) or has_part_settings(source)):
        # The volume-plate export has no mirror channel; refusing beats
        # silently dropping the mirror or the part settings (#903).
        raise RuntimeError('this model carries negative/modifier volumes or per-part settings, '
                           'whose export cannot mirror yet — mirror refused rather than dropped')
    if has_cutters(source) or has_part_settings(source):
        # Flattening to STL would either print the cutter as a solid (Orca -101
        # conflict) or drop it and fill the hole; and per-part author settings
        # have nowhere to live in an STL. Keep both in a rebuilt 3MF.
        if Path(target).suffix.lower() != '.3mf':
            raise RuntimeError('source has negative/modifier volumes or per-part settings; '
                               'export to .3mf, not STL')
        from .color_geometry import export_volume_plate
        return export_volume_plate(source, target, scale=scale, rotation=rotation, bed=bed or BED)
    return _place_triangles(_3mf_triangles(source), target, scale, rotation, bed, mirror=mirror)


def has_cutters(source):
    source = Path(source)
    if source.suffix.lower() != '.3mf':
        return False
    from .source_colors import cutter_ids, prusa_volume_layout
    with zipfile.ZipFile(source) as archive:
        # A PrusaSlicer object's modifier, negative or support volumes are
        # triangle ranges of its one mesh (#1260): flattening would print
        # them solid, so such a source takes the volume-plate export too.
        return bool(cutter_ids(archive)) or bool(prusa_volume_layout(archive, strict=True))


def has_part_settings(source):
    """True when a 3MF carries per-part author settings a rebuilt export must keep (#867).

    Flattening to STL has nowhere to put them, so such a source takes the 3MF
    volume-plate export like a cutter source does. Bambu/Orca parts carry them as
    model_settings.config metadata beyond the structural keys; PrusaSlicer parts
    carry them in Slic3r_PE_model.config, translated.
    """
    source = Path(source)
    if source.suffix.lower() != '.3mf' or not zipfile.is_zipfile(source):
        return False
    with zipfile.ZipFile(source) as archive:
        names = archive.namelist()
        if _MODEL_SETTINGS in names:
            try:
                root = ET.fromstring(archive.read(_MODEL_SETTINGS))
            except ET.ParseError:
                root = None
            if root is not None:
                for obj in root.findall('object'):
                    for node in [obj, *(obj.findall('part') or [])]:
                        if any(m.get('key') not in _STRUCTURAL_META
                               and not str(m.get('key')).startswith('source_')
                               for m in node.findall('metadata')):
                            return True
        if author_settings.PRUSA_MODEL in names:
            parsed = author_settings.parse_prusa_model(archive.read(author_settings.PRUSA_MODEL))
            return any(entry['settings'] or any(v['settings'] for v in entry['volumes'])
                       for entry in parsed.values())
    return False


_TRIANGLE_CACHE: dict = {}


def _cache_key(source):
    st = Path(source).stat()
    return (str(Path(source).resolve()), st.st_mtime_ns, st.st_size)


def _3mf_triangles(source):
    """Flattened build triangles of a 3MF, parsed once per process per file version.

    Fit checks read the same dense mesh many times (capacity, scale ladder, rotations).
    Parsing is ~20 s for 683k triangles, so it is cached on (path, mtime, size). The list
    is shared: callers must not mutate it.
    """
    key = _cache_key(source)
    hit = _TRIANGLE_CACHE.get(key)
    if hit is None:
        _TRIANGLE_CACHE.clear()  # one model per worker; never hold two dense meshes
        hit = _TRIANGLE_CACHE[key] = _parse_3mf_triangles(source)
    return hit


def transform_mirrors(chain):
    """True when a chain of 12-value 3MF transforms reflects (negative determinant).

    A 3MF mesh is wound counterclockwise seen from outside in its own
    coordinates. Flattened through a reflecting transform the same order
    is clockwise, so the flattened triangles must be rewound or the solid
    comes out inside-out (negative volume, inward normals). The sign of
    the composed determinant is the product of the signs of each one.
    """
    negative = False
    for t in chain:
        det = (t[0] * (t[4] * t[8] - t[5] * t[7]) - t[1] * (t[3] * t[8] - t[5] * t[6])
               + t[2] * (t[3] * t[7] - t[4] * t[6]))
        negative ^= det < 0
    return negative


def _parse_3mf_triangles(source):
    with zipfile.ZipFile(source) as archive:
        models = {}
        tables = {}
        def model(name):
            name = name.lstrip('/')
            if name not in models:
                data, fast = mesh_fast.archive_tables(archive, name)
                if fast is not None:
                    tables[name] = fast
                root = ET.fromstring(data)
                require_millimeter(root)
                models[name] = (root, {o.get('id'): o for o in root.findall('c:resources/c:object', NS)})
            return models[name]
        def apply(point, t):
            # Same float operation order as sum(p[j] * t[j*3+i]) + t[9+i]; output is bit-identical.
            x, y, z = (float(value) for value in point)
            return (0 + x * t[0] + y * t[3] + z * t[6] + t[9],
                    0 + x * t[1] + y * t[4] + z * t[7] + t[10],
                    0 + x * t[2] + y * t[5] + z * t[8] + t[11])
        def transform(node):
            values = list(map(float, node.get('transform', ' '.join(map(str, IDENTITY))).split()))
            if len(values) != 12:
                raise RuntimeError('invalid 3MF transform')
            return values
        def transform_vertices(vertices, chain):
            # Vectorized twin of [apply(p, t) for t in chain for p in vertices]:
            # each coordinate keeps apply's exact left-to-right operation
            # order (0 + x*t[0] + y*t[3] + z*t[6] + t[9]) as separate
            # elementwise steps, so results are bit-identical per vertex.
            import numpy as np
            result = np.asarray(vertices, dtype=np.float64).reshape((-1, 3))
            for t in chain:  # transform each shared vertex once, not once per triangle reference
                x, y, z = result[:, 0], result[:, 1], result[:, 2]
                result = np.stack((
                    0.0 + x * t[0] + y * t[3] + z * t[6] + t[9],
                    0.0 + x * t[1] + y * t[4] + z * t[7] + t[10],
                    0.0 + x * t[2] + y * t[5] + z * t[8] + t[11],
                ), axis=1)
            return result

        def collect(name, oid, chain, active):
            key = (name, oid)
            if key in active:
                raise RuntimeError('cyclic 3MF component reference')
            obj = model(name)[1][oid]
            mesh = obj.find('c:mesh', NS)
            out = IndexedTriangles()
            if mesh is not None:
                import numpy as np
                order = [0, 2, 1] if transform_mirrors(chain) else [0, 1, 2]
                keep = prusa_keep.get(oid) if name == '3D/3dmodel.model' else None
                if name in tables:
                    table = tables[name].get(oid)
                    if table is not None:
                        out.extend_indexed(transform_vertices(table.vertices, chain),
                                            _printed_faces(np.asarray(table.triangles).reshape((-1, 3)),
                                                           keep)[:, order])
                else:
                    vertices = [tuple(float(v.get(k)) for k in ('x', 'y', 'z')) for v in mesh.findall('c:vertices/c:vertex', NS)]
                    faces = [tuple(int(tri.get(i)) for i in ('v1', 'v2', 'v3')) for tri in mesh.findall('c:triangles/c:triangle', NS)]
                    if faces:
                        face_array = np.array(faces, dtype=np.int64)
                        count = len(vertices)
                        if int(face_array.max()) >= count or int(face_array.min()) < -count:
                            # The reference generator raises IndexError from
                            # vertices[a] for exactly this range.
                            raise IndexError('3MF triangle vertex index out of range')
                        face_array = np.where(face_array < 0, face_array + count, face_array)
                        out.extend_indexed(transform_vertices(vertices, chain),
                                           _printed_faces(face_array, keep)[:, order])
            for component in obj.findall('c:components/c:component', NS):
                external = next((v for k, v in component.attrib.items() if k.endswith('}path')), name)
                out.extend(collect(external.lstrip('/'), component.get('objectid'),
                                   [transform(component)] + chain, active | {key}))
            return out
        from .source_colors import cutter_ids
        cutters = cutter_ids(archive)
        prusa_keep, prusa_cutters = _prusa_printed_ranges(archive)
        cutters = {**cutters, **prusa_cutters}
        root, objects = model('3D/3dmodel.model')
        result = IndexedTriangles()
        for item in root.findall('c:build/c:item', NS):
            if item.get('printable', '1') != '1':
                raise RuntimeError('nonprintable build item requires explicit selection')
            oid = item.get('objectid')
            if cutters and any(k[0] == oid for k in cutters):
                # Footprint/fit only: printed volumes, never negative or modifier volumes.
                top = objects[oid]
                for component in top.findall('c:components/c:component', NS):
                    if (oid, component.get('objectid')) in cutters:
                        continue
                    external = next((v for k, v in component.attrib.items() if k.endswith('}path')), '3D/3dmodel.model')
                    result.extend(collect(external.lstrip('/'), component.get('objectid'),
                                          [transform(component), transform(item)], {('3D/3dmodel.model', oid)}))
                continue
            result.extend(collect('3D/3dmodel.model', oid, [transform(item)], set()))
    if not result:
        raise RuntimeError('3MF contains no printable triangles')
    return result


def _prusa_printed_ranges(archive):
    """({object id: model-part triangle ranges}, {(object id, component id): subtype}) (#1260).

    A PrusaSlicer object written as one mesh keeps only its model-part
    triangle ranges for fit and footprint; one written as component meshes
    names its modifier, negative and support components like Bambu/Orca
    cutters. Never printed volumes either way (source_colors.prusa_volume_layout).
    """
    from .source_colors import prusa_volume_layout
    keep, cutters = {}, {}
    for oid, entry in prusa_volume_layout(archive, strict=True).items():
        if entry['mode'] == 'mesh':
            keep[oid] = [(v['first'], v['last']) for v in entry['volumes'] if v['type'] == 'ModelPart']
        else:
            for volume, component in zip(entry['volumes'], entry['components']):
                if volume['type'] != 'ModelPart':
                    cutters[(oid, component)] = volume['subtype']
    return keep, cutters


def _printed_faces(faces, keep):
    """The rows of a (n, 3) face array inside the triangle ranges `keep` (all rows when None)."""
    if keep is None:
        return faces
    import numpy as np
    mask = np.zeros(len(faces), dtype=bool)
    for first, last in keep:
        mask[first:last + 1] = True
    return faces[mask]


def _object_triangles(source, object_id):
    """World-space triangles of one build object, for per-part surface stats.

    The per-object companion to :func:`_parse_3mf_triangles`: same component
    walk and transform composition, restricted to the build items of a single
    object id, returned as a plain [(a, b, c), ...] list of world-space
    vertex triples. Returns [] when the object has no build item. Used by the
    split fit check (#221 R1), which needs one part's faces — not the whole
    model's — to measure bed contact and overhang for a reorientation.
    """
    object_id = str(object_id)

    def local(tag):
        return tag.split('}')[-1]

    def children(node, name):
        return [child for child in node if local(child.tag) == name]

    def child(node, name):
        found = children(node, name)
        return found[0] if found else None

    with zipfile.ZipFile(source) as archive:
        models = {}

        def model(name):
            # Elements are matched by local name, exactly as
            # color_geometry._world_item_points reads the same packages:
            # namespace-less and core-namespace files both parse.
            name = name.lstrip('/')
            if name not in models:
                root = ET.fromstring(archive.read(name))
                require_millimeter(root)
                objects = {}
                for resources in children(root, 'resources'):
                    for obj in children(resources, 'object'):
                        objects[obj.get('id')] = obj
                models[name] = (root, objects)
            return models[name]

        def apply(point, t):
            x, y, z = point
            return (0 + x * t[0] + y * t[3] + z * t[6] + t[9],
                    0 + x * t[1] + y * t[4] + z * t[7] + t[10],
                    0 + x * t[2] + y * t[5] + z * t[8] + t[11])

        def transform(node):
            values = list(map(float, node.get('transform', ' '.join(map(str, IDENTITY))).split()))
            if len(values) != 12:
                raise RuntimeError('invalid 3MF transform')
            return values

        def collect(name, oid, chain, active):
            key = (name, oid)
            if key in active:
                raise RuntimeError('cyclic 3MF component reference')
            obj = model(name)[1][oid]
            out = []
            mesh = child(obj, 'mesh')
            if mesh is not None:
                vertex_nodes = []
                for vertices_node in children(mesh, 'vertices'):
                    vertex_nodes.extend(children(vertices_node, 'vertex'))
                vertices = [tuple(float(v.get(k)) for k in ('x', 'y', 'z')) for v in vertex_nodes]
                for t in chain:
                    vertices = [apply(p, t) for p in vertices]
                mirrored = transform_mirrors(chain)
                keep = prusa_keep.get(oid) if name == '3D/3dmodel.model' else None
                index = -1
                for triangles_node in children(mesh, 'triangles'):
                    for tri in children(triangles_node, 'triangle'):
                        index += 1
                        if keep is not None and not any(first <= index <= last for first, last in keep):
                            # A PrusaSlicer modifier, negative or support
                            # volume is never a printed face (#1260).
                            continue
                        a, b, c = (int(tri.get(i)) for i in ('v1', 'v2', 'v3'))
                        out.append((vertices[a], vertices[c], vertices[b]) if mirrored
                                   else (vertices[a], vertices[b], vertices[c]))
            components = []
            for wrapper in children(obj, 'components'):
                components.extend(children(wrapper, 'component'))
            for component in components:
                if not active and (oid, component.get('objectid')) in prusa_cutters:
                    continue  # a PrusaSlicer component volume that never prints (#1260)
                external = next((v for k, v in component.attrib.items()
                                 if k.split('}')[-1] == 'path'), name)
                out.extend(collect(external.lstrip('/'), component.get('objectid'),
                                   [transform(component)] + chain, active | {key}))
            return out

        prusa_keep, prusa_cutters = _prusa_printed_ranges(archive)
        root, _objects = model('3D/3dmodel.model')
        result = []
        for build in children(root, 'build'):
            for item in children(build, 'item'):
                if item.get('objectid') != object_id:
                    continue
                if item.get('printable', '1') != '1':
                    raise RuntimeError('nonprintable build item requires explicit selection')
                result.extend(collect('3D/3dmodel.model', object_id, [transform(item)], set()))
        return result


def _check_rotation(rotation):
    if rotation is None:
        return None
    values = [float(v) for v in rotation]
    if len(values) != 9:
        raise ValueError('rotation must be a 3x3 row-major matrix')
    # Only rigid rotations: orthonormal rows and determinant +1 (no mirroring or scaling).
    rows = [values[0:3], values[3:6], values[6:9]]
    for i in range(3):
        for j in range(3):
            dot = sum(rows[i][k] * rows[j][k] for k in range(3))
            if abs(dot - (1.0 if i == j else 0.0)) > 1e-6:
                raise ValueError('rotation must be orthonormal')
    det = (rows[0][0] * (rows[1][1] * rows[2][2] - rows[1][2] * rows[2][1])
           - rows[0][1] * (rows[1][0] * rows[2][2] - rows[1][2] * rows[2][0])
           + rows[0][2] * (rows[1][0] * rows[2][1] - rows[1][1] * rows[2][0]))
    if abs(det - 1.0) > 1e-6:
        raise ValueError('rotation must not mirror the model')
    return values


def _check_mirror(mirror):
    """Validate an edit-plan mirror matrix (#903): orthonormal rows with
    determinant -1 — a pure reflection, no rotation or scaling smuggled in."""
    if mirror is None:
        return None
    values = [float(v) for v in mirror]
    if len(values) != 9:
        raise ValueError('mirror must be a 3x3 row-major matrix')
    rows = [values[0:3], values[3:6], values[6:9]]
    for i in range(3):
        for j in range(3):
            dot = sum(rows[i][k] * rows[j][k] for k in range(3))
            if abs(dot - (1.0 if i == j else 0.0)) > 1e-6:
                raise ValueError('mirror must be orthonormal')
    det = (rows[0][0] * (rows[1][1] * rows[2][2] - rows[1][2] * rows[2][1])
           - rows[0][1] * (rows[1][0] * rows[2][2] - rows[1][2] * rows[2][0])
           + rows[0][2] * (rows[1][0] * rows[2][1] - rows[1][1] * rows[2][0]))
    if abs(det + 1.0) > 1e-6:
        raise ValueError('mirror must be a reflection (determinant -1)')
    return values


def _rotate(point, m):
    x, y, z = point
    return (m[0] * x + m[1] * y + m[2] * z, m[3] * x + m[4] * y + m[5] * z, m[6] * x + m[7] * y + m[8] * z)


def _place_indexed(result, target, scale, rotation, bed, mirror=None):
    """_place_triangles over indexed storage: transform the shared vertices
    once, compute bounds from gathered faces in chunks, and stream the binary
    STL out in bounded batches. Arithmetic mirrors the scalar path per point:
    rotate (m[0]*x + m[1]*y + m[2]*z, ...), then scale, then translate in
    float64 before the float32 STL conversion."""
    import numpy as np
    vertices = result.vertices
    if rotation is not None:
        m = rotation
        x, y, z = vertices[:, 0], vertices[:, 1], vertices[:, 2]
        vertices = np.stack((
            m[0] * x + m[1] * y + m[2] * z,
            m[3] * x + m[4] * y + m[5] * z,
            m[6] * x + m[7] * y + m[8] * z,
        ), axis=1)
    faces = result.faces
    if mirror is not None:
        m = mirror
        x, y, z = vertices[:, 0], vertices[:, 1], vertices[:, 2]
        vertices = np.stack((
            m[0] * x + m[1] * y + m[2] * z,
            m[3] * x + m[4] * y + m[5] * z,
            m[6] * x + m[7] * y + m[8] * z,
        ), axis=1)
        # A reflection flips triangle winding; swap two indices per face so
        # normals keep pointing outward (fancy indexing copies the array).
        faces = faces[:, [0, 2, 1]]
    if scale != 1.0:
        vertices = vertices * scale
    lo = [math.inf, math.inf, math.inf]
    hi = [-math.inf, -math.inf, -math.inf]
    for start in range(0, len(faces), 8192):
        pts = vertices[faces[start:start + 8192].ravel()]
        chunk_lo, chunk_hi = pts.min(axis=0), pts.max(axis=0)
        for axis in range(3):
            lo[axis] = min(lo[axis], float(chunk_lo[axis]))
            hi[axis] = max(hi[axis], float(chunk_hi[axis]))
    bounds = [(lo[axis], hi[axis]) for axis in range(3)]
    center = [float(v) / 2 for v in (bed or BED)]
    delta = [center[a] - sum(bounds[a]) / 2 for a in (0, 1)] + [-bounds[2][0]]
    placed_bounds = [(bounds[a][0] + delta[a], bounds[a][1] + delta[a]) for a in range(3)]
    record = np.dtype([('normal', '<f4', (3,)), ('points', '<f4', (9,)), ('attr', '<u2')])
    with Path(target).open('wb') as output:
        output.write(b'3MF transformed triangles, rigid centered translation'.ljust(80, b'\0'))
        output.write(struct.pack('<I', len(result)))
        for start in range(0, len(faces), 8192):
            chunk = faces[start:start + 8192]
            pts = vertices[chunk.ravel()].reshape((-1, 3, 3)) + np.asarray(delta)
            rows = np.zeros(len(chunk), dtype=record)
            rows['points'] = pts.reshape((-1, 9)).astype('<f4')
            output.write(rows.tobytes())
    res = {'triangles': len(result), 'build_bounds_mm': bounds, 'translation_mm': delta,
           'placed_bounds_mm': placed_bounds,
           'converted_sha256': digest(target), 'policy': 'all triangles; component/build transforms; rigid translation only; float32 STL'}
    if scale != 1.0:
        res['uniform_scale'] = str(scale)
        res['scale_policy'] = 'uniform scale applied to source vertices before rigid bed centering'
    if rotation is not None:
        res['rotation_matrix'] = rotation
        res['policy'] += '; operator-selected rigid rotation applied before scale'
    if mirror is not None:
        res['mirror_matrix'] = mirror
        res['policy'] += '; operator-selected mirror applied before scale, winding corrected'
    return res


def _shifted_copies(triangles, shifts):
    """Every (dx, dy) copy of ``triangles``, in shift order, as one triangle sequence.

    Indexed storage (a 3MF source) is replicated as arrays, so a 716k triangle
    model with two copies is two array adds instead of a million tuple
    constructions (18 s); _place_indexed then treats each point with the same
    float64 arithmetic (point + shift) as the scalar loop, so the clones file
    is byte-identical. Any other sequence keeps the scalar loop.
    """
    if isinstance(triangles, IndexedTriangles) and len(triangles):
        vertices, faces = [], []
        for index, (dx, dy) in enumerate(shifts):
            faces.append(triangles.faces + index * len(triangles.vertices))
            vertices.append(triangles.vertices + np.array([dx, dy, 0.0]))
        return IndexedTriangles(np.concatenate(vertices), np.concatenate(faces))
    return [[(point[0] + dx, point[1] + dy, point[2]) for point in triangle]
            for dx, dy in shifts for triangle in triangles]


def _place_triangles(result, target, scale=1.0, rotation=None, bed=None, mirror=None):
    """Rotate (rigid), uniformly scale, then center on the bed with the lowest vertex on Z0.

    bed is the target printer's (x, y) bed in mm; the configured printer's bed when omitted (220 mm: 110, 110).
    """
    scale = float(scale) if scale is not None else 1.0
    if not scale > 0:
        raise ValueError('scale must be greater than 0')
    rotation = _check_rotation(rotation)
    mirror = _check_mirror(mirror)
    if isinstance(result, IndexedTriangles):
        return _place_indexed(result, target, scale, rotation, bed, mirror=mirror)
    if rotation is not None:
        result = [[_rotate(p, rotation) for p in tri] for tri in result]
    if mirror is not None:
        # Reflect every point and swap two vertices per triangle: a
        # reflection flips winding, and outward normals must stay outward.
        result = [[_rotate(p, mirror) for p in (tri[0], tri[2], tri[1])] for tri in result]
    if scale != 1.0:
        result = [[(p[0] * scale, p[1] * scale, p[2] * scale) for p in tri] for tri in result]
    # One rigid translation only: center XY on the bed and put the lowest vertex on Z0.
    center = [float(v) / 2 for v in (bed or BED)]
    bounds = [(min(p[a] for t in result for p in t), max(p[a] for t in result for p in t)) for a in range(3)]
    delta = [center[a] - sum(bounds[a]) / 2 for a in (0, 1)] + [-bounds[2][0]]
    placed_bounds = [(bounds[a][0] + delta[a], bounds[a][1] + delta[a]) for a in range(3)]
    with Path(target).open('wb') as output:
        output.write(b'3MF transformed triangles, rigid centered translation'.ljust(80, b'\0'))
        output.write(struct.pack('<I', len(result)))
        for triangle in result:
            output.write(struct.pack('<12fH', 0, 0, 0, *(p[a] + delta[a] for p in triangle for a in range(3)), 0))
    res = {'triangles': len(result), 'build_bounds_mm': bounds, 'translation_mm': delta,
           'placed_bounds_mm': placed_bounds,
           'converted_sha256': digest(target), 'policy': 'all triangles; component/build transforms; rigid translation only; float32 STL'}
    if scale != 1.0:
        res['uniform_scale'] = str(scale)
        res['scale_policy'] = 'uniform scale applied to source vertices before rigid bed centering'
    if rotation is not None:
        res['rotation_matrix'] = rotation
        res['policy'] += '; operator-selected rigid rotation applied before scale'
    if mirror is not None:
        res['mirror_matrix'] = mirror
        res['policy'] += '; operator-selected mirror applied before scale, winding corrected'
    return res


# One binary STL row: normal, three corners, attribute word (50 bytes).
_STL_ROW = np.dtype([('normal', '<f4', (3,)), ('corners', '<f4', (9,)), ('attribute', '<u2')])


def _stl_binary_coordinates(chunk):
    """The float32 corners of whole binary STL rows, widened to a float64 buffer.

    numpy widens float32 to float64 exactly, as struct's '<f' unpacking does,
    so this equals unpacking the rows one at a time (#1790).
    """
    if len(chunk) % 50:
        raise struct.error('binary STL rows are 50 bytes; the file ended inside a row')
    rows = np.frombuffer(chunk, dtype=_STL_ROW)
    return rows['corners'].astype(np.float64).tobytes()


def read_stl_triangles(path):
    """Read binary or ASCII STL triangles as [[(x, y, z)] * 3].

    A binary STL (at least 84 bytes, exactly 84 + 50 * count long) streams
    into CompactTriangles of its float32 corners widened to float64, one
    vectorized chunk at a time (bounded memory). Anything else is ASCII,
    every ``vertex x y z`` read through float(); the native kernel (#1790)
    parses that text the same way, and its own refusals fall back to the
    regex below.
    """
    path = Path(path)
    with path.open('rb') as stream:
        header = stream.read(84)
        if len(header) == 84:
            count = struct.unpack('<I', header[80:84])[0]
            if path.stat().st_size == 84 + count * 50:
                from .compact_geometry import CompactTriangles
                result = CompactTriangles()
                while chunk := stream.read(50 * 8192):
                    result.coordinates.frombytes(_stl_binary_coordinates(chunk))
                return result
    data = path.read_bytes()
    from .mesh_native import stl_parse
    native = stl_parse(data)
    if native is not None and native[0] == 'ascii':
        values = array('d')
        values.frombytes(native[1])
        points = list(zip(values[0::3], values[1::3], values[2::3]))
        return [points[i:i + 3] for i in range(0, len(points), 3)]
    text = data.decode('utf-8', errors='ignore')
    points = [tuple(map(float, m.groups())) for m in re.finditer(
        r'vertex\s+(\S+)\s+(\S+)\s+(\S+)', text)]
    if not points or len(points) % 3:
        raise RuntimeError(f'{path} is not a readable STL')
    return [points[i:i + 3] for i in range(0, len(points), 3)]


def source_triangles(source):
    """All printable triangles of a 3MF (build transforms applied) or STL, in source coordinates.

    Cached per process; the returned list is shared and must not be mutated.
    """
    source = Path(source)
    if source.suffix.lower() == '.3mf':
        return _3mf_triangles(source)
    key = ('stl',) + _cache_key(source)
    hit = _TRIANGLE_CACHE.get(key)
    if hit is None:
        _TRIANGLE_CACHE.clear()
        hit = _TRIANGLE_CACHE[key] = read_stl_triangles(source)
    return hit


_FOOTPRINT_CACHE: dict = {}


def fit_envelope_fits(extents_mm, bed_mm, max_height_mm, *, margin_mm=0.0, scale=1.0,
                      check_xy=True):
    """Conservative extent check shared by probe and slice.

    Probe-accepted poses must pass the slice precheck, and slice-refused poses
    must be probe-refused; the slice uses zero margin because G-code validation
    separately guards features beyond the model envelope.
    """
    x, y, z = (float(v) * float(scale) for v in extents_mm)
    bx, by = (float(v) for v in bed_mm[:2])
    return ((not check_xy or (x <= bx - 2 * float(margin_mm)
                              and y <= by - 2 * float(margin_mm)))
            and z <= float(max_height_mm))


def _footprint(source, rotation=None):
    """(XY convex hull, z_min, z_max) of the model after an optional rigid rotation.

    Orca's arrange only sees the XY hull, so the fit probe needs nothing else. Cached on
    file version + rotation so repeated scale probes skip the dense mesh entirely.
    """
    source = Path(source)
    key = (_cache_key(source), tuple(rotation) if rotation is not None else None)
    hit = _FOOTPRINT_CACHE.get(key)
    if hit is None:
        if len(_FOOTPRINT_CACHE) > 16:
            _FOOTPRINT_CACHE.clear()
        points = _unique_points(source_triangles(source))
        if not points:
            raise RuntimeError(f'Orca fit probe cannot determine capacity for {source}: projected geometry is empty')
        if rotation is None:
            xy = [(p[0], p[1]) for p in points]
            zs = [p[2] for p in points]
        else:
            m = rotation
            xy = [(m[0] * x + m[1] * y + m[2] * z, m[3] * x + m[4] * y + m[5] * z) for x, y, z in points]
            zs = [m[6] * x + m[7] * y + m[8] * z for x, y, z in points]
        hit = _FOOTPRINT_CACHE[key] = (_hull(xy), min(zs), max(zs))
    return hit


def place_stl(source, target, scale=1.0, rotation=None, bed=None, mirror=None):
    """Write a rotated/scaled/bed-centered STL from a 3MF or STL source."""
    source = Path(source)
    if source.suffix.lower() == '.3mf':
        return export_geometry(source, target, scale=scale, rotation=rotation, bed=bed, mirror=mirror)
    return _place_triangles(read_stl_triangles(source), target, scale, rotation, bed, mirror=mirror)


# Thin, print-in-place prints (flexy rings, articulated toys): per the AD5X Flexy Ring guide,
# Arachne walls, 2 walls, 15% line infill, 0.20 mm first layer at 20 mm/s, moderate wall speeds,
# and nothing that can fuse moving gaps (brim, supports, ironing, fuzzy skin).
# OrcaSlicer's built-in outer_wall_speed (mm/s), used when a process template does not set one (the Snapmaker U1's
# only sets layer_height). Read from the `; outer_wall_speed` line of an Orca 2.4.2 slice of a template without one.
ORCA_DEFAULT_OUTER_WALL_SPEED = 60.0
FLEX_PROFILE = dict(compat_registry.get_rule('arachne-flex-profile').parameters['profile'])

# Designer intent carried from a 3MF's project settings over the printer template. Support keys: the
# switch and type, plus where supports go (overhang threshold, style, critical-regions-only, small
# overhang removal, build-plate-only); speeds and Z gaps stay the template's (#275). The author's
# support_filament values are not copied either: the job points those keys at the spool intake
# picked for the project's designated support filament (#867, support_tool_pointers).
# Seam, wall order, infill angle, surface patterns, ironing and elephant-foot compensation are the
# designer's too (#868); speeds are kept only where the designer lowered them (author_settings).
PROCESS_KEYS = tuple(compat_registry.get_rule('author-intent-allowlist').parameters['keys'])


RANGE_ERROR = re.compile(r'^(\w+): (\S+) not in range \[([-0-9.eE+]+),([-0-9.eE+]+)\]', re.M)


def _clamp(value, low, high):
    def one(v):
        try:
            x = float(v)
        except ValueError:
            return v
        if low <= x <= high:
            return v
        x = min(max(x, low), high)
        return str(int(x)) if x.is_integer() else repr(x)
    if isinstance(value, list):
        return [one(v) for v in value]
    return ','.join(one(v) for v in str(value).split(','))


def _template_settings(template_root):
    settings = {}
    for name in ('machine.json', 'process.json', 'filament.json'):
        path = Path(template_root) / name
        if path.is_file():
            settings.update(json.loads(path.read_text()))
    return settings


IMPORTED_AUTO_SENTINELS = dict(compat_registry.get_rule('imported-auto-sentinel-normalization').parameters['sentinels'])


def _rewrite_project_settings(path, settings, name):
    tmp = Path(path).with_suffix('.sanitizing')
    with zipfile.ZipFile(path) as archive, zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as out:
        for info in archive.infolist():
            out.writestr(info, json.dumps(settings, indent=4) if info.filename == name else archive.read(info))
    tmp.replace(path)


def _profile_ids(paths):
    """The filament_settings_id of each profile file, in order (the job's per-tool names)."""
    ids = []
    for path in paths or ():
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        value = data.get('filament_settings_id') or [data.get('name')]
        ids.append(str(value[0] if isinstance(value, list) else value).strip().strip('"'))
    return ids


def _sanitize_imported_settings(path, templates, slot_count, filament_profiles=(), filament_template=None, slot_limit=None,
                                tower_width=None, pending=None):
    name = 'Metadata/project_settings.config'
    with zipfile.ZipFile(path) as archive:
        if name not in archive.namelist():
            return {}
        settings = json.loads(archive.read(name))
    filament_template = Path(filament_template or Path(templates) / 'filament.json')
    own = {**_template_settings(templates), **json.loads(filament_template.read_text())}
    changed = {}
    for key, sentinel in IMPORTED_AUTO_SENTINELS.items():
        previous = settings.get(key)
        if isinstance(previous, list):
            replacement = ['0' if str(value) == sentinel else value for value in previous]
        elif str(previous) == sentinel:
            replacement = '0'
        else:
            continue
        if replacement != previous:
            settings[key] = replacement
            changed[key] = [previous, replacement]
    # slot_limit is the job printer's filament positions; without one, the configured printer's.
    slot_count = max(1, min(int(slot_count), int(slot_limit or FILAMENT_SLOTS)))
    template_filament = json.loads(filament_template.read_text())
    _override = compat_registry.get_rule('imported-template-override').parameters
    per_slot_filament = tuple(key for key in template_filament if key.startswith(_override['per_slot_prefix']) and not key.endswith(_override['per_slot_exclude_suffix']))
    for key in _override['template_value_keys']:
        if key not in settings or key not in template_filament:
            continue
        template_values = template_filament[key]
        value = template_values[0] if isinstance(template_values, list) else template_values
        count = len(settings[key]) if isinstance(settings[key], list) else slot_count
        replacement = [value] * count if isinstance(settings[key], list) else value
        previous = settings[key]
        if previous != replacement:
            settings[key] = replacement
            changed[key] = [previous, replacement]
    for key in per_slot_filament:
        if key in settings and isinstance(template_filament[key], list) and template_filament[key]:
            template_values = template_filament[key]
            count = len(settings[key]) if isinstance(settings[key], list) else slot_count
            replacement = [template_values[0]] * count
            previous = settings[key]
            if previous != replacement:
                settings[key] = replacement
                changed[key] = [previous, replacement]
    for key in _override['own_template_keys']:
        if key in settings and key in own and settings[key] != own[key]:
            previous = settings[key]
            settings[key] = own[key]
            changed[key] = [previous, own[key]]
    for key, value in own.items():
        if not key.endswith(compat_registry.get_rule('settings-id-validation').parameters['key_suffix']) or key not in settings:
            continue
        if key == compat_registry.get_rule('settings-id-validation').parameters['filament_key']:
            template_id = value[0] if isinstance(value, list) else value
            count = len(settings[key]) if isinstance(settings[key], list) else slot_count
            existing = settings[key] if isinstance(settings[key], list) else [settings[key]]
            tool_ids = _profile_ids(filament_profiles)
            # Each tool's own name, the template's where the job has no profile for that tool.
            own_names = [tool_ids[index] if index < len(tool_ids) else template_id
                         for index in range(max(count, len(existing)))]
            # Each slot accepts only its own name: another slot's valid ID (or the bare template ID on a
            # slot the job has a profile for) would run that slot with the wrong filament settings.
            replacement = [
                item if sg.is_allowed_filament_id(item, {own_names[index]}) else own_names[index]
                for index, item in enumerate(existing)
            ]
            if len(replacement) < count:
                replacement.extend(own_names[len(replacement):count])
            elif len(replacement) > count and count > 0:
                replacement = replacement[:count]
        else:
            replacement = value
        previous = settings[key]
        if previous != replacement:
            settings[key] = replacement
            changed[key] = [previous, replacement]
    area = own.get('printable_area', [])
    points = [tuple(map(float, point.split('x'))) for point in area]
    min_x, max_x = min(p[0] for p in points), max(p[0] for p in points)
    min_y, max_y = min(p[1] for p in points), max(p[1] for p in points)
    # The tower Orca builds is the job's effective width (configured size, raised for a larger nozzle:
    # color_geometry.effective_tower_mm), not the template's, so clamp with that (#868).
    width = float(tower_width if tower_width else own.get('prime_tower_width', 0))
    # Per-plate positions (one list entry per plate) are each kept inside the bed.
    _tower_keys = compat_registry.get_rule('wipe-tower-bed-clamp').parameters['keys']
    for key, low, high in ((_tower_keys[0], min_x, max_x-width),
                           (_tower_keys[1], min_y, max_y-width)):
        if key in settings:
            replacement = _clamp(settings[key], low, high)
            if replacement != settings[key]:
                changed[key] = [settings[key], replacement]
                settings[key] = replacement
    if changed and pending is not None:
        pending[name] = json.dumps(settings, indent=4).encode()
    elif changed:
        _rewrite_project_settings(path, settings, name)
    return changed


def sanitize_project_settings(path, log_text='', templates=None, slot_count=None, filament_template=None, slot_limit=None,
                              tower_width=None, filament_profiles=(), pending=None):
    """Normalize Orca sentinels and foreign motion/profile data on private 3MF copies.

    filament_template is the job's filament profile; the template folder's filament.json by default.
    filament_profiles are the job's per-tool filament profiles in tool order (a multi-slot or
    multi-toolhead job): a project filament ID that is not one of the job's own names is pinned to that
    tool's own name, the template's when the job has none for it.
    tower_width is the job's effective prime-tower width; the template's when not given.
    pending, a dict, receives the changed member instead of the file: adopt_job_settings writes it, so
    a large model is compressed once, not once per step."""
    del log_text
    if Path(path).suffix.lower() != '.3mf':
        return {}
    templates = Path(templates or TEMPLATES)
    with zipfile.ZipFile(path) as archive:
        name = 'Metadata/project_settings.config'
        if name not in archive.namelist():
            return {}
        imported = json.loads(archive.read(name))
    if slot_count is None:
        slot_count = max((len(imported[key]) if isinstance(imported.get(key), list) else 1
                          for key in ('filament_settings_id', 'filament_type', 'filament_colour')
                          if imported.get(key) is not None), default=1)
    return _sanitize_imported_settings(path, templates, slot_count, filament_profiles=filament_profiles,
                                       filament_template=filament_template,
                                       slot_limit=slot_limit, tower_width=tower_width, pending=pending)


# Project keys that describe another machine, its motion or its heat. On a 3MF Orca reads directly (a
# derived plate copies its source byte for byte), one the job's own profile does not set is removed so
# Orca falls back to its default, the same value a sliced STL gets (#868). The plugin keys
# (slicing_pipeline_plugin, plugins) are literals on the same list as insurance (#1087): Orca's CLI
# never loads plugins today, but an imported project naming one is stripped, so a future CLI that
# does load them finds nothing to load; slice_guard's PROTECTED_KEYS cover slicing_pipeline_plugin
# on sliced output as well.
_FOREIGN = compat_registry.get_rule('foreign-machine-key-removal').parameters
_FOREIGN_KEY = re.compile(_FOREIGN['pattern'])
# Multi-extruder variant bookkeeping (OrcaSlicer 2.5): the printer and filament halves must agree, and the
# filament half stays, so these are never removed even though their names look like machine keys.
_VARIANT_KEY = re.compile(_FOREIGN['variant_pattern'])
# Preset bookkeeping, not settings: never rewritten from the job's templates.
_PRESET_META = frozenset(_FOREIGN['preset_meta'])
# Orca's bed type when a profile sets none, read from the `; curr_bed_type` line of an Orca 2.4.2
# AD5X slice (tests/fixtures/printers/ad5x_zmod/silk_pla_slot2_sliced.gcode.txt).
ORCA_DEFAULT_BED_TYPE = compat_registry.get_rule('bed-type-replacement').parameters['default_bed_type']
_MODEL_SETTINGS = 'Metadata/model_settings.config'
_LAYER_RANGES = 'Metadata/layer_config_ranges.xml'
# Object and part metadata that is structure, not a setting override.
_STRUCTURAL_META = frozenset(compat_registry.get_rule('override-restriction').parameters['structural_meta'])


def _rewrite_entries(path, entries, remove=frozenset()):
    """Replace the named members of a private 3MF copy and drop the `remove` members;
    every other member is copied as is. An entry the copy does not have yet is added
    (the PrusaSlicer conversion writes project_settings.config where none existed)."""
    tmp = Path(path).with_suffix('.sanitizing')
    with zipfile.ZipFile(path) as archive, zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as out:
        existing = set()
        for info in archive.infolist():
            if info.filename in remove:
                continue
            existing.add(info.filename)
            out.writestr(info, entries[info.filename] if info.filename in entries else archive.read(info))
        for name, data in entries.items():
            if name not in existing:
                out.writestr(name, data)
    tmp.replace(path)


def _prusa_model_settings(prusa_model, model_data, job):
    """model_settings.config bytes converted from a PrusaSlicer Slic3r_PE_model.config (#867).

    Volumes become parts in component order, with the mesh object ids the model file
    declares; a volume count that disagrees with the components leaves every part with
    the object-level settings only. Per-volume extruders clamp to the job's filament
    count (a one-filament plate job points every volume at its one filament, the same
    end state export_single_color_plate writes for Bambu plates). Settings arrive
    translated to Orca names; the caller's override restriction applies to the result.
    """
    parsed = author_settings.parse_prusa_model(prusa_model)
    if not parsed:
        return None
    components = {}
    printable = None
    if model_data:
        try:
            root = ET.fromstring(model_data)
        except ET.ParseError:
            root = None
        if root is not None:
            printable = {node.get('objectid') for node in root.iter()
                         if node.tag.split('}')[-1] == 'item' and node.get('printable', '1') != '0'}
            for node in root.iter():
                if node.tag.split('}')[-1] != 'object' or node.get('id') is None:
                    continue
                ids = [comp.get('objectid') for holder in node if holder.tag.split('}')[-1] == 'components'
                       for comp in holder if comp.tag.split('}')[-1] == 'component']
                if ids:
                    components[node.get('id')] = ids
    colors = job.get('filament_colour')
    filament_count = len(colors) if isinstance(colors, list) and colors else None

    def extruder(value):
        ext = value or 1
        return str(min(ext, filament_count) if filament_count else ext)

    config = ET.Element('config')
    from .source_colors import PRUSA_VOLUME_SUBTYPES
    for oid, entry in parsed.items():
        ids = components.get(oid) or [oid]
        volumes = entry['volumes']
        matched = len(volumes) == len(ids)
        others = [v for v in volumes if v.get('type', 'ModelPart') != 'ModelPart']
        if others and (printable is None or oid in printable) and (
                not matched or any(v['type'] not in PRUSA_VOLUME_SUBTYPES for v in others)):
            # A modifier, negative or support volume that is a triangle range
            # of the object's one mesh (#1260) has no part of its own to type
            # here: as a plain part it would print as solid plastic.
            named = ', '.join(f"{v.get('name') or 'unnamed'!r} ({v['type']})" for v in others)
            raise RuntimeError(f'PrusaSlicer object {oid} carries {named} inside its mesh, which '
                               'this plate cannot carry as typed volumes (they would print as solid '
                               'plastic); refusing the slice')
        obj_el = ET.SubElement(config, 'object', id=oid)
        if entry['name']:
            ET.SubElement(obj_el, 'metadata', key='name', value=entry['name'])
        ET.SubElement(obj_el, 'metadata', key='extruder', value=extruder(entry['extruder']))
        for index, pid in enumerate(ids):
            volume = volumes[index] if matched else {}
            # A component volume keeps its PrusaSlicer type as the Orca
            # subtype (#1260): a modifier stays a modifier, never a solid.
            subtype = PRUSA_VOLUME_SUBTYPES.get(volume.get('type') or 'ModelPart', 'normal_part')
            part_el = ET.SubElement(obj_el, 'part', id=str(pid), subtype=subtype)
            name = volume.get('name') or entry['name']
            if name:
                ET.SubElement(part_el, 'metadata', key='name', value=name)
            ET.SubElement(part_el, 'metadata', key='extruder',
                          value=extruder(volume.get('extruder') or entry['extruder']))
            for key, value in {**entry['settings'], **(volume.get('settings') or {})}.items():
                ET.SubElement(part_el, 'metadata', key=key, value=str(value))
    return ET.tostring(config, encoding='utf-8', xml_declaration=True)


def _job_value(key, project_value, job_value):
    """The job's value in the shape the project stores: a per-filament list keeps its length."""
    from .color_geometry import _PER_FILAMENT_KEYS
    if (isinstance(project_value, list) and isinstance(job_value, list) and job_value
            and len(project_value) != len(job_value) and _PER_FILAMENT_KEYS.fullmatch(key)):
        return [job_value[0]] * len(project_value)
    return job_value


def _restrict_overrides(data, element, drop):
    """Remove the metadata (or layer-range option) lines `drop(key, value)` names inside each `element` block."""
    if element == b'option':
        pattern = rb'[ \t]*<option opt_key="([^"]+)"\s*>([^<]*)</option>[ \t]*\r?\n?'
        blocks = [(0, len(data))]
    else:
        pattern = rb'[ \t]*<metadata key="([^"]+)" value="([^"]*)"\s*/>[ \t]*\r?\n?'
        blocks = [m.span() for m in re.finditer(rb'<' + element + rb'\b.*?</' + element + rb'>', data, re.S)]
    removed, out, last = [], [], 0
    for start, end in blocks:
        def edit(match):
            key, value = match.group(1).decode(), match.group(2).decode()
            if drop(key, value):
                removed.append(key)
                return b''
            return match.group(0)
        out += [data[last:start], re.sub(pattern, edit, data[start:end])]
        last = end
    out.append(data[last:])
    return b''.join(out), removed


def adopt_job_settings(path, job, kept=PROCESS_KEYS, pending=None):
    """Make a private 3MF copy describe the job's own profile, not the source printer's (#868).

    A derived plate (route (c): merges and splits) is a byte copy of its source package, so the
    source's project_settings.config and per-object overrides reach Orca with it. On the copy:
    every project key the job's merged machine/process/filament profile sets takes the job's value
    (the author's kept keys are already in that profile); a machine, motion, temperature or bed-type
    key the job leaves unset is removed; curr_bed_type becomes the job's (Orca's default when the
    job sets none); inherits and different_settings_to_system are cleared, so no setting is treated
    as a user change to re-apply. Object and part overrides in model_settings.config and height-range
    options are limited to the kept author-intent keys, enum-checked like the project's, and a plate
    keeps no foreign machine or bed setting. A PrusaSlicer plate carries its settings in
    Slic3r_PE.config / Slic3r_PE_model.config instead: the project config is translated and
    adopted the same way, the per-object config is converted to model_settings.config, and
    both Prusa members are removed from the copy (#867). pending holds members an earlier step
    changed but did not write (sanitize_project_settings): they are read in place of the file's
    and written here. Returns {entry or key: [old, new]} for what changed.
    """
    path = Path(path)
    if path.suffix.lower() != '.3mf':
        return {}
    name = 'Metadata/project_settings.config'
    entries = dict(pending or {})
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        project = json.loads(entries.get(name) or archive.read(name)) if name in names else None
        model_settings = archive.read(_MODEL_SETTINGS) if _MODEL_SETTINGS in names else None
        ranges = archive.read(_LAYER_RANGES) if _LAYER_RANGES in names else None
        prusa_config = archive.read(author_settings.PRUSA_CONFIG) \
            if project is None and author_settings.PRUSA_CONFIG in names else None
        prusa_model = archive.read(author_settings.PRUSA_MODEL) \
            if model_settings is None and author_settings.PRUSA_MODEL in names else None
        model_data = archive.read('3D/3dmodel.model') \
            if prusa_model is not None and '3D/3dmodel.model' in names else None
    changed, remove = {}, set()
    if prusa_config is not None:
        # A PrusaSlicer plate carries its project settings in Slic3r_PE.config, which Orca
        # would read with Prusa machine values: translate it and adopt it like any project
        # config, then drop the Prusa member so only the adopted config reaches Orca (#867).
        project = author_settings.prusa_project(prusa_config)
        remove.add(author_settings.PRUSA_CONFIG)
        changed[author_settings.PRUSA_CONFIG] = ['present',
                                                 'translated into project_settings.config and removed']
    if project is not None:
        for key in list(project):
            previous = project[key]
            if key in compat_registry.get_rule('preset-bookkeeping-clearing').parameters['keys']:
                replacement = [''] * len(previous) if isinstance(previous, list) else ''
            elif key == 'curr_bed_type':
                replacement = job.get('curr_bed_type', ORCA_DEFAULT_BED_TYPE)
            elif key in _PRESET_META:
                continue
            elif key in job:
                replacement = _job_value(key, previous, job[key])
            elif _FOREIGN_KEY.fullmatch(key) and key not in kept and not _VARIANT_KEY.fullmatch(key):
                del project[key]
                changed[key] = [previous, None]
                continue
            else:
                continue
            if replacement != previous:
                project[key] = replacement
                changed[key] = [previous, replacement]
        if prusa_config is not None:
            # The translation carries none of the machine half a Bambu project would
            # name (printer model, start G-code, bed type): seed it from the job, so
            # the adopted config describes the job's printer whole, not by omission.
            for key, value in job.items():
                if key not in project and key not in _PRESET_META:
                    project[key] = value
                    changed[key] = [None, value]
        if changed or prusa_config is not None:
            entries[name] = json.dumps(project, indent=4).encode()
    config_keys = set(job) | set(project or {})
    kept = set(kept)

    def override(key, value):
        # An object or part override survives only as a kept author key with a value Orca accepts.
        if key in _STRUCTURAL_META or key.startswith('source_'):
            return False
        if key in kept:
            return author_settings.invalid_enum(key, value)
        return key in config_keys

    if prusa_model is not None:
        # Per-object settings in PrusaSlicer's own member: convert to the model_settings
        # Orca reads, with the same override restriction as an authored one (#867).
        model_settings = _prusa_model_settings(prusa_model, model_data, job)
        if model_settings is not None:
            remove.add(author_settings.PRUSA_MODEL)
            changed[author_settings.PRUSA_MODEL] = ['present',
                                                    'converted into model_settings.config and removed']
    if model_settings is not None:
        data, dropped = _restrict_overrides(model_settings, b'object', override)
        data, plate_dropped = _restrict_overrides(data, b'plate', lambda key, value: bool(_FOREIGN_KEY.fullmatch(key)))
        if dropped or plate_dropped or prusa_model is not None:
            entries[_MODEL_SETTINGS] = data
            if dropped or plate_dropped:
                changed[_MODEL_SETTINGS] = [sorted(set(dropped + plate_dropped)), None]
    if ranges is not None:
        data, dropped = _restrict_overrides(ranges, b'option', override)
        # Height-range extruder options are filament references, not structural
        # metadata (Phase C, #1110 C6; registry rule height-range-extruder-remap):
        # the plate this copy describes was already renumbered by its export
        # (a single-color collapse to filament 1, or the compacted job tools),
        # so an option naming an extruder past the job's filament count is
        # stale and clamps to the job's last filament — the same clamp
        # _prusa_model_settings applies to per-volume extruders. (The generic
        # package remapper, which knows the exact mapping, translates these
        # values precisely instead of clamping.) Options within the job's
        # numbering are the author's height intent and stay.
        job_count = next((len(job[key]) for key in ('filament_colour', 'nozzle_temperature',
                                                     'filament_type')
                          if isinstance(job.get(key), list) and job[key]), None)
        clamped = []

        def _clamp_range_extruder(match):
            value = int(match.group(2))
            if job_count is not None and value > job_count:
                clamped.append(f'extruder:{value}->{job_count}')
                return match.group(1) + str(job_count).encode() + match.group(3)
            return match.group(0)

        if job_count is not None:
            data = re.sub(rb'(<option opt_key="extruder">)(\d+)(</option>)',
                          _clamp_range_extruder, data)
        if dropped or clamped:
            entries[_LAYER_RANGES] = data
            changed[_LAYER_RANGES] = [sorted(set(dropped + clamped)), None]
    if entries or remove:
        _rewrite_entries(path, entries, remove)
    return changed


def _job_filaments(filament, filament_paths):
    """The job's filament profile with one entry per loaded filament in each per-filament list (#1279).

    filament_paths are the per-tool profiles in tool order. A key every one of
    them sets as a one-entry list becomes the list of their entries; every
    other key keeps the base profile's value.
    """
    profiles = [json.loads(Path(path).read_text()) for path in filament_paths]
    merged = dict(filament)
    for key in set().union(*profiles) if profiles else ():
        values = [profile.get(key) for profile in profiles]
        if all(isinstance(value, list) and len(value) == 1 for value in values):
            merged[key] = [value[0] for value in values]
    return merged


def support_tool_pointers(manifest, decisions, mapping, multi_tool):
    """{support process key: tool index} for a project's designated support filament (#867).

    The author named a filament for the supports (and optionally a second one for the
    interface layers) that no part prints with; intake asked about it like any other
    source color, so the decision names a spool for it. A tool the geometry does not
    use is added to `mapping` so its spool is loaded with the job; on a multi_tool
    printer the tool is the picked toolhead itself. The caller points the process
    keys at tool + 1 (Orca numbers filaments from 1; 0 is the object's own).
    """
    designated = (manifest or {}).get('support_filaments') or {}
    if not designated or not decisions or mapping is None:
        return {}
    if decisions.get('mode') == 'per_part':
        choices = decisions.get('choices') or {}
    else:
        from ..jobs.slice import _per_part_view
        choices = _per_part_view(manifest, decisions).get('choices') or {}
    tools = {int(tool): int(slot) for tool, slot in mapping.items()}
    out = {}
    for key, field in (('support_filament', 'base'), ('support_interface_filament', 'interface')):
        ext = designated.get(field)
        row = choices.get(f'filament:{ext}') if ext else None
        if not row:
            continue
        slot = int(row['slot'])
        tool = next((t for t, s in tools.items() if s == slot), None)
        if tool is None:
            tool = slot - 1 if multi_tool else (max(tools) + 1 if tools else 0)
            tools[tool] = slot
            mapping[str(tool)] = slot
        out[key] = tool
    return out


def clamp_rejected_settings(path, log_text):
    """Clamp only keys Orca names in a range error, to Orca's stated bounds.

    This is the post-failure recovery. It does not pre-normalize imported
    sentinels and it does not touch keys absent from the log.
    """
    bad = {m.group(1): (float(m.group(3)), float(m.group(4))) for m in RANGE_ERROR.finditer(log_text or '')}
    if not bad or Path(path).suffix.lower() != '.3mf':
        return {}
    name = 'Metadata/project_settings.config'
    with zipfile.ZipFile(path) as archive:
        if name not in archive.namelist():
            return {}
        settings = json.loads(archive.read(name))
    changed = {}
    for key, (low, high) in bad.items():
        if key in settings:
            new = _clamp(settings[key], low, high)
            if new != settings[key]:
                changed[key] = [settings[key], new]
                settings[key] = new
    if not changed:
        return {}
    _rewrite_project_settings(path, settings, name)
    return changed


def finalize_zmod(path, color, material, printer=None):
    """Single logical tool equivalent of official zmod-preprocess color/MD5 steps (the printer's ZMod code).

    Does not select a physical slot.
    """
    return (printer or printers.current()).native.finalize(path, (color, material))


def slicer_choice(printer):
    """Primary slicer for this printer: [printer] slicer for the configured model, else its vendor default.

    The vendor's first slicer: Bambu Studio for every Bambu Lab printer, OrcaSlicer for everyone else."""
    vendor = printer.model.vendor
    default = vendor.slicers[0] if vendor else 'orca'
    if printer.config.get('printer', {}).get('model') != printer.key:
        return default
    return printer.config['printer'].get('slicer') or default


def _keep_failure_logs(folder: Path) -> Path:
    """Copy slicer logs out of a slice folder that is deleted after a failure; return the kept dir."""
    folder = Path(folder)
    try:
        from ..runtime import _config
        keep = Path(_config.state_home()) / 'state' / 'slice-failures' / folder.name
        keep.mkdir(parents=True, exist_ok=True)
        for name in ('orca.log', 'flash-studio.log', 'bambu.log', 'result.json', '00000.log', 'process.json', 'machine.json'):
            if (folder / name).is_file():
                shutil.copy2(folder / name, keep / name)
        return keep
    except Exception:  # never mask the slicer error with a logging error
        return folder


def _spawn_slicer(command, *, timeout, cwd):
    """subprocess.run for a slicer under the container's CPU budget, with a clear PID-limit failure.

    The affinity mask (taskset) and the pool environment keep Orca's TBB and BLAS pools to the CPUs the
    container may really use. When the process is refused (EAGAIN) or times out while the container is
    at its PID limit, the cause is the limit, so say so instead of reporting a bare failure or timeout.
    subprocess.run kills the slicer before it raises, which frees its threads, so the PID count is
    sampled by a timer just before the timeout, while they are still alive.
    """
    slicer_gate.wait()
    sampled = []
    timer = threading.Timer(max(timeout - min(1.0, timeout * 0.1), 0),
                            lambda: sampled.append(resources.pid_limit_error()))
    timer.daemon = True
    try:
        timer.start()
    except RuntimeError:  # no thread to spare is itself the PID limit; checked after the failure
        logger.debug("Best-effort recovery from RuntimeError", exc_info=True)
    try:
        return subprocess.run(resources.slicer_command(command), capture_output=True, text=True,
                              timeout=timeout, cwd=cwd, env=resources.child_env())
    except subprocess.TimeoutExpired as exc:
        limit = next((found for found in sampled if found is not None), None) or resources.pid_limit_error()
        if limit is not None:
            raise limit from exc
        raise
    except OSError as exc:
        limit = resources.explain_spawn_failure(exc)
        if limit is not None:
            raise limit from exc
        raise
    finally:
        timer.cancel()


def normalize_3mf_core_namespace(path):
    """Rewrite every .model part of the 3MF at path through default_core_namespace, in place.

    Only touches the archive when some part changes; entry order, names and other bytes are kept.
    """
    with zipfile.ZipFile(path) as archive:
        entries = [(info, archive.read(info.filename)) for info in archive.infolist()]
    changed = False
    for index, (info, data) in enumerate(entries):
        if info.filename.lower().endswith('.model'):
            fixed = default_core_namespace(data)
            if fixed != data:
                entries[index] = (info, fixed)
                changed = True
    if not changed:
        return False
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as out:
        for info, data in entries:
            out.writestr(info.filename, data)
    return True


def convert_percent_line_widths(profile, nozzle_diameter):
    """A copy of `profile` with percentage line widths as absolute millimeters.

    Registry rule orca-percent-line-width-to-bambu-mm: Orca percentages are relative to the
    destination machine's nozzle diameter, while Bambu Studio reads the same keys as
    absolute millimeters. Only keys the rule names (its suffix and percent marker) convert.
    """
    rule = compat_registry.get_rule('orca-percent-line-width-to-bambu-mm').parameters
    out = dict(profile)
    for key, raw_value in profile.items():
        if key.endswith(rule['key_suffix']) and str(raw_value).strip().endswith(rule['percent_marker']):
            value = str(raw_value).strip()
            out[key] = f"{nozzle_diameter * float(value[:-1]) / 100:g}"
    return out


_BAMBU_NOT_INSTALLED = ('the Bambu Studio fallback slicer is not installed in this image, '
                        'so there was no second attempt')


def _run_slicer(command, name, folder, timing_sink=None):
    """subprocess.run for a slicer, logging the command name, exit code and elapsed time.

    Arguments are not logged (they hold local paths and profile contents); the slicer's own output is
    kept in <folder>/orca.log or bambu.log, and a failure logs where to find it.

    The elapsed seconds also land on ``result.elapsed_s`` and, when a
    ``timing_sink`` list is given, in that list (#952): before this, the
    slicer's time existed only in this log line, so TIMING.jsonl could not
    split orca_begin -> orca_finalize_done into slicer time vs the Python
    finalize/guard time around it.
    """
    slicer_gate.wait()  # before the clock starts: a wait for the slicer is not slicer time (#2329)
    started = time.monotonic()
    logger.info('%s run started folder=%s', name, folder)
    try:
        # Run inside the job folder: OrcaSlicer 2.5 writes 00000.log into its working
        # directory at startup and aborts when that directory is not writable (the
        # Docker image's /app is not). The folder is also where _keep_failure_logs
        # already collects 00000.log from.
        result = _spawn_slicer(command, timeout=600, cwd=folder)
    except (subprocess.TimeoutExpired, OSError, resources.ResourceLimitError) as exc:
        if timing_sink is not None:
            timing_sink.append(time.monotonic() - started)
        logger.exception('%s did not complete after %.1fs', name, time.monotonic() - started)
        # Preserve partial output before background-slice cleanup removes the work
        # folder. Resource limits retain their own, more specific explanation.
        if isinstance(exc, subprocess.TimeoutExpired):
            def decoded(value):
                return value.decode(errors='replace') if isinstance(value, bytes) else (value or '')
            filename = {'OrcaSlicer': 'orca.log', 'Bambu Studio': 'bambu.log',
                        'Flash Studio': 'flash-studio.log'}[name]
            try:
                (folder / filename).write_text(decoded(exc.stdout) + decoded(exc.stderr))
            except OSError:
                logger.warning('Could not save partial %s timeout output', name, exc_info=True)
        kept = _keep_failure_logs(folder)
        # Keep the existing missing-executable API: callers may distinguish it
        # from a failed engine run. The worker protocol preserves this type too.
        if isinstance(exc, (resources.ResourceLimitError, FileNotFoundError)):
            raise
        kind = 'timeout' if isinstance(exc, subprocess.TimeoutExpired) else 'launch'
        raise SliceFailure(f'{name} did not complete: {exc}; logs: {kept}',
                           kind=kind, slicer=name) from exc
    result.elapsed_s = time.monotonic() - started
    if timing_sink is not None:
        timing_sink.append(result.elapsed_s)
    level = logging.WARNING if result.returncode else logging.INFO
    logger.log(level, '%s run finished rc=%s in %.1fs', name, result.returncode, result.elapsed_s)
    if result.returncode:
        tail = (result.stdout + result.stderr).strip().splitlines()[-3:]
        logger.debug('%s output tail: %s', name, ' | '.join(tail))
    return result


# ZMod Nopoop (use_trash_on_print=0): the prime tower is the only purge, so a
# colour change must flush enough there. Per change: Orca's own default flush
# volume (280 mm^3) plus ZMod's AD5X profile nozzle volume (144 mm^3), at
# multiplier 1 (Orca 2.4 defaults flush_multiplier to 0.3). ZMod's profiles
# (ghzserg/zmod_preprocess profiles/orcaslicer "AD5X Nopoop") also need wipe
# tower Type 2, purge in prime tower, by-layer sequence and no ramming.
NOPOOP_NOZZLE_VOLUME_MM3 = 144
NOPOOP_FLUSH_MM3 = 280 + NOPOOP_NOZZLE_VOLUME_MM3


def ifs_purge_settings(printer, state, tools, plan=None):
    """Match an IFS multicolor slice to the printer's ZMod color-change purge (core/purge.py).

    Returns (mode, machine_updates, process_updates). mode is 1 when the printer
    purges into its chute, 0 for Nopoop, 'unknown' when the mode could not be
    read, or None for a printer without ZMod. The chute modes slice without a
    prime tower (enable_prime_tower 0) unless purge.prime_tower is on; 'unknown'
    and any non-ZMod IFS printer keep the long-standing prime-tower profile.
    0 (Nopoop) turns on purging into the prime tower with explicit flush
    volumes. A slicer-controlled-poop plan (2) is refused: Print Handy has no
    such profile yet. purge.flush_multiplier, when set, replaces Orca's.
    """
    from . import purge
    plan = plan or purge.resolve(state=state, adapter=printer, live=True)
    if not plan.zmod:
        return None, {}, {'purge_in_prime_tower': '0'}
    if plan.refusal:
        raise RuntimeError(plan.refusal)
    multiplier = ['%g' % plan.flush_multiplier] if plan.flush_multiplier is not None else None
    if plan.mode == 'prime_tower':
        flush = [('0' if src == dst else str(NOPOOP_FLUSH_MM3)) for src in range(tools) for dst in range(tools)]
        machine = {'purge_in_prime_tower': '1', 'wipe_tower_type': 'type2', 'enable_filament_ramming': '0',
                   'nozzle_volume': [str(NOPOOP_NOZZLE_VOLUME_MM3)]}
        process = {'purge_in_prime_tower': '1', 'print_sequence': 'by layer',
                   'flush_multiplier': multiplier or ['1'], 'flush_volumes_matrix': flush}
        return 0, machine, process
    # printer_chute, or unknown (ZMod's default is 1, and this is the profile every AD5X
    # multicolor slice used before the mode was read).
    process = {'purge_in_prime_tower': '0'}
    if plan.towerless:
        process['enable_prime_tower'] = '0'
    if multiplier:
        process['flush_multiplier'] = multiplier
    return (1 if plan.mode == 'printer_chute' else 'unknown'), {}, process


def start_mesh_profile(state):
    """The START_PRINT MESH= name for the calibration mode this printer is held to.

    Same rule as model_job.mesh_readiness: only the native screen uses the native
    baseline mesh; screenless ZMod uses the saved 'auto' mesh. The launch check
    requires live display_off to match calibration_authority.mode, so slicing by that
    mode is what the launch will accept (2026-10-30: a screenless slice wrote
    MESH=MESH_DATA from the native-era baseline and the start refused it).
    """
    if (state.get('calibration_authority') or {}).get('mode') == 'screenless':
        return 'auto'
    mesh = (state.get('calibration_baseline') or {}).get('native_mesh', 'auto')
    if not isinstance(mesh, str) or not re.fullmatch(r'[A-Za-z0-9_]+', mesh):
        raise RuntimeError('invalid calibration baseline mesh')
    return mesh


def apply_supports_decision(process, supports, painted, first_layer=False):
    """Apply an operator's supports decision to Orca process settings, in place.

    The one resolution of that decision: slice_model applies it, and the background slice compares a
    first slice with it to skip an identical with-supports run (#1779, #1939). ``painted`` is called
    only when it matters (it reads the source). Returns (keys set besides enable_support, notes for the
    author-settings report).
    """
    process['enable_support'] = '1' if supports else '0'
    changed, notes = [], []
    if (supports and str(process.get('support_type') or '').endswith('(manual)')
            and not first_layer and not painted()):
        # Manual placement only supports painted enforcers: with none painted, the
        # operator's "with supports" would slice with no supports at all (#1373 review).
        process['support_type'] = process['support_type'].replace('(manual)', '(auto)')
        changed.append('support_type')
        notes.append('supports set to automatic placement: the project asked for manual '
                     'placement but paints no support enforcers')
    if supports and 'support_type' not in process:
        process['support_type'] = 'tree(auto)'
        changed.append('support_type')
    return changed, notes


def _validate_slice_decisions(manifest, color_decisions, state, resolve, *, object_ids=None):
    """Validate slice color decisions, scoping to selected plates/objects when ``object_ids`` is given."""
    from .color_geometry import _narrow_manifest_for_objects
    from .source_colors import canonical_prompts, prompts, validate_decisions

    if object_ids is not None and isinstance(color_decisions, dict) and color_decisions.get('mode') == 'per_part':
        want = {str(o) for o in object_ids}
        schema = color_decisions.get('schema')
        if schema in (None, 'part_slots_v1'):
            planner = canonical_prompts if schema == 'part_slots_v1' else prompts
            added = set(((color_decisions.get('fallback') or {}).get('added_keys')) or [])
            choice_keys = set((color_decisions.get('choices') or {}).keys())
            full_keys = {row['key'] for row in planner(manifest)}
            plates = manifest.get('plates') or []
            matched_plates = [
                str(pl['id']) for pl in plates
                if pl.get('id') is not None and pl.get('object_ids')
                and {str(o) for o in pl['object_ids']} <= want
            ]
            matched_objs = {
                str(o) for pl in plates
                if str(pl.get('id')) in set(matched_plates)
                for o in (pl.get('object_ids') or [])
            }
            if matched_plates and matched_objs == want:
                plate_keys = {row['key'] for row in planner(manifest, selected_plate_ids=matched_plates)}
                if choice_keys == plate_keys | added and choice_keys != full_keys | added:
                    return validate_decisions(manifest, color_decisions, state, resolve, selected_plate_ids=matched_plates)
            narrowed = _narrow_manifest_for_objects(manifest, want)
            sub_keys = {row['key'] for row in planner(narrowed)}
            if choice_keys == sub_keys | added and choice_keys != full_keys | added:
                return validate_decisions(narrowed, color_decisions, state, resolve)
    return validate_decisions(manifest, color_decisions, state, resolve)


def _resolve_slice_nozzle_diameter(state, printer, view=None, printer_id=None, tools=None):
    """Resolve ``(diameter_mm, source)`` for a slice; refuses when nothing names what is fitted.

    The hardware record's diameter, else the size ``toolheads`` names for the job's own toolheads
    (``tools``, 0-based; see ``hardware.resolve_job_nozzle_diameter``). A slice with no tool channel
    prints with the first head and takes that head's size. A printer-wide configured size alone
    never answers: it seeds the record instead. A job whose toolheads carry different sizes is
    refused: one process profile cannot be right for both.
    """
    from . import hardware
    resolved_view = view if isinstance(view, dict) else (getattr(printer, 'config', None) or {})
    try:
        diameter, source = hardware.resolve_job_nozzle_diameter(
            resolved_view, state, model=getattr(printer, 'model', None), tools=tools)
    except hardware.JobToolNozzleError as exc:
        # A size with no tuned profile is the reason to give first: picking other toolheads, the
        # answer to a mix of tuned sizes, would only meet that refusal next (P09, #2230).
        _refuse_untuned_nozzles(printer, list(enumerate(hardware.toolhead_diameters(
            resolved_view, model=getattr(printer, 'model', None)) or ())), NOZZLE_MM)
        from .slice_refusal import SliceRefusal
        named = ', '.join(f'toolhead {tool + 1} ({size:g} mm)' if size is not None else f'toolhead {tool + 1} (not fitted)'
                          for tool, size in sorted(exc.sizes.items()))
        raise SliceRefusal(
            f'{printer.label}: {exc}; one job is sliced with one layer height and line width. Nothing sliced',
            plain=(f'This job uses {named} on the {printer.label}. One job is sliced with one layer height '
                   'and line width, so its toolheads must carry the same nozzle size.'),
            next_step=('Pick toolheads that carry the same nozzle size, or correct the nozzle sizes in the '
                       "printer's toolhead settings, then prepare the model again.")) from exc
    if diameter is None:
        from .slice_refusal import missing_nozzle, printer_id_for_moonraker
        config = resolved_view if isinstance(resolved_view, dict) else {}
        url = (config.get('services') or {}).get('moonraker_url') if isinstance(config, dict) else None
        resolved_printer_id = printer_id
        if not resolved_printer_id:
            try:
                resolved_printer_id = printer_id_for_moonraker(url)
            except Exception as exc:  # the command keeps its placeholder; the refusal still stands
                logger.debug('no roster id for the nozzle refusal (%s: %s)', type(exc).__name__, exc)
        raise missing_nozzle(
            f'the {printer.label} hardware record has no valid nozzle diameter; refusing to assume one',
            printer_label=printer.label, printer_id=resolved_printer_id, moonraker_url=url)
    return diameter, source


def _recorded_toolheads(state, printer):
    """``{position: record}`` for every toolhead whose record names a filament material."""
    from ..jobs.filament import position_limit
    slots = state.get('filament_slots') if isinstance(state, dict) else None
    recorded = {}
    for number in range(1, position_limit(printer) + 1):
        record = slots.get(str(number)) if isinstance(slots, dict) else None
        if isinstance(record, dict) and str(record.get('material') or '').strip():
            recorded[number] = record
    return recorded


def implied_toolhead(state, printer):
    """The toolhead position (1-based) a slice nobody picked one for prints with; None when unclear.

    The one toolhead whose record holds the active spool, else, with no active spool, the only
    toolhead with a filament recorded. Reads the hardware record alone, so the slice and the slice
    recipe that identifies it (slice_recipe) always name the same toolhead.
    """
    recorded = _recorded_toolheads(state, printer)
    spool = state.get('spool') if isinstance(state, dict) else None
    spool = spool if isinstance(spool, dict) else {}
    active = spool.get('spoolman_id')
    if active is not None:
        holding = [n for n, record in recorded.items() if record.get('spoolman_id') == active]
        return holding[0] if len(holding) == 1 else None
    return next(iter(recorded)) if not spool.get('material') and len(recorded) == 1 else None


def implied_tool_decisions(source, state, printer, filament_slot=None):
    """The decisions of a slice nobody picked a toolhead for, on a tool-based printer (#2230 P08/P12).

    The plain slice path has no tool channel: it prints with the first toolhead whatever spool the
    job is for. ``filament_slot`` names the toolhead instead when the caller gives one, else the
    recorded spools do (:func:`implied_toolhead`). Returns ``None`` for the first toolhead when the
    caller named it or it holds the active spool: the plain path already prints with it and that
    spool. When nothing names exactly one toolhead the slice is refused; it never starts on the
    first one by default.
    """
    from ..jobs.filament import position_limit
    from .slice_refusal import SliceRefusal, unconfirmed_slot_color
    from .source_colors import inventory
    recorded = _recorded_toolheads(state, printer)
    if filament_slot is not None:
        if type(filament_slot) is not int or not 1 <= filament_slot <= position_limit(printer):
            raise ValueError(f'filament slot must be an integer from 1 through {position_limit(printer)}')
        record = recorded.get(filament_slot)
        if record is None:
            require_tool_filaments(printer, state, [filament_slot - 1])
        slot = filament_slot
        if slot == 1:
            return None
    else:
        slot = implied_toolhead(state, printer)
        if slot == 1 and (state.get('spool') or {}).get('spoolman_id') is not None:
            return None
    if slot is None:
        loaded = ', '.join(f'toolhead {n} {record["material"]}' for n, record in recorded.items())
        raise SliceRefusal(
            f'{printer.label}: no toolhead was picked and the active spool does not name exactly one '
            f'(recorded: {loaded or "none"}); refusing to assume the first toolhead. Nothing sliced',
            plain=(f'No toolhead was picked for this job, and the active spool does not say which '
                   f'{printer.label} toolhead to use, so I stopped before slicing.'),
            next_step=('Pick the toolhead to print with, or record the spool loaded on each toolhead, '
                       'then prepare the model again.'))
    record = recorded[slot]
    if not record.get('spoolman_id') or not record.get('physical_color_verified'):
        # The rule the plain path holds a slot spool to: nobody picked it, so the record must be sure.
        raise unconfirmed_slot_color(slot, record, 'toolhead color/material mapping is unverified')
    color = next((value.strip() for value in (record.get('color'), record.get('name'))
                  if isinstance(value, str) and value.strip()), 'loaded')
    return {'source_sha256': inventory(source).get('source_sha256') or digest(source), 'mode': 'single_color',
            'schema': 'part_slots_v1',
            'selection': {'slot': slot, 'color': color, 'material': record['material'],
                          'spoolman_id': record.get('spoolman_id')}}


def _require_printed_tools(text, mapping, printer):
    """Refuse a sliced file that prints with a toolhead its job did not map (#2230 P08/P12).

    A file with no tool command prints with the first toolhead. Only for the U1, whose real Orca
    output is proven in CI to select every head with a bare ``T<n>`` line.
    """
    if printer.key != 'snapmaker.u1':
        return
    from ..gcode.verify import _gcode_tools
    wanted = {int(tool) for tool in mapping}
    printed = _gcode_tools(text) or {0}
    if printed - wanted:
        def heads(tools):
            return ', '.join(f'T{tool} (toolhead {tool + 1})' for tool in sorted(tools))
        raise SliceFailure(f'the sliced file prints with {heads(printed)}, but this job is for {heads(wanted)}; '
                           'the file is not used', kind='guard')


def require_tool_filaments(printer, state, tools):
    """Refuse, before any export or slicer run, a job whose toolhead has no filament recorded.

    ``tools`` are the job's 0-based toolheads. Each one prints from its own position's record, so
    that record must name a material; the printer-wide active spool never stands in for it, except
    where the pick itself was offered from it (``configured_slots``: a printer with no toolhead map
    at all offers its one spool as position 1).
    """
    from ..jobs.filament import configured_slots, position_limit
    slots = configured_slots(state, printer)
    limit = position_limit(printer)
    missing = []
    for tool in tools or ():
        if not 0 <= tool < limit:
            raise ValueError(f'filament slot must be an integer from 1 through {limit}')
        record = slots.get(str(tool + 1)) if isinstance(slots, dict) else None
        material = record.get('material') if isinstance(record, dict) else None
        if not isinstance(material, str) or not material.strip():
            missing.append(tool + 1)
    if not missing:
        return
    from .slice_refusal import SliceRefusal
    heads = ', '.join(str(head) for head in missing)
    noun = 'toolhead' if len(missing) == 1 else 'toolheads'
    raise SliceRefusal(
        f'{printer.label} {noun} {heads} has no filament material recorded; nothing sliced',
        plain=(f'The {printer.label} has no filament recorded for {noun} {heads}, '
               'so I stopped before slicing.'),
        next_step=(f'Record the spool loaded on {noun} {heads} (its material and color), '
                   'or pick another toolhead, then prepare the model again.'))


def _clone_copies(input_path, folder, copies, state, printer):
    """Write ``copies`` of the input's triangles on an explicit grid: (clones file, geometry record).

    Clone placement must be explicit: slicer auto-arrange can overlap clones on transformed STL
    input, producing a self-conflicting G-code path.
    """
    points = _unique_points(source_triangles(input_path))
    if not points:
        raise RuntimeError(f'cannot arrange {copies} copies: transformed geometry is empty')
    bounds = [(min(p[a] for p in points), max(p[a] for p in points)) for a in range(3)]
    width, depth = bounds[0][1] - bounds[0][0], bounds[1][1] - bounds[1][0]
    bed_x, bed_y = state.get('bed_mm', BED)
    count = int(copies)
    cols = max(1, int((float(bed_x) + 10) // (width + 10)))
    rows = (count + cols - 1) // cols
    if rows * (depth + 10) > float(bed_y) + 10:
        raise SliceFailure(f'{count} copies of {width:g}x{depth:g} mm do not fit the printer bed',
                           kind='layout')
    shifts = []
    for index in range(count):
        col, row = index % cols, index // cols
        shifts.append((col * (width + 10), row * (depth + 10)))
    clones = folder / 'clones.stl'
    triangles = source_triangles(input_path)
    duplicated = _shifted_copies(triangles, shifts)
    return clones, _place_triangles(duplicated, clones, bed=printer.build_volume().bed_mm)


def _tuned_nozzle_sizes(printer):
    """The nozzle sizes this printer can be sliced with: its model's supported sizes that have a tuned profile."""
    from .nozzle import get_tuned_nozzle_profile
    supported = getattr(printer.model, 'supported_nozzle_sizes', (NOZZLE_MM,))
    return tuple(float(size) for size in supported if get_tuned_nozzle_profile(size) is not None)


def _refuse_untuned_nozzles(printer, heads, template_nozzle_dia):
    """Refuse a slice when an installed nozzle has no tuned profile on this printer (P09, #2230).

    ``heads`` is ``[(toolhead index, diameter_mm)]`` for every installed nozzle. The refusal names
    each head whose size is not tuned, that size and the sizes that are; no profile is derived for
    an untuned size. A printer with one nozzle keeps its one-line message.
    """
    tuned = _tuned_nozzle_sizes(printer)
    bad = [(int(index), float(size)) for index, size in heads
           if not any(abs(float(size) - known) < 1e-9 for known in tuned)]
    if not bad:
        return
    from .slice_refusal import untuned_nozzle
    tool_based = bool(getattr(printer, 'tool_based', False))
    if tool_based:
        named = '; '.join(f'no tuned profile exists for {size:g} mm on toolhead {index + 1} (T{index})'
                          for index, size in bad)
        message = (f'{named} of printer {printer.label!r}; tuned sizes: '
                   f"{', '.join(f'{size:g} mm' for size in tuned) or 'none'}")
    else:
        message = (f'Orca templates are tuned for a {template_nozzle_dia:g} mm nozzle; '
                   f'no tuned profile exists for {bad[0][1]:g} mm on printer {printer.label!r}')
    raise untuned_nozzle(message, printer_label=printer.label, heads=bad, supported=tuned,
                         tool_based=tool_based)


def _installed_nozzles(state, printer, view, nozzle_dia):
    """``[(toolhead index, diameter_mm)]`` for every nozzle fitted: each head's on a tool-based printer."""
    if not getattr(printer, 'tool_based', False):
        return [(0, nozzle_dia)]
    from . import hardware
    return [(head['index'], head['nozzle_diameter_mm']) for head in hardware.resolve_toolheads(
        view, state, model=getattr(printer, 'model', None), fallback_diameter=nozzle_dia)]


def _toolhead_filament(record, fetch_filament):
    """The Spoolman filament of the spool on one toolhead, or None.

    None when the record names no spool, Spoolman does not answer (it is advisory) or the filament on
    file is another material: the toolhead's own record then decides, never another toolhead's spool.
    """
    spool_id = record.get('spoolman_id')
    if isinstance(spool_id, bool) or not isinstance(spool_id, int) or spool_id <= 0:
        return None
    from .printer_state import same_material
    try:
        filament = fetch_filament(spool_id)
    except Exception as exc:  # advisory, like every other Spoolman read of a slice
        logger.debug('Spoolman filament for spool %s unavailable (%s)', spool_id, exc)
        return None
    if not filament or not same_material(filament.get('material'), record.get('material')):
        return None
    return filament


def _toolhead_density(position, record, filament):
    """The filament density (g/cm3) one toolhead is sliced with: its own spool's, never another head's.

    The slot record's density, else its own Spoolman filament's, else the 1.24 every other density
    read falls back to. A recorded density that is not a positive number is refused; a bad one on the
    advisory Spoolman filament is logged and passed over.
    """
    def positive(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if not isinstance(value, bool) and math.isfinite(number) and number > 0 else None

    recorded = record.get('density')
    if recorded is not None:
        density = positive(recorded)
        if density is None:
            from .slice_refusal import SliceRefusal
            raise SliceRefusal(
                f'toolhead {position} has an unreadable filament density recorded ({recorded!r}); nothing sliced',
                plain=(f'The filament density recorded for toolhead {position} ({recorded!r}) is not a positive '
                       'number, so I stopped before slicing.'),
                next_step=f'Record the spool on toolhead {position} again with `/spool`, then prepare the model again.')
        return density
    on_file = (filament or {}).get('density')
    if on_file is not None:
        density = positive(on_file)
        if density is not None:
            return density
        logger.warning('ignoring the Spoolman density %r of the spool on toolhead %s; using 1.24 g/cm3',
                       on_file, position)
    return 1.24


def _recorded_nozzle_or_refuse(state, printer, view=None, printer_id=None):
    """The installed nozzle diameter (mm) for a slice (see :func:`_resolve_slice_nozzle_diameter`)."""
    diameter, _source = _resolve_slice_nozzle_diameter(state, printer, view=view, printer_id=printer_id)
    return diameter


def _geometry_export_cache_dir(source: Path):
    """Per-job cache folder for exported geometry shared across preview variants (#2166)."""
    from . import intake_resources
    job_dir = intake_resources.job_folder(source)
    if job_dir is None:
        source_resolved = source.resolve()
        for parent in source_resolved.parents:
            if parent.name == 'source' and ((parent.parent / 'JOB.json').is_file()
                                            or (parent.parent / 'sliced').is_dir()):
                job_dir = parent.parent
                break
    return (job_dir / '.geometry_cache') if job_dir is not None else None


def _geometry_export_key(payload) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _load_cached_geometry(cache_dir: Path | None, key: str, input_path: Path):
    if cache_dir is None:
        return None
    entry_dir = cache_dir / key
    meta_path = entry_dir / 'meta.json'
    try:
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        if meta.get('schema') != 1 or meta.get('key') != key or meta.get('filename') != input_path.name:
            return None
        cached_file = entry_dir / input_path.name
        if not cached_file.is_file() or digest(cached_file) != meta.get('file_sha256'):
            return None
        input_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix='.geometry-', suffix=input_path.suffix, dir=input_path.parent)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.unlink(missing_ok=True)
            # A copy, never a hard link: the slice rewrites its geometry file in place
            # (normalize_3mf_core_namespace), and a shared inode would let one variant's
            # rewrite reach the cache entry and the other variant's working file.
            shutil.copyfile(cached_file, tmp_path)
            os.replace(tmp_path, input_path)
        finally:
            tmp_path.unlink(missing_ok=True)
        return meta.get('mapping'), dict(meta['geometry'])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.debug('geometry export cache miss (%s): %s', key[:12], exc)
        return None


def _save_cached_geometry(cache_dir: Path | None, key: str, input_path: Path, mapping, geometry) -> None:
    if cache_dir is None or not input_path.is_file():
        return
    entry_dir = cache_dir / key
    try:
        entry_dir.mkdir(parents=True, exist_ok=True)
        file_sha = digest(input_path)
        cached_file = entry_dir / input_path.name
        fd, tmp_file_name = tempfile.mkstemp(prefix='.geom-', suffix=input_path.suffix, dir=entry_dir)
        os.close(fd)
        tmp_file = Path(tmp_file_name)
        try:
            tmp_file.unlink(missing_ok=True)
            shutil.copyfile(input_path, tmp_file)  # a copy, for the reason given above
            os.replace(tmp_file, cached_file)
        finally:
            tmp_file.unlink(missing_ok=True)
        meta = {
            'schema': 1,
            'key': key,
            'filename': input_path.name,
            'file_sha256': file_sha,
            'mapping': mapping,
            'geometry': geometry,
        }
        data = json.dumps(meta, sort_keys=True, separators=(',', ':'))
        fd, tmp_meta_name = tempfile.mkstemp(prefix='.meta-', suffix='.json', dir=entry_dir)
        tmp_meta = Path(tmp_meta_name)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(data)
            os.replace(tmp_meta, entry_dir / 'meta.json')
        finally:
            tmp_meta.unlink(missing_ok=True)
    except (OSError, TypeError, ValueError) as exc:
        logger.debug('could not save geometry export cache (%s): %s', key[:12], exc)


@painted_geometry.decode_scoped
@source_colors.inventory_scope()
def export_per_part_for_slice(source, folder, state, color_decisions, *, item_shifts=None,
                              object_ids=None, scale=None, fit_by_object=None, rotation=None,
                              adapter=None, towerless=False, preserve_layout=False, printer_id=None):
    """Export one per-part 3MF package ahead of Orca slicing (#2170)."""
    started = time.monotonic()
    source, folder = Path(source), Path(folder)
    if scale is not None:
        scale = float(scale)
        if not scale > 0:
            raise ValueError('scale must be greater than 0')
    rotation = _check_rotation(rotation)
    if rotation is not None and (preserve_layout or item_shifts or fit_by_object is not None):
        raise ValueError('rotation is only supported for whole-model slicing')
    printer = adapter or printers.current()
    if printer_id:
        try:
            printer_view = settings.view_for(printer_id)
        except settings.SettingsError:
            printer_view = getattr(printer, 'config', None) or {}
    elif adapter is not None and isinstance(getattr(adapter, 'config', None), dict):
        printer_view = adapter.config
    else:
        printer_view = getattr(printer, 'config', None) or {}
    _geometry_kw = {'printer_id': printer_id, 'adapter': adapter} if printer_id else {'adapter': printer}
    from . import hardware
    nozzle_dia, nozzle_dia_source = _resolve_slice_nozzle_diameter(
        state, printer, view=printer_view, printer_id=printer_id,
        tools=hardware.job_tool_indexes(color_decisions) if getattr(printer, 'tool_based', False) else None)
    from .color_geometry import effective_tower_mm
    from .printer_geometry import resolve_printer_geometry
    from .slice_route import export_per_part
    from .source_colors import inventory
    from ..jobs.filament import resolve_filament_selection

    templates = printer.templates_dir() if adapter is not None else TEMPLATES
    machine = json.loads((templates / 'machine.json').read_text())
    template_nozzle_dia = float(machine.get('nozzle_diameter', [NOZZLE_MM])[0]
                                if isinstance(machine.get('nozzle_diameter'), list)
                                else machine.get('nozzle_diameter', NOZZLE_MM))
    # Every installed nozzle, before any geometry is exported (P09, #2230).
    _refuse_untuned_nozzles(printer, _installed_nozzles(state, printer, printer_view, nozzle_dia),
                            template_nozzle_dia)
    tower_mm = effective_tower_mm(nozzle_dia)
    manifest = inventory(source)
    multi_tool = bool(getattr(printer, 'tool_based', False))
    if multi_tool:
        require_tool_filaments(printer, state, hardware.job_tool_indexes(color_decisions))
    validated = _validate_slice_decisions(
        manifest, color_decisions, state,
        lambda record, selection: resolve_filament_selection(record, selection, adapter=printer),
        object_ids=object_ids)
    if getattr(printer, 'has_native_screen', False):
        from . import purge
        purge_plan = purge.resolve(state=state, adapter=printer, live=True)
        if purge_plan.refusal and not towerless:
            raise RuntimeError(purge_plan.refusal)
        tower_mm = purge.tower_mm(nozzle_dia, purge_plan)
    if towerless:
        tower_mm = 0.0
    route_slicer = ('flash_studio' if printer.config.get('slicer', {}).get('flash_studio_path')
                    else slicer_choice(printer))
    job_geometry = resolve_printer_geometry(**_geometry_kw)
    folder.mkdir(parents=True, exist_ok=True)
    input_path = folder / 'geometry.3mf'
    mapping, geometry = export_per_part(
        source, input_path, validated, item_shifts=item_shifts,
        object_ids=object_ids, scale=scale, fit_by_object=fit_by_object,
        identity_tools=multi_tool, tower_mm=tower_mm, slicer=route_slicer,
        printer_geometry=job_geometry, preserve_layout=preserve_layout,
        **({'rotation': rotation} if rotation is not None else {}))
    if towerless and len(set((mapping or {}).values())) > 1:
        raise RuntimeError('a slice fit without a prime tower changes tools; refit it with a tower')
    return {
        'input_path': input_path,
        'mapping': mapping,
        'geometry': geometry,
        'export_s': time.monotonic() - started,
    }


_orig_export_per_part_for_slice = export_per_part_for_slice


# Both scopes wrap every slice, preexported or not: inventory, the export's
# parse and per-part paint and the governing-rule scan share one decompression,
# one block index and one inventory per slice (#1155, #2170). Scopes nest, so
# a caller's outer scope (slice_job) still owns the caches.
@painted_geometry.decode_scoped
@source_colors.inventory_scope()
def slice_model(source, folder, state, brim=None, first_layer=False, color_decisions=None, preserve_layout=False, filament_slot=None, item_shifts=None, fit_by_object=None, copies=None, scale=None, rotation=None, supports=None, object_ids=None, adapter=None, brim_policy=None, edits=None, towerless=False, printer_id=None, preexported=None):
    _slice_started = time.monotonic()
    _gate_waited = slicer_gate.waited_s()
    _slicer_runs = []  # elapsed seconds of each slicer subprocess, for the provenance timing split (#952)
    source, folder = Path(source), Path(folder)
    # An explicit adapter (a job prepared for another model) brings its own templates; the default keeps TEMPLATES.
    printer = adapter or printers.current()
    if printer_id:
        try:
            printer_view = settings.view_for(printer_id)
        except settings.SettingsError:
            printer_view = getattr(printer, 'config', None) or {}
    elif adapter is not None and isinstance(getattr(adapter, 'config', None), dict):
        printer_view = adapter.config
    else:
        printer_view = getattr(printer, 'config', None) or {}
    templates = printer.templates_dir() if adapter is not None else TEMPLATES
    # The export geometry is the job's own printer's: a roster entry of the default
    # printer's model passes no adapter (it keeps TEMPLATES) but may carry its own
    # bed_mm / max_print_height_mm, so its id names the geometry to resolve.
    _geometry_kw = {'printer_id': printer_id, 'adapter': adapter} if printer_id else {'adapter': printer}
    if getattr(printer, 'tool_based', False):
        from . import hardware
        if color_decisions:
            if filament_slot is not None and hardware.job_tool_indexes(color_decisions) != [filament_slot - 1]:
                raise ValueError(f'the job picks another toolhead than the requested toolhead {filament_slot}')
        else:
            # What the printer carries is asked first: a record with no nozzle has its own refusal.
            _resolve_slice_nozzle_diameter(state, printer, view=printer_view, printer_id=printer_id)
            color_decisions = implied_tool_decisions(source, state, printer, filament_slot)
        if color_decisions:
            filament_slot = None  # the decisions carry the toolhead from here
    if scale is not None:
        scale = float(scale)
        if not scale > 0:
            raise ValueError('scale must be greater than 0')
    rotation = _check_rotation(rotation)
    # Chat edit plans (#903) also carry process-level edit settings and an
    # optional mirror; the mirror is checked with the rotation refusals below.
    mirror = _check_mirror((edits or {}).get('mirror')) if edits else None
    # A single-colour decision on a multi_tool printer names one toolhead and
    # slices through the identity-tool export below, so it shares the per-part
    # path's limits: no whole-model rotation, per-object fits allowed. The
    # export is a 3MF channel; a non-3MF source carries no tool assignment
    # and keeps the plain path below.
    identity_single = bool(color_decisions and color_decisions.get('mode') == 'single_color'
                           and getattr(printer, 'tool_based', False)
                           and source.suffix.lower() == '.3mf')
    # An STL carries no tool assignment of its own, and the plain path below hands it to the
    # slicer as it is, which prints it with the first toolhead and the printer-wide spool
    # whatever was picked. A toolhead pick for an STL is honored instead: the STL is turned,
    # sized and copied as asked, wrapped as a one-object 3MF and exported onto the picked
    # toolhead through the same identity export (#2230 P08/P12).
    identity_stl = bool(color_decisions and color_decisions.get('mode') == 'single_color'
                        and getattr(printer, 'tool_based', False)
                        and source.suffix.lower() == '.stl'
                        and not (preserve_layout or item_shifts or fit_by_object is not None))
    # A job whose picks reach the slicer as toolheads (the identity mapping below).
    tool_job = bool(color_decisions and getattr(printer, 'tool_based', False)
                    and (color_decisions.get('mode') == 'per_part' or identity_single or identity_stl))
    if (color_decisions and color_decisions.get('mode') == 'single_color'
            and getattr(printer, 'tool_based', False) and source.suffix.lower() == '.stl' and not identity_stl):
        # A placed or per-object layout is a 3MF plate's; an STL has neither, and slicing it the
        # plain way would drop the toolhead pick without a word.
        raise ValueError('a toolhead pick for an STL cannot be combined with a preserved layout, '
                         'item shifts or per-object fits')
    # A single-color decision that chose pauses at the height color changes
    # (#870) slices through the geometry export too: the export writes the
    # changes as pauses on the one tool, where the plain STL path would drop
    # them without a word.
    pause_single = bool(color_decisions and color_decisions.get('mode') == 'single_color'
                        and color_decisions.get('height_colors') == 'pause'
                        and source.suffix.lower() == '.3mf')
    if rotation is not None and identity_single and not (preserve_layout or item_shifts):
        # The identity export carries per-object fits only; a whole-model rotation would not reach
        # the per-toolhead geometry, so refuse with the real reason (2.2.5 review).
        raise ValueError('rotation is not supported when a single-color pick slices a 3MF on a multi-tool '
                         "printer's toolhead")
    if rotation is not None and (preserve_layout or item_shifts or identity_single or pause_single or
                                 fit_by_object is not None):
        # A per-part (multicolor) job may turn as one whole assembly: the
        # rebuilt export rotates every part together and keeps their
        # relative positions. Per-object placements cannot also turn it.
        raise ValueError('rotation is only supported for whole-model slicing')
    if mirror is not None and (preserve_layout or item_shifts or identity_single or pause_single or
                               (color_decisions and color_decisions.get('mode') == 'per_part')):
        # The per-part export has no mirror channel; mirroring there would
        # mean flattening the model and dropping its per-part color
        # assignments, so refuse with the reason (#903).
        raise ValueError('mirror is only supported for whole-model single-color slicing')
    if fit_by_object is not None and not (color_decisions and color_decisions.get('mode') == 'per_part') \
            and not identity_single and not pause_single:
        raise ValueError('fit_by_object is only supported for per-part color decisions')
    folder.mkdir(parents=True, exist_ok=True)
    machine, filament = [json.loads((templates / f'{name}.json').read_text()) for name in ('machine', 'filament')]
    # The destination process template, read once: `process` becomes the job's process, and
    # destination_process stays the untouched template (brim mode, protected-setting baseline,
    # conversion provenance target).
    _process_text = (templates / 'process.json').read_text()
    process, destination_process = json.loads(_process_text), json.loads(_process_text)
    template_nozzle_dia = float(machine.get('nozzle_diameter', [NOZZLE_MM])[0] if isinstance(machine.get('nozzle_diameter'), list) else machine.get('nozzle_diameter', NOZZLE_MM))
    from . import hardware
    # The job's own toolheads name the nozzle the process profile is built for (#2230 P05/P16):
    # layer heights, line widths, the vendor profile and the tower width below all follow it.
    nozzle_dia, nozzle_dia_source = _resolve_slice_nozzle_diameter(
        state, printer, view=printer_view, printer_id=printer_id,
        tools=hardware.job_tool_indexes(color_decisions) if tool_job else None)
    if not isinstance(state.get('spool'), dict):
        # A record with no active-spool section reads as the empty spool a fresh or unassigned record
        # has. A job that maps its toolheads or slots takes its spool from them; any other job still
        # stops on the missing-material refusal below instead of a KeyError.
        state = {**state, 'spool': {}}
    # The printer's own speeds, accelerations and retraction for this nozzle, where its templates carry them.
    from . import orca_motion
    machine, process, motion_source = orca_motion.apply(machine, process, templates, nozzle_dia)
    destination_process = {**process}
    if motion_source:
        print(f"PRINTER MOTION: speeds, accelerations and retraction from OrcaSlicer's {motion_source}", flush=True)
    from .nozzle import get_tuned_nozzle_profile
    tuned_profile = get_tuned_nozzle_profile(nozzle_dia)
    # Every installed nozzle, before any geometry is exported (P09, #2230): a head whose size has no
    # tuned profile is refused by name, whether or not this job uses it.
    _refuse_untuned_nozzles(printer, _installed_nozzles(state, printer, printer_view, nozzle_dia),
                            template_nozzle_dia)
    # One prime-tower width for geometry placement and the process profile
    # below (P2-2, P2-34): the configured size, raised to the fitted
    # nozzle's tuned width when that is larger.
    from .color_geometry import effective_tower_mm
    tower_mm = effective_tower_mm(nozzle_dia)
    # The source's slicer project, parsed once for the whole slice (author settings, identity,
    # embedded preset) and handed to every consumer below.
    project = author_settings.read_project(source)
    author = {}
    geometry = {'policy': 'original STL unchanged', 'source_sha256': digest(source)}
    from .source_colors import inventory
    from ..jobs.filament import resolve_filament_selection
    _inventory_started = time.monotonic()
    manifest = inventory(source) if color_decisions else None
    _inventory_s = time.monotonic() - _inventory_started
    if tool_job:
        # Each picked toolhead prints from its own record (#2230 P04): a pick with no filament
        # recorded is refused here, before the export and the slicer, with what to do about it.
        require_tool_filaments(printer, state, hardware.job_tool_indexes(color_decisions))
        if not state.get('filament_slots'):
            # The one spool of a printer with no toolhead map, offered and picked as position 1.
            from ..jobs.filament import configured_slots
            state = {**state, 'filament_slots': configured_slots(state, printer)}
    color_decisions = (
        _validate_slice_decisions(
            manifest, color_decisions, state,
            # The job's own printer bounds and resolves its picks, never the default printer.
            lambda record, selection: resolve_filament_selection(record, selection, adapter=printer),
            object_ids=object_ids,
        )
        if color_decisions else None
    )
    mapping = None
    mapped_profile = False
    purge_mode = None
    # A ZMod printer that purges into its own chute needs no prime tower (#832): decide once,
    # before the geometry reserves room for one, and refuse a plan that cannot be sliced.
    purge_plan = None
    if (getattr(printer, 'has_native_screen', False) and color_decisions
            and color_decisions.get('mode') == 'per_part'):
        from . import purge
        purge_plan = purge.resolve(state=state, adapter=printer, live=True)
        # A refusal is about how color changes purge. A slice measured towerless
        # never changes tools (checked after the export below), so nothing purges
        # and the refusal does not apply to it (#1680).
        if purge_plan.refusal and not towerless:
            raise RuntimeError(purge_plan.refusal)
        tower_mm = purge.tower_mm(nozzle_dia, purge_plan)
    if towerless:
        # The caller measured this slice as one that never changes tools (a
        # one-slot painted plate, #1648) and fit it to the bed with no tower.
        tower_mm = 0.0
    # A multi_tool printer slices per-part colours as true multi-extruder
    # output: tools are toolheads (identity mapping), the model's templates
    # already describe every extruder, and no native IFS finalize applies (#346).
    # A single-colour decision naming one toolhead takes the same identity
    # path with every part on that toolhead: the pick becomes the geometry's
    # tool and that toolhead's own filament profile, never T0 (P1-73, P1-117).
    shared_tool = bool(getattr(printer, 'shared_tool', False))
    multi_tool = tool_job
    _geometry_started = time.monotonic()
    from . import intake_resources
    _export_cache_dir = _geometry_export_cache_dir(source)
    _source_sha = digest(source) if _export_cache_dir is not None else None
    _code_fp = intake_resources.code_fingerprint() if _export_cache_dir is not None else None
    if color_decisions and color_decisions.get('mode') == 'per_part':
        if preexported is not None:
            # Exported ahead of this slice by export_per_part_for_slice (#2170).
            input_path = Path(preexported['input_path'])
            mapping = preexported['mapping']
            geometry = preexported['geometry']
        else:
            # Two routes (#1279, slice_route): a job that keeps the source project
            # and only renumbers its filaments slices the source package remapped
            # by package_remap.remap_package; every other per-part job slices the
            # package export_color_geometry rebuilds. geometry['slice_route'] names
            # the route taken and why.
            from .slice_route import export_per_part
            input_path = folder / 'geometry.3mf'
            # The remap route is verified with OrcaSlicer only: a configured Flash
            # Studio or a Bambu Studio primary keeps the rebuild.
            route_slicer = ('flash_studio' if printer.config.get('slicer', {}).get('flash_studio_path')
                            else slicer_choice(printer))
            from .printer_geometry import resolve_printer_geometry
            job_geometry = resolve_printer_geometry(**_geometry_kw)
            cache_key = (_geometry_export_key({
                'schema': 1, 'code': _code_fp, 'branch': 'per_part', 'source_sha256': _source_sha,
                'color_decisions': color_decisions, 'item_shifts': item_shifts, 'object_ids': object_ids,
                'scale': scale, 'rotation': rotation, 'fit_by_object': fit_by_object, 'identity_tools': multi_tool,
                'tower_mm': tower_mm, 'slicer': route_slicer, 'printer_geometry': job_geometry,
                'preserve_layout': preserve_layout, 'filename': input_path.name,
            }) if _export_cache_dir is not None else None)
            cached = _load_cached_geometry(_export_cache_dir, cache_key, input_path) if cache_key else None
            if cached is not None:
                mapping, geometry = cached
            else:
                mapping, geometry = export_per_part(source, input_path, color_decisions, item_shifts=item_shifts,
                                                    object_ids=object_ids, scale=scale, fit_by_object=fit_by_object,
                                                    identity_tools=multi_tool, tower_mm=tower_mm, slicer=route_slicer,
                                                    printer_geometry=job_geometry, preserve_layout=preserve_layout,
                                                    **({'rotation': rotation} if rotation is not None else {}))
                if cache_key:
                    _save_cached_geometry(_export_cache_dir, cache_key, input_path, mapping, geometry)
        if towerless and len(set((mapping or {}).values())) > 1:
            raise RuntimeError('a slice fit without a prime tower changes tools; refit it with a tower')
        author = project['author']
    elif identity_single:
        # Expand the one pick to a per-part view in memory (the persisted
        # decision stays single_color) and export every part onto the picked
        # toolhead; the per-toolhead profile assembly below does the rest.
        from .color_geometry import export_color_geometry
        from .printer_geometry import resolve_printer_geometry
        from ..jobs.slice import _per_part_view
        input_path = folder / 'geometry.3mf'
        job_geometry = resolve_printer_geometry(**_geometry_kw)
        layer_mode = 'pause' if pause_single else None
        cache_key = (_geometry_export_key({
            'schema': 1, 'code': _code_fp, 'branch': 'identity_single', 'source_sha256': _source_sha,
            'color_decisions': color_decisions, 'item_shifts': item_shifts, 'object_ids': object_ids,
            'scale': scale, 'fit_by_object': fit_by_object, 'tower_mm': tower_mm,
            'printer_geometry': job_geometry, 'preserve_layout': preserve_layout,
            'layer_mode': layer_mode, 'filename': input_path.name,
        }) if _export_cache_dir is not None else None)
        cached = _load_cached_geometry(_export_cache_dir, cache_key, input_path) if cache_key else None
        if cached is not None:
            mapping, geometry = cached
        else:
            mapping, geometry = export_color_geometry(source, input_path,
                                                      _per_part_view(inventory(source), color_decisions),
                                                      item_shifts=item_shifts, object_ids=object_ids,
                                                      scale=scale, fit_by_object=fit_by_object,
                                                      identity_tools=True, tower_mm=tower_mm,
                                                      printer_geometry=job_geometry,
                                                      preserve_layout=preserve_layout,
                                                      layer_mode=layer_mode)
            if cache_key:
                _save_cached_geometry(_export_cache_dir, cache_key, input_path, mapping, geometry)
        author = project['author']
    elif identity_stl:
        # The STL first becomes the geometry the plain path would have sliced (turned, mirrored
        # and sized by place_stl, copies on an explicit grid), then a one-object 3MF the identity
        # export can put on the picked toolhead. The export centers it on the job printer's bed.
        from .color_geometry import export_color_geometry
        from .geometry_layout import write_geometry_only_3mf
        from .printer_geometry import resolve_printer_geometry
        from ..jobs.slice import _per_part_view
        placed = source
        if rotation is not None or mirror is not None or scale is not None:
            placed = folder / 'geometry.stl'
            geometry.update(place_stl(source, placed, scale=scale or 1.0, rotation=rotation,
                                      bed=printer.build_volume().bed_mm, mirror=mirror))
        if copies and int(copies) > 1:
            placed, _clone_record = _clone_copies(placed, folder, copies, state, printer)
            geometry.update(_clone_record)
            copies = None
        wrapped = folder / 'tool_source.3mf'
        write_geometry_only_3mf([{'name': source.stem, 'triangles': read_stl_triangles(placed)}], wrapped,
                                record_tables=True)
        wrapped_manifest = inventory(wrapped)
        input_path = folder / 'geometry.3mf'
        mapping, exported = export_color_geometry(
            wrapped, input_path,
            _per_part_view(wrapped_manifest, {**color_decisions,
                                              'source_sha256': wrapped_manifest['source_sha256']}),
            identity_tools=True, tower_mm=0.0,  # one toolhead never purges: a full-bed part keeps the whole bed
            printer_geometry=resolve_printer_geometry(**_geometry_kw))
        # The record keeps the job's source as its source; the wrapped copy is named beside it.
        geometry = {**geometry, **exported, 'source_sha256': digest(source),
                    'tool_source': {'policy': 'STL wrapped as a one-object 3MF so the picked toolhead '
                                              'reaches the slicer',
                                    'wrapped_sha256': exported.get('source_sha256')}}
        # The transform is in the wrapped vertices: nothing is left for the slicer to apply.
        scale = rotation = None
    elif pause_single:
        # One extruder, manual swaps: every part on the picked slot, and the
        # height color changes written as pauses at their heights (#870).
        from .color_geometry import export_color_geometry
        from .printer_geometry import resolve_printer_geometry
        from ..jobs.slice import _per_part_view
        input_path = folder / 'geometry.3mf'
        job_geometry = resolve_printer_geometry(**_geometry_kw)
        cache_key = (_geometry_export_key({
            'schema': 1, 'code': _code_fp, 'branch': 'pause_single', 'source_sha256': _source_sha,
            'color_decisions': color_decisions, 'item_shifts': item_shifts, 'object_ids': object_ids,
            'scale': scale, 'fit_by_object': fit_by_object, 'tower_mm': tower_mm,
            'printer_geometry': job_geometry, 'preserve_layout': preserve_layout,
            'layer_mode': 'pause', 'filename': input_path.name,
        }) if _export_cache_dir is not None else None)
        cached = _load_cached_geometry(_export_cache_dir, cache_key, input_path) if cache_key else None
        if cached is not None:
            mapping, geometry = cached
        else:
            mapping, geometry = export_color_geometry(source, input_path,
                                                      _per_part_view(inventory(source), color_decisions),
                                                      item_shifts=item_shifts, object_ids=object_ids,
                                                      scale=scale, fit_by_object=fit_by_object,
                                                      identity_tools=False, tower_mm=tower_mm,
                                                      printer_geometry=job_geometry,
                                                      preserve_layout=preserve_layout,
                                                      layer_mode='pause')
            if cache_key:
                _save_cached_geometry(_export_cache_dir, cache_key, input_path, mapping, geometry)
        author = project['author']
    elif source.suffix.lower() == '.3mf' and not preserve_layout:
        author = project['author']
        input_path = folder / ('geometry.3mf' if has_cutters(source) or has_part_settings(source)
                               else 'geometry.stl')
        bed_mm = printer.build_volume().bed_mm
        cache_key = (_geometry_export_key({
            'schema': 1, 'code': _code_fp, 'branch': 'single_3mf', 'source_sha256': _source_sha,
            'scale': scale or 1.0, 'rotation': rotation, 'bed': bed_mm, 'mirror': mirror,
            'filename': input_path.name,
        }) if _export_cache_dir is not None else None)
        cached = _load_cached_geometry(_export_cache_dir, cache_key, input_path) if cache_key else None
        if cached is not None:
            _cached_mapping, cached_geom = cached
            geometry.update(cached_geom)
        else:
            geometry.update(export_geometry(source, input_path, scale=scale or 1.0, rotation=rotation,
                                            bed=bed_mm, mirror=mirror))
            if scale is not None:
                geometry['scale_policy'] = 'uniform scale applied to transformed source vertices before bed centering'
            if cache_key:
                _save_cached_geometry(_export_cache_dir, cache_key, input_path, None, geometry)
    elif rotation is not None or mirror is not None or (source.suffix.lower() == '.stl' and scale is not None):
        # Direct STL with an operator-selected orientation or scale: transform vertices
        # before slicing so every slicer receives identical resolved geometry.
        input_path = folder / 'geometry.stl'
        geometry.update(place_stl(source, input_path, scale=scale or 1.0, rotation=rotation,
                                  bed=printer.build_volume().bed_mm, mirror=mirror))
    else:
        if source.suffix.lower() == '.3mf':
            author = project['author']
        input_path = source
        geometry = {'policy': 'derived plate; documented translation preserved; no arrange', 'source_sha256': digest(source)}
    _geometry_s = time.monotonic() - _geometry_started
    if (color_decisions and color_decisions.get('mode') == 'single_color' and not pause_single
            and source.suffix.lower() == '.3mf'):
        # A one-color job on a height-color source drops the changes; the
        # slice record names them instead of letting them vanish (#870).
        from . import layer_gcode
        changes = layer_gcode.tool_changes(layer_gcode.read(source))
        if changes:
            heights = ', '.join(f"{row['top_z']:g} mm" if row['top_z'] is not None else 'an unnamed height'
                                for row in changes)
            geometry['height_color_changes'] = (
                f"dropped: {len(changes)} height-based color change(s) at {heights}; "
                'this job prints in one color')
    if brim_policy is not None:
        geometry['fit_brim_policy'] = json.dumps(brim_policy, sort_keys=True)
    # Preserve author structural intent, not P1S motion/material calibration: the kept keys, enum-checked
    # against what Orca accepts, plus any speed the designer lowered below the template's (#868).
    # Gap fill falls back to 'everywhere' below, never to the templates' 'none' (not an Orca value).
    carried, author_notes = author_settings.carry(author, {**process, compat_registry.get_rule('gap-fill-default').parameters['key']: compat_registry.get_rule('gap-fill-default').parameters['default']}, PROCESS_KEYS)
    process.update(carried)
    # Who set each process value that differs from the destination template, recorded where it is
    # set (last writer wins), for the conversion provenance's selected_reason (#1110).
    selected_by = {key: 'designer' if author.get(key) == value else 'compatibility_fallback'
                   for key, value in carried.items()}

    def _selected(reason, keys):
        selected_by.update(dict.fromkeys(keys, reason))
    if 'wall_sequence' in carried:
        process.pop('wall_infill_order', None)  # the template's legacy spelling would override the author's order
    # The active printer template, not imported project settings, defines the
    # brim mode; an explicit operator width may still control its extent.
    process['brim_type'] = destination_process['brim_type']
    # The configured build plate (#1788): name Orca's bed type so the G-code, the start macro and the
    # bed temperature key agree with the plate on the printer. Unset leaves the template's bed type alone,
    # and a vendor profile that pins its own plate (Bambu Lab) keeps it.
    from . import hardware
    from .build_plate import orca_bed_type
    _plate, _plate_source = hardware.resolve_build_plate(printer_view, state)
    _bed = None if printer.vendor_material_profiles else orca_bed_type(_plate)
    if _bed is not None:
        process['curr_bed_type'] = _bed[0]
        _selected('operator', ['curr_bed_type'])
    # A bed size or height the operator set for this printer (#2232) narrows the machine template's
    # printable bounds to it. One larger than the model's own is never written here: the template
    # keeps the model's reach, and doctor reports the drift (settings.geometry_limit_problems).
    _explicit_hw = settings.explicit_hardware_keys(printer_view)
    _view_printer = (printer_view.get('printer') or {}) if isinstance(printer_view, dict) else {}
    _model = getattr(printer, 'model', None)
    for _key in ('bed_mm', 'max_print_height_mm'):
        if _explicit_hw is None or _key not in _explicit_hw or _view_printer.get(_key) is None:
            continue
        _over = settings.geometry_limit_problems({_key: _view_printer[_key]}, _model)
        if _over:
            print(f"SLICE HARDWARE: configured {_over[0]}; the slicer keeps the model's own", flush=True)
        elif _key == 'bed_mm':
            _bx, _by = float(_view_printer['bed_mm'][0]), float(_view_printer['bed_mm'][1])
            machine['printable_area'] = ['0x0', f'{_bx:g}x0', f'{_bx:g}x{_by:g}', f'0x{_by:g}']
        else:
            machine['printable_height'] = f"{float(_view_printer['max_print_height_mm']):g}"
    selected_by.pop('brim_type', None)
    process.update({'filter_out_gap_fill': '0', 'gap_fill_target': carried.get('gap_fill_target', compat_registry.get_rule('gap-fill-default').parameters['default']),
                    'enable_support': author.get('enable_support', '0'), 'brim_width': str(brim) if brim is not None else author.get('brim_width', '0')})
    _selected('job', ['filter_out_gap_fill'])
    if 'gap_fill_target' not in carried:
        _selected('compatibility_fallback', ['gap_fill_target'])
    _selected('designer' if 'enable_support' in author else 'job', ['enable_support'])
    _selected('operator' if brim is not None else 'designer' if 'brim_width' in author else 'job', ['brim_width'])
    if brim_policy is not None:
        process['brim_type'] = brim_policy.get('type', 'no_brim')
        process['brim_width'] = str(brim_policy.get('width_mm', 0))
        _selected('job', ['brim_type', 'brim_width'])
    _painted = compat_registry.get_rule('painted-supports-enable-generation').parameters
    if (supports is None and not first_layer and str(process[_painted['key']]) != _painted['on_value']
            and author_settings.painted_supports(source)):
        # Painted support enforcers do nothing while generation is off (ForgeBridge rule): turn it on,
        # unless the operator decided supports for this job.
        process['enable_support'] = '1'
        _selected('designer', ['enable_support'])
        author_notes.append('supports turned on: the model has painted support enforcers')
    if supports is not None:
        changed, notes = apply_supports_decision(process, supports, lambda: author_settings.painted_supports(source),
                                                 first_layer=first_layer)
        _selected('operator', ['enable_support', *changed])
        author_notes.extend(notes)
    if first_layer:
        process.update({'layer_height': '0.2', 'initial_layer_print_height': '0.2', 'wall_loops': '2',
                        'brim_width': '0', 'brim_type': 'no_brim', 'initial_layer_speed': '20',
                        'initial_layer_infill_speed': '20', 'enable_support': '0'})
        _selected('job', ['layer_height', 'initial_layer_print_height', 'wall_loops', 'brim_width', 'brim_type',
                          'initial_layer_speed', 'initial_layer_infill_speed', 'enable_support'])
    mesh = start_mesh_profile(state)
    machine['machine_start_gcode'] = printer.machine_start_gcode(machine['machine_start_gcode'], mesh)
    machine['machine_end_gcode'] = printer.machine_end_gcode(machine.get('machine_end_gcode', ''))
    machine['default_print_profile'] = process['name']
    nozzle_type, nozzle_type_source = hardware.resolve_nozzle_type(
        printer_view, state, model=getattr(printer, 'model', None))
    machine['nozzle_type'] = nozzle_type
    # Orca pairs nozzle_diameter entries with extruders: repeat the job's
    # diameter for every extruder the template declares (four on the Creator
    # models), applying per-toolhead overrides when configured (#2232).
    _template_nozzles = machine.get('nozzle_diameter')
    _extruder_count = len(_template_nozzles) if isinstance(_template_nozzles, list) and _template_nozzles else 1
    _toolheads = hardware.resolve_toolheads(
        printer_view, state, model=getattr(printer, 'model', None),
        fallback_diameter=nozzle_dia, fallback_type=nozzle_type, tool_count=_extruder_count)
    for _th in _toolheads:
        if _th['nozzle_type'] is None:
            _th['nozzle_type'] = nozzle_type
            _th['nozzle_type_source'] = nozzle_type_source
    # The template's own extruder count can differ from the printer's tool count; every entry Orca
    # receives is held to the same rule as the installed nozzles checked before the export.
    _refuse_untuned_nozzles(printer, [(_th['index'], _th['nozzle_diameter_mm']) for _th in _toolheads],
                            template_nozzle_dia)
    machine['nozzle_diameter'] = [str(_th['nozzle_diameter_mm']) for _th in _toolheads]
    _hw_msg = (f"SLICE HARDWARE: nozzle {nozzle_dia:g} mm ({nozzle_dia_source}), "
               f"{nozzle_type} ({nozzle_type_source}), plate {_plate or 'unset'} ({_plate_source})")
    if len(_toolheads) > 1 and any(
            _th['nozzle_type'] != nozzle_type or _th['nozzle_diameter_mm'] != nozzle_dia
            for _th in _toolheads):
        _hw_msg += " [toolheads: " + ", ".join(
            f"T{_th['index']} {_th['nozzle_diameter_mm']:g}mm {_th['nozzle_type']}" for _th in _toolheads) + "]"
    print(_hw_msg, flush=True)
    if tuned_profile is not None:
        machine['printer_variant'] = str(tuned_profile.diameter_mm)
        machine['min_layer_height'] = [str(tuned_profile.min_layer_height)]
        machine['max_layer_height'] = [str(tuned_profile.max_layer_height)]
        if motion_source is None:
            # The table's retraction is tuned on the Flashforge printers; a printer with motion data has its own.
            machine['retraction_length'] = [str(tuned_profile.retraction_length)]
        # Layer heights: the designer's, inside the nozzle's range (#1373); the tuned
        # default only when the project sets none. Line widths and retraction stay the
        # nozzle profile's job.
        from .nozzle import resolve_layer_heights
        layer_mm, first_mm, layer_reasons, layer_notes = resolve_layer_heights(tuned_profile, author)
        process['layer_height'] = f'{layer_mm:g}'
        process['initial_layer_print_height'] = f'{first_mm:g}'
        author_notes.extend(layer_notes)
        for key, why in layer_reasons.items():
            _selected(why, [key])
        # Support Z gaps follow the layer height they were meant for (#1373 supports audit).
        from .nozzle import resolve_support_gaps
        gaps, gap_reasons = resolve_support_gaps(layer_mm, layer_reasons['layer_height'], author)
        for key, value in gaps.items():
            process[key] = f'{value:g}'
            _selected(gap_reasons[key], [key])
        process['line_width'] = str(tuned_profile.line_width)
        process['initial_layer_line_width'] = str(tuned_profile.initial_layer_line_width)
        process['internal_solid_infill_line_width'] = str(tuned_profile.line_width)
        _selected('job', ['line_width', 'initial_layer_line_width', 'internal_solid_infill_line_width'])
    if (author.get('wall_generator') == 'arachne' and not first_layer and not mapping
            and author_settings.FLEX_ON_ARACHNE):
        # Retired by default (#1373): Arachne is Orca's better general wall generator
        # for fine detail, not a print-in-place marker, and this swap replaced the
        # designer's infill, first layer and supports (a decorative lantern sliced at
        # 15% line instead of its 5% gyroid). The designer's own settings, Arachne
        # included, are carried above; the flex profile stays the recovery for a
        # slice Orca rejects (the -100 retry below).
        process.update(FLEX_PROFILE)
        _selected('compatibility_fallback', FLEX_PROFILE)
        if supports:
            process.update({'enable_support': '1'})
            _selected('operator', ['enable_support'])
        if brim_policy is not None:
            process['brim_type'] = brim_policy.get('type', 'no_brim')
            process['brim_width'] = str(brim_policy.get('width_mm', 0))
            _selected('job', ['brim_type', 'brim_width'])
        geometry['thin_feature_profile'] = 'arachne flex (designer asked for arachne walls)'
    if edits and not first_layer:
        # Chat edit plans (#903): the operator's confirmed choices outrank
        # the template and tuned-profile defaults they were confirmed
        # against. (A first-layer test slice keeps its own fixed recipe.)
        if edits.get('support_type'):
            # Keep the designer's auto/manual placement (painted enforcers need manual)
            # and reset a style that belongs to the other type (#1373 supports audit).
            kind = 'tree' if edits['support_type'] == 'tree' else 'normal'
            placement = 'manual' if str(process.get('support_type') or '').endswith('(manual)') else 'auto'
            if not str(process.get('support_type') or '').startswith(kind):
                process['support_style'] = 'default'
                _selected('operator', ['support_style'])
            process['support_type'] = f'{kind}({placement})'
            _selected('operator', ['support_type'])
        if edits.get('support_plate_only') is not None:
            process['support_on_build_plate_only'] = '1' if edits['support_plate_only'] else '0'
            _selected('operator', ['support_on_build_plate_only'])
        if edits.get('layer_height') is not None:
            process['layer_height'] = str(edits['layer_height'])
            _selected('operator', ['layer_height'])
            # The support gaps follow the edited layer height (#1373).
            from .nozzle import support_z_gap
            for key in ('support_top_z_distance', 'support_bottom_z_distance'):
                process[key] = f'{support_z_gap(float(edits["layer_height"])):g}'
                _selected('job', [key])
        if edits.get('infill_percent') is not None:
            process['sparse_infill_density'] = f"{edits['infill_percent']:g}%"
            _selected('operator', ['sparse_infill_density'])
        if edits.get('label_objects'):
            # The copies probe slice (#903): the shipped AD5X profiles turn
            # object labels off, so the probe turns them on to count copies.
            process['gcode_label_objects'] = '1'
            _selected('job', ['gcode_label_objects'])
        for key, value in (edits.get('profile') or {}).items():
            # Job-level profile settings (#978): only the allowlisted
            # process keys in edit_plan.PROFILE_SETTINGS are applied.
            from .edit_plan import PROFILE_SETTINGS as _PROFILE_KEYS
            if key == 'initial_layer_height':
                # Orca reads initial_layer_print_height; the clearance check already used
                # this edit, so the slice must too (2.3.2 review). Clamped like the
                # designer's first layer.
                first = float(value)
                if tuned_profile is not None:
                    high = max(tuned_profile.max_layer_height, tuned_profile.default_initial_layer_height)
                    first = min(max(first, tuned_profile.min_layer_height), high)
                process['initial_layer_print_height'] = f'{first:g}'
                _selected('operator', ['initial_layer_print_height'])
                continue
            if key in _PROFILE_KEYS:
                process[key] = str(value)
                _selected('operator', [key])
        geometry['edit_plan'] = json.dumps({k: v for k, v in edits.items() if k != 'mirror'},
                                           sort_keys=True)
    tree_note = author_settings.tree_style(process, source) if str(process.get('enable_support')) == '1' else None
    if tree_note:
        _selected('compatibility_fallback', ['support_style'])
        author_notes.append(tree_note)
    from .nozzle import get_nozzle_type_adjustments
    adj = get_nozzle_type_adjustments(nozzle_type, config=printer_view)
    machine['nozzle_temperature_range_high'] = [str(int(adj['max_temperature_c']))]
    slots = state.get('filament_slots') or {}
    spool_filament = None  # the selected spool's Spoolman filament, when this slice fetches it
    if filament_slot is not None:
        slot = slots.get(str(filament_slot)) or slots.get(filament_slot)
        if not isinstance(slot, dict):
            raise RuntimeError(f'derived plate slot {filament_slot} is not in the saved IFS map')
        if not slot.get('spoolman_id') or not slot.get('material') or not slot.get('physical_color_verified'):
            from .slice_refusal import unconfirmed_slot_color
            raise unconfirmed_slot_color(filament_slot, slot, 'IFS slot color/material mapping is unverified')
        if slot.get('spoolman_id') != state['spool'].get('spoolman_id'):
            # The selected slot, not whichever spool happened to be active last,
            # defines this job's material; launch syncs the active spool to it.
            # The slot record above is the physical gate (operator-verified
            # color/material). Spoolman is advisory only (#235): every lookup
            # outcome — unreachable, missing, archived or a different material
            # on file — warns and slicing proceeds on the slot's recorded
            # material/name and the recorded density/temperatures. The lookup
            # itself goes through the one Spoolman client (#387): when
            # Spoolman does not answer, the wrapper has logged the WARNING
            # and the user gets the one-line notice, once.
            state = {**state, 'spool': {**state['spool'], 'spoolman_id': slot['spoolman_id'],
                                        'name': slot.get('name'), 'material': slot['material']}}
            from .printer_state import same_material, spoolman_url
            from . import spoolman_client
            spool = spoolman_client.get_spool(slot['spoolman_id'], base_url=spoolman_url(state))
            spool_filament = {}  # this slot's spool, fetched: never the stored record of another spool
            if spool is None:
                spoolman_client.note_unavailable_once()
            elif spool.get('archived'):
                print(f"WARNING: Spoolman spool #{slot['spoolman_id']} is archived; "
                      f"slicing slot {filament_slot} on its recorded {slot['material']} anyway", flush=True)
            elif not same_material(spool.get('filament', {}).get('material'), slot['material']):
                print(f"WARNING: Spoolman spool #{slot['spoolman_id']} material "
                      f"{spool.get('filament', {}).get('material')!r} differs from slot {filament_slot}'s "
                      f"recorded {slot['material']!r}; slicing on the slot record", flush=True)
            else:
                spool_filament = spool.get('filament') or {}
        color_slot, color_row = filament_slot, slot
    else:
        matching = [(k, s) for k, s in slots.items() if s.get('spoolman_id') == state['spool'].get('spoolman_id')]
        color_slot, color_row = 'active', {'hex': state['spool'].get('color_code'),
                                           'color': state['spool'].get('color'),
                                           'name': state['spool'].get('name'),
                                           'material': state['spool'].get('material')}
        if state['spool'].get('color_code') is None:
            color_row = None  # no recorded color and no slots: the profile's own color stays
        if mapping and slots:
            # The active spool is not authoritative for mapped jobs. Their
            # first mapped physical slot is the reference material/color.
            first_tool = min(mapping, key=int)
            color_slot = mapping[first_tool]
            slot = slots.get(str(color_slot)) or slots.get(color_slot) or {}
            # Do not fetch an unrelated active spool's temperatures or density.
            state = {**state, 'spool': {'spoolman_id': slot.get('spoolman_id'),
                                      'name': slot.get('name'), 'material': slot.get('material'),
                                      'density': slot.get('density') or 1.24}}
            color_row = slot
        elif slots and len(matching) != 1:
            # No job mapping identifies a physical slot. Keep the explicitly
            # recorded material, but do not invent a slot from the saved map.
            print('WARNING: selected spool does not resolve to exactly one IFS slot; '
                  'slicing the recorded material without a physical slot selection', flush=True)
        elif slots:
            color_slot, slot = matching[0]
            from .printer_state import same_material
            if not same_material(slot.get('material'), state['spool']['material']):
                from .slice_refusal import slot_mismatch
                raise slot_mismatch(color_slot, slot, state['spool'], 'IFS slot color/material mapping is unverified')
            if not slot.get('physical_color_verified'):
                from .slice_refusal import unconfirmed_slot_color
                raise unconfirmed_slot_color(color_slot, slot, 'IFS slot color/material mapping is unverified')
            color_row = slot
    # The active-spool record is legitimately empty after a spool is unassigned
    # or on a fresh install, and a slot override above carries only id, name and
    # material. Resolve density the way launch sync does (_sync_active_spool):
    # this slot's Spoolman filament, else the stored record, else 1.24.
    density = (spool_filament or {}).get('density') or state['spool'].get('density') or 1.24
    state = {**state, 'spool': {**state['spool'], 'density': density}}
    # The color code only colors the preview and the 3MF filament label.
    # A slot without one gets the next source in line (its name, else the
    # neutral default, with a WARNING) instead of killing the slice.
    from .filament_color import slot_hex
    color = slot_hex(color_slot, color_row) if color_row is not None else None
    # The printer picks the filament profile for the job's material (Bambu Lab: its checked vendor profile for that
    # base polymer, refused when there is none); the hardware record then sets type, density and temperatures.
    filament_template = printer.filament_template(templates, (state.get('spool') or {}).get('material'))
    # The job's spool sets its temperatures on every slice (2026-10-31: Silk PLA in IFS
    # slot 2 sliced at the printer-wide 210 °C left by an earlier PLA spool, not 220 °C).
    from .printer_state import slice_temperatures, spoolman_url as _spoolman_url
    from . import spoolman_client as _spoolman
    _base = _spoolman_url(state)
    _prefetch_ids = []
    if _base:
        active_sid = (state.get('spool') or {}).get('spoolman_id')
        if isinstance(active_sid, int) and not isinstance(active_sid, bool) and active_sid > 0:
            _prefetch_ids.append(active_sid)
        if mapping and slots:
            for position in mapping.values():
                rec = slots.get(str(position)) or slots.get(position) or {}
                sid = rec.get('spoolman_id')
                if isinstance(sid, int) and not isinstance(sid, bool) and sid > 0 and sid not in _prefetch_ids:
                    _prefetch_ids.append(sid)
        if len(_prefetch_ids) > 1:
            _spoolman.get_spools(_prefetch_ids, base_url=_base)

    def _fetch_filament(spool_id):
        record = _spoolman.get_spool(spool_id, base_url=_base)
        if record is None and _base and _spoolman.is_base_tripped(_base):
            _spoolman.note_unavailable_once()
        return None if not record or record.get('archived') else record.get('filament')
    # Explicit adapters can target a different model from the process-wide
    # default. Carry the actual model through the shared temperature resolver.
    model_key = getattr(printer.model, 'key', None)
    if isinstance(model_key, str) and model_key:
        state = {**state, 'printer_model': model_key}
    temps_c, resolution = slice_temperatures(state, spool_filament, _fetch_filament,
                                            printer_model=model_key, printer_id=printer_id,
                                            config=printer_view)
    layer_temperatures = resolution.get('layer_temperatures') or {}
    temps_for_checks = {**temps_c,
                        'nozzle_initial_layer': layer_temperatures.get('nozzle', temps_c['nozzle']),
                        'bed_initial_layer': layer_temperatures.get('bed', temps_c['bed'])}
    state = {**state, 'temps_c': temps_for_checks, 'temperature_resolution': resolution,
             '_layer_temperatures': layer_temperatures}
    from .printer_state import _material_temperature_contract
    _material_temperature_contract(state)  # a legacy record's stored temperatures still need a known material
    print(f"SLICE TEMPERATURES: {state['spool']['material']} nozzle {temps_c['nozzle']} °C, "
          f"bed {temps_c['bed']} °C ({resolution.get('source')})", flush=True)
    template_filament = json.loads(Path(filament_template).read_text())
    pla_limits, pla_source = orca_motion.pla_tuning(templates, nozzle_dia)
    if pla_source:
        print(f"PLA LIMITS: OrcaSlicer's {pla_source}: flow {pla_limits['flow_ratio']:g}, "
              f"{pla_limits['max_volumetric_speed']:g} mm³/s, {pla_limits['min_layer_time']:g} s layers", flush=True)
    from .nozzle import effective_nozzle_temperature
    from .filament_families import apply_family_overrides, include_nozzle_temperature
    from .filament_color import slot_hex
    from .printer_state import material_adjustments, multicolor_slot_temperatures

    def material_tuning(material):
        """This material family's slicing limits: the printer's own, then its [material_tuning] row.

        The printer's own PLA limits are OrcaSlicer's for that printer: from its motion data, or the flow ratio
        its generated template carries (the ratio OrcaSlicer itself would print with, so the nozzle type does not
        scale it). A printer tuned here has them in its settings instead. ``null`` in the row keeps the printer's own.
        """
        from .printer_state import material_family
        family = material_family(material)
        own = {}
        if family == material_family((template_filament.get('filament_type') or [''])[0]):
            own = dict(pla_limits)
            if not own and getattr(printer.model, 'generated_templates', False):
                try:
                    own = {"flow_ratio": float(template_filament['filament_flow_ratio'][0])}
                except (KeyError, IndexError, TypeError, ValueError):
                    own = {}
        row = ((printer_view or settings.current()).get("material_tuning") or {}).get(family) or {}
        return {**own, **{key: value for key, value in row.items() if value is not None}}

    from . import filament_type as _ftype
    from . import orca_profile_db

    def vendor_resolution(material, ftype, brand=None):
        """The Orca vendor profile for this spool on this printer and nozzle (#1816), or None (library generic).

        Brand is passed when known so a branded spool can match a brand-specific vendor profile (#1832).
        """
        model = machine.get('printer_model')
        if not model:
            return None
        if ftype is None or ftype.family is None:
            ftype = _ftype.from_text(material)
        try:
            preset = orca_profile_db.printer_preset(model, nozzle_dia, preferred=machine.get('name'))
            return orca_profile_db.resolve(preset, ftype, brand=brand) if preset else None
        except orca_profile_db.ProfileDatabaseError as exc:
            logger.warning("Orca profile database unavailable (%s); slicing %s with the library generic",
                           exc, material)
            return None

    # The job's own spool's brand picks its vendor profile, unless a caller names another spool's.
    _JOB_SPOOL_BRAND = object()

    def family_profile(material, nozzle_temp, ftype=None, slot=None, brand=_JOB_SPOOL_BRAND):
        """(base filament profile for one spool before its own values, note) on a printer with one template.

        Layers, last wins: the printer's template; the material family's library settings
        (filament_families.toml); the Orca vendor profile for the printer, nozzle and the spool's sub-type
        (design record section 3). A spool of the template's own family keeps the template, which is the
        printer's tested profile (the AD5X PLA recipe, #783; Silk and PLA+ through the #512 variant layer), and
        no vendor layer goes over it. The profile is named after where its values came from.
        """
        from .printer_state import material_family
        data, note = apply_family_overrides(template_filament, material, nozzle_temp)
        if material_family(material) == material_family((template_filament.get('filament_type') or [''])[0]):
            base = (template_filament.get('filament_settings_id') or [template_filament.get('name') or material])[0]
            name = f"{base} [slot {int(slot)}]" if slot is not None else base
            data.update({'name': name, 'filament_settings_id': [name]})
            return data, f"{base}: the printer's tuned {material_family(material)} template ({note})"
        if brand is _JOB_SPOOL_BRAND:
            brand = ((state.get("spool") or {}).get("brand")
                     or (type_filament or {}).get("vendor")
                     or (spool_filament or {}).get("vendor"))
        resolution = vendor_resolution(material, ftype, brand=brand)
        if resolution is not None:
            data.update(orca_profile_db.vendor_layer(template_filament, resolution))
            note = f"{resolution.name} ({resolution.level}, Orca {orca_profile_db.meta()['orca_version']})"
        else:
            note = f"library generic: {note}"
        name = orca_profile_db.profile_name(resolution, material, slot)
        data.update({'name': name, 'filament_settings_id': [name]})
        return data, note

    def job_filament(material, density, temps_c, colour, bed_c=None, ftype=None, slot=None,
                     tool_nozzle_type=None, brand=_JOB_SPOOL_BRAND):
        """(filament profile Orca receives for one spool, its effective nozzle target, profile note).

        A printer with a vendor profile per material (Bambu Lab) already returned that profile as the template.
        Every other printer has one PLA template: ``family_profile`` puts the library family settings and then
        the Orca vendor profile for this spool's sub-type on it; the spool's own type, density, colour,
        temperatures and flow are applied after that and win. ``ftype`` is the spool's filament type (flags
        pick the vendor sub-type profile); ``slot`` names the tool in a multi-slot or multi-toolhead job.
        ``brand`` is that tool's own spool brand (None when unknown); without it the job spool's is used.
        """
        import copy
        eff_nozzle_type = tool_nozzle_type or nozzle_type
        eff_adj = (get_nozzle_type_adjustments(eff_nozzle_type, config=printer_view)
                   if eff_nozzle_type != nozzle_type else adj)
        nozzle_temp = effective_nozzle_temperature(eff_nozzle_type, float(temps_c['nozzle']), config=printer_view)
        nozzle_initial_base = temps_c.get('nozzle_initial_layer', state.get('_layer_temperatures', {}).get('nozzle', temps_c['nozzle']))
        nozzle_initial_temp = (nozzle_temp if 'nozzle_initial_layer' not in temps_c
                               and printer.vendor_material_profiles else
                               effective_nozzle_temperature(eff_nozzle_type, float(nozzle_initial_base), config=printer_view))
        if printer.vendor_material_profiles:
            data, note = copy.deepcopy(template_filament), 'vendor filament profile'
            include_nozzle_temperature(data, nozzle_temp)
            # Bambu keeps its per-spool target for both layers; no shared layer resolution applies.
            nozzle_initial_temp = nozzle_temp
            if slot is not None:
                base = (data.get('filament_settings_id') or [data.get('name') or material])[0]
                data.update({'name': f"{base} [slot {int(slot)}]", 'filament_settings_id': [f"{base} [slot {int(slot)}]"]})
        else:
            data, note = family_profile(material, nozzle_temp, ftype, slot, brand)
        data.update({'filament_type': [material], 'filament_density': [str(density)],
                     'filament_colour': [colour or data['filament_colour'][0]],
                     'nozzle_temperature': [str(int(nozzle_temp))],
                     'nozzle_temperature_initial_layer': [str(int(nozzle_initial_temp))]})
        base_flow = None
        if 'filament_flow_ratio' in data and data['filament_flow_ratio']:
            try:
                base_flow = float(data['filament_flow_ratio'][0])
                data['filament_flow_ratio'] = [str(round(base_flow * eff_adj['flow_multiplier'], 4))]
            except (TypeError, ValueError, IndexError):
                logger.warning("ignoring invalid filament_flow_ratio %r from the profile",
                               data.get('filament_flow_ratio'))
                # Never pass unparseable vendor values to Orca. A downstream
                # material tuning override may still install a valid number.
                data.pop('filament_flow_ratio', None)
        # flow_ratio is the final ratio Orca receives (the tested number), so it replaces the nozzle
        # type's flow multiplier instead of being scaled by it. A vendor profile (Bambu Lab) keeps its own.
        tuning = {} if printer.vendor_material_profiles else material_tuning(material)
        if tuning.get("flow_ratio") is not None:
            data["filament_flow_ratio"] = [format(tuning["flow_ratio"], "g")]
        if tuning.get("max_volumetric_speed") is not None:
            data["filament_max_volumetric_speed"] = [format(tuning["max_volumetric_speed"], "g")]
        if tuning.get("min_layer_time") is not None:
            data["slow_down_layer_time"] = [format(tuning["min_layer_time"], "g")]
        variant = material_adjustments(material)
        layer_min = variant['slow_down_layer_time_min']
        if layer_min is not None:
            try:
                current = float((data.get('slow_down_layer_time') or ['0'])[0])
            except (TypeError, ValueError, IndexError):
                current = 0.0
            if current < layer_min:
                data['slow_down_layer_time'] = [format(layer_min, 'g')]
        flow_max = variant['max_volumetric_speed_max']
        if flow_max is not None:
            try:
                current = float((data.get('filament_max_volumetric_speed') or ['0'])[0])
            except (TypeError, ValueError, IndexError):
                current = 0.0
            if current <= 0 or current > flow_max:
                data['filament_max_volumetric_speed'] = [format(flow_max, 'g')]
        # Variant travel and retraction behavior (Silk: retract at layer change, wipe, lower lift) as
        # Orca's per-filament overrides, so they reach only this spool's tool. A vendor filament
        # profile (Bambu Lab) keeps its own.
        overrides = {} if printer.vendor_material_profiles else (variant.get('filament_overrides') or {})
        for key, value in overrides.items():
            data[key] = [str(value)]
        # Provenance so the emitted flow can be rebuilt (#1832): vendor (or template) flow
        # times the nozzle multiplier, then any tuning override. Recorded after those writes
        # so a nonnumeric profile value cannot abort the slice.
        emitted_flow = None
        raw_flow = data.get('filament_flow_ratio')
        if raw_flow:
            try:
                emitted_flow = float(raw_flow[0])
            except (TypeError, ValueError, IndexError):
                emitted_flow = None
        state.setdefault('_flow_provenance', {})[material] = {
            'nozzle_type': eff_nozzle_type,
            'flow_multiplier': eff_adj.get('flow_multiplier'),
            'base_flow_ratio': base_flow,
            'material_tuning_flow_ratio': tuning.get("flow_ratio"),
            'profile_name': data.get('name'),
            'emitted_flow_ratio': emitted_flow,
        }
        bed = str(temps_c['bed'] if bed_c is None else bed_c)
        bed_initial_base = temps_c.get('bed_initial_layer', state.get('_layer_temperatures', {}).get('bed', temps_c['bed']))
        bed_initial = str(bed_initial_base)
        for key in ('cool_plate_temp', 'eng_plate_temp', 'hot_plate_temp', 'textured_plate_temp'):
            data[key] = [bed]
            data[key + '_initial_layer'] = [bed_initial]
        return data, nozzle_temp, note

    # The job's own spool: its Spoolman filament carries the sub-type flags (HS, Silk, +) that pick the
    # vendor profile; a record without one reads them from the stored name or color text.
    from .printer_state import same_material
    spool_material = state['spool']['material']
    type_filament = spool_filament
    if type_filament is None and state['spool'].get('spoolman_id') is not None:
        # The slice usually is not handed the filament; temperature resolution fetches it the same way.
        try:
            type_filament = _fetch_filament(state['spool']['spoolman_id'])
        except Exception as exc:  # Spoolman is advisory: the stored record's text names the type instead
            logger.debug("Spoolman filament for the vendor profile unavailable (%s)", exc)
            type_filament = None
        if type_filament is not None and not same_material(type_filament.get('material'), spool_material):
            type_filament = None
    spool_ftype = _ftype.from_spoolman_filament(type_filament) if type_filament else None
    if spool_ftype is None or spool_ftype.family is None:
        spool_ftype = _ftype.from_text(spool_material, state['spool'].get('name') or state['spool'].get('color'))
    filament, effective_nozzle_temp, family_note = job_filament(
        spool_material, state['spool']['density'], state['temps_c'], color, ftype=spool_ftype)
    gate_nozzle_temp = effective_nozzle_temp  # the hottest nozzle target of the job, for the pre-slice limits
    if not printer.vendor_material_profiles:
        print(f"FILAMENT PROFILE: {family_note}", flush=True)
        # The imported-project sanitizer pins a project's filament_* settings to the job's profile, so it gets
        # the job's base profile (library and vendor layers, without the spool's own values), not the PLA one.
        filament_template = folder / 'filament_template.json'
        filament_template.write_text(json.dumps(
            family_profile(spool_material, effective_nozzle_temp, spool_ftype)[0], indent=2) + '\n')
    # A dedicated support filament (#867): the project named one and intake picked a spool
    # for it. Load that spool as a tool of the job and point the support keys at it, but
    # only when this job actually generates supports; with supports off the designation
    # is moot and the template's own-filament value stands.
    if manifest is not None and mapping and str(process.get('enable_support')) == '1':
        pointers = support_tool_pointers(manifest, color_decisions, mapping, multi_tool)
        for key, tool in pointers.items():
            process[key] = str(tool + 1)
        _selected('designer', pointers)
        if pointers:
            geometry['support_filament'] = (
                'the project named its own support filament; the spool picked for it is loaded '
                'and the supports print with it (' +
                ', '.join(f'{key} = filament {tool + 1}' for key, tool in sorted(pointers.items())) + ')')
    # Material-variant process adjustments (#512): a variant like Silk PLA needs slower outer walls than its
    # family's plain profile. The factor scales the process profile's outer-wall speed; the slowest finish
    # among the job's spools decides. A process template that sets none (the Snapmaker U1's) is scaled from
    # Orca's built-in default instead, so the factor never silently does nothing.
    job_materials = [state['spool']['material']] + [
        (state.get('filament_slots') or {}).get(str(position), {}).get('material') for position in (mapping or {}).values()]
    job_adjustments = [material_adjustments(m) for m in job_materials if m]
    factor = min(a['outer_wall_speed_factor'] for a in job_adjustments)
    caps = [a['outer_wall_speed_max'] for a in job_adjustments if a['outer_wall_speed_max'] is not None]
    caps += [t['outer_wall_speed_max'] for t in (material_tuning(m) for m in job_materials if m)
             if not printer.vendor_material_profiles
             if t.get('outer_wall_speed_max') is not None]
    cap = min(caps) if caps else None
    if factor != 1.0 or cap is not None:
        try:
            authored = float(process['outer_wall_speed'])
        except (KeyError, ValueError, TypeError):
            authored = None
        if authored is None:
            authored = ORCA_DEFAULT_OUTER_WALL_SPEED
            print(f"OUTER WALL SPEED: the process template sets none; scaling Orca's default "
                  f"{authored:g} mm/s by {factor:g} for the slowest finish in this job", flush=True)
        speed = authored * factor
        if cap is not None and speed > cap:
            print(f"OUTER WALL SPEED: {speed:g} mm/s capped at {cap:g} mm/s for the slowest finish in this job",
                  flush=True)
            speed = float(cap)
        process['outer_wall_speed'] = str(round(speed, 1))
        _selected('material_profile', ['outer_wall_speed'])
    configs = []
    for name, data in zip(('machine', 'process', 'filament'), (machine, process, filament)):
        path = folder / f'{name}.json'
        path.write_text(json.dumps(data, indent=2) + '\n')
        configs.append(path)
    filament_paths = [configs[2]]
    tool_temperatures = {}  # tool index -> the hotend targets that head was sliced at (tool-based jobs)
    if mapping and multi_tool:
        # The exported mapping is what the slicer will print with. It can name a toolhead the
        # picks did not (a support filament's spool), so the per-tool inputs are checked again
        # on it: every mapped toolhead has a filament record and the nozzle this process
        # profile was built for.
        _mapped_tools = sorted(int(tool) for tool in mapping)
        require_tool_filaments(printer, state, _mapped_tools)
        _other_nozzles = {_th['index']: _th['nozzle_diameter_mm'] for _th in _toolheads
                          if _th['index'] in _mapped_tools
                          and abs(float(_th['nozzle_diameter_mm']) - float(nozzle_dia)) > 1e-3}
        if _other_nozzles:
            from .slice_refusal import SliceRefusal
            _named = ', '.join(f'toolhead {tool + 1} ({size:g} mm)' for tool, size in sorted(_other_nozzles.items()))
            raise SliceRefusal(
                f'{printer.label}: {_named} does not carry the {nozzle_dia:g} mm nozzle this job is '
                'sliced for; one job is sliced with one layer height and line width. Nothing sliced',
                plain=(f'This job is sliced for a {nozzle_dia:g} mm nozzle, but it also prints with {_named} '
                       f'on the {printer.label}.'),
                next_step=('Pick toolheads that carry the same nozzle size, or correct the nozzle sizes in the '
                           "printer's toolhead settings, then prepare the model again."))
        import copy
        # One filament profile per toolhead, in toolhead order: Orca's multi-extruder templates pair filament i
        # with extruder i, and the identity mapping means filament i must describe toolhead i+1's recorded spool.
        # Each used toolhead is sliced at its own spool's temperatures and type (every toolhead has its own
        # heater, so they may differ; the bed is shared). Unused toolheads keep the base profile. The machine
        # and process templates are the model's own (already multi-extruder): no single-extruder-multi-material
        # flip and no forced prime tower.
        used = {int(tool): int(position) for tool, position in mapping.items()}
        order = sorted(used)
        records = [state['filament_slots'][str(used[tool])] for tool in order]
        # A multi_tool toolhead has its own heater; a shared_tool tool is
        # heated by the one shared heater after pickup (#1198), so its
        # temperatures resolve with shared_heater=True.
        slot_temps = dict(zip(order, multicolor_slot_temperatures(
            state, records, _fetch_filament, shared_heater=shared_tool,
            label='tool' if shared_tool else 'toolhead',
            reference_material=(state.get('spool') or {}).get('material'),
            printer_id=printer_id, config=printer_view, positions=[tool + 1 for tool in order])))
        if shared_tool:
            # The host template is single-extruder: expand it to the tool
            # count and set the INDX tool change G-code (#1198).
            from ..printers.accessories import slice_machine_overrides
            machine.update(slice_machine_overrides(printer))
            configs[0].write_text(json.dumps(machine, indent=2) + '\n')
        job_bed = slot_temps[order[0]][0]['bed']
        filament_paths = []
        for tool in range(int(printer.tool_count)):
            position = tool + 1
            if tool in used:
                record = state['filament_slots'][str(position)]
                temps, resolution = slot_temps[tool]
                _th_type = _toolheads[tool]['nozzle_type'] if tool < len(_toolheads) else nozzle_type
                # This head's own spool names its density, sub-type and brand, so its vendor profile (and
                # the flow in it) is its own and not the one of the job's first toolhead (#2230 P10/P11).
                _own = _toolhead_filament(record, _fetch_filament)
                _own_type = _ftype.from_spoolman_filament(_own) if _own else None
                if _own_type is None or _own_type.family is None:
                    _own_type = _ftype.from_text(record['material'], record.get('name') or record.get('color'))
                data, tool_nozzle, _note = job_filament(
                    record['material'], _toolhead_density(position, record, _own),
                    {**temps,
                     'nozzle_initial_layer': resolution.get('layer_temperatures', {}).get('nozzle', temps['nozzle']),
                     'bed_initial_layer': resolution.get('layer_temperatures', {}).get('bed', temps['bed'])},
                    slot_hex(position, record) if record.get('hex') else filament['filament_colour'][0], bed_c=job_bed,
                    ftype=_own_type, slot=position, tool_nozzle_type=_th_type,
                    brand=record.get('brand') or (_own or {}).get('vendor'))
                gate_nozzle_temp = max(gate_nozzle_temp, tool_nozzle)
                # What this head was sliced at, as Orca received it (the hotend already raised by the
                # nozzle-type offset): the launch check holds each head to its own targets (#2230).
                tool_temperatures[str(tool)] = {
                    'nozzle': int(data['nozzle_temperature'][0]),
                    'nozzle_initial_layer': int(data['nozzle_temperature_initial_layer'][0])}
                print(f"SLICE TEMPERATURES: toolhead {position} {record['material']} nozzle {temps['nozzle']} °C, "
                      f"bed {job_bed} °C ({resolution.get('source')})", flush=True)
                print(f"FILAMENT PROFILE: toolhead {position}: {_note}", flush=True)
                data['filament_is_support'] = ['0']
            else:
                data = copy.deepcopy(filament)
                # Each toolhead's preset keeps its own name, an unused one too.
                unused = f"{(filament.get('filament_settings_id') or [filament.get('name')])[0]} [slot {position}]"
                data.update({'name': unused, 'filament_settings_id': [unused]})
                # The base profile carries no filament_is_support, and Orca
                # rejects the whole preset set (-5, "The input preset file is
                # invalid") when the profile missing it lands in the last
                # --load-filaments position — a job that leaves the highest
                # toolhead unused (#871). The per-toolhead profiles above all
                # set it; an unused toolhead's profile must too.
                data.setdefault('filament_is_support', ['0'])
            path = folder / f'filament_tool_{tool}.json'
            path.write_text(json.dumps(data, indent=2) + '\n')
            filament_paths.append(path)
        configs.extend(filament_paths)
        mapped_profile = True
    elif mapping:
        import copy
        if towerless:
            # One tool, no color change: no purge and no tower, whatever the
            # printer's purge plan says about color changes (#1680).
            purge_mode, purge_machine, purge_process = None, {}, {'purge_in_prime_tower': '0',
                                                                  'enable_prime_tower': '0'}
        else:
            purge_mode, purge_machine, purge_process = ifs_purge_settings(printer, state, len(mapping), purge_plan)
        machine.update({'single_extruder_multi_material': '1', 'change_filament_gcode': '', **purge_machine})
        process.update({'enable_prime_tower': '1', **purge_process})
        _selected('job', ['enable_prime_tower', *purge_process])
        if tower_mm:  # a towerless plan keeps the template's width; Orca range-checks it even when off
            process['prime_tower_width'] = '%g' % tower_mm
            _selected('job', ['prime_tower_width'])
        if geometry.get('prime_tower_xy_mm'):
            tower_x, tower_y = geometry['prime_tower_xy_mm']
            process.update({'wipe_tower_x': str(tower_x), 'wipe_tower_y': str(tower_y)})
            _selected('job', ['wipe_tower_x', 'wipe_tower_y'])
        if purge_plan is not None and purge_plan.zmod:
            geometry['purge_plan'] = purge_plan.as_dict()
        if purge_mode == 0:
            geometry['ifs_purge_mode'] = 'nopoop: purge into prime tower (ZMod use_trash_on_print=0)'
        elif purge_mode == 'unknown':
            geometry['ifs_purge_mode'] = 'purge mode unknown, assuming trash chute (ZMod use_trash_on_print unreadable)'
        configs[0].write_text(json.dumps(machine, indent=2) + '\n')
        configs[1].write_text(json.dumps(process, indent=2) + '\n')
        filament_paths = []
        # One heater serves every slot: each slot is sliced at its own spool's temperatures and type, Orca emits
        # the M104 for the new filament at each change, and a job whose spools' nozzle targets are further apart
        # than printer_state.MULTICOLOR_TEMPERATURE_TOLERANCE_C is refused rather than sliced at one of them.
        order = sorted(mapping, key=int)
        records = [state['filament_slots'][str(mapping[tool])] for tool in order]
        slot_temps = multicolor_slot_temperatures(
            state, records, _fetch_filament, shared_heater=True, label='slot',
            reference_material=(state.get('spool') or {}).get('material'),
            printer_id=printer_id, config=printer_view, positions=[mapping[tool] for tool in order])
        job_bed = slot_temps[0][0]['bed']
        for tool, record, (temps, resolution) in zip(order, records, slot_temps):
            physical_slot = mapping[tool]
            temps_for_profile = {**temps,
                                 'nozzle_initial_layer': resolution.get('layer_temperatures', {}).get('nozzle', temps['nozzle']),
                                 'bed_initial_layer': resolution.get('layer_temperatures', {}).get('bed', temps['bed'])}
            data, tool_nozzle, _note = job_filament(
                record['material'], record.get('density', state['spool']['density']), temps_for_profile,
                slot_hex(physical_slot, record), bed_c=job_bed,
                ftype=_ftype.from_text(record['material'], record.get('name') or record.get('color')),
                slot=physical_slot)
            gate_nozzle_temp = max(gate_nozzle_temp, tool_nozzle)
            print(f"SLICE TEMPERATURES: slot {physical_slot} {record['material']} nozzle {temps['nozzle']} °C, "
                  f"bed {job_bed} °C ({resolution.get('source')})", flush=True)
            print(f"FILAMENT PROFILE: slot {physical_slot}: {_note}", flush=True)
            data['filament_is_support'] = ['0']
            path = folder / f'filament_tool_{tool}.json'
            path.write_text(json.dumps(data, indent=2) + '\n')
            filament_paths.append(path)
        configs.extend(filament_paths)
        mapped_profile = True
    elif filament_slot is not None:
        # A derived single-color plate is still T0. Record the already selected
        # physical slot for finalization and provenance. Do not enter the
        # multicolor profile path: that requires prime-tower geometry this
        # plate does not have, and the filament list stays one entry.
        mapping = {'0': int(filament_slot)}
    prepositioned_scale = (scale is not None or rotation is not None) and input_path != source and not preserve_layout
    if copies and int(copies) > 1 and not (preserve_layout or item_shifts or mapped_profile):
        input_path, _clone_record = _clone_copies(input_path, folder, copies, state, printer)
        geometry.update(_clone_record)
        copies = None
    output = folder / 'plate_1.gcode'
    prepositioned_scale = (scale is not None or rotation is not None) and input_path != source and not preserve_layout
    command = [*ORCA_COMMAND, '--load-settings', f'{configs[0]};{configs[1]}',
               '--load-filaments', ';'.join(map(str, filament_paths)),
               # Mapped (multicolor) geometry is already placed and the prime tower
               # computed around it; Orca's default auto-arrange would move parts
               # into the tower lane (-101 G-code conflict), so disable it explicitly.
               *(['--arrange', '0', '--orient', '0'] if (preserve_layout or item_shifts or prepositioned_scale or mapped_profile) else ['--arrange', '1', '--orient', '0', '--ensure-on-bed']),
               *(['--clone-objects', str(copies)] if (copies and int(copies) > 1) else []),
               '--allow-newer-file', '--slice', '0', '--outputdir', str(folder), str(input_path)]
    if scale is not None and not mapped_profile:
        if input_path.suffix.lower() == '.3mf' and input_path == source:
            # Only the un-exported source itself is unscaled; a rebuilt
            # geometry.3mf (cutters / per-part settings) already carries the
            # scale in its vertices (#876).
            raise ValueError('uniform scale must be applied to exported geometry before slicing a 3MF')
        # Normal 3MF intake (and any rotated input) was already scaled during export.
        # Orca's CLI scale is retained only for direct STL input, where no pre-export occurs.
        if input_path == source:
            command[-1:-1] = ['--scale', str(scale)]
    sanitized = {}
    rewritten = {}  # what adopt_job_settings changed on the private 3MF copy
    # Which registry decision points this slice actually reaches, for the
    # conversion provenance's governing rules (Phase A of #1110): flags are
    # set where each decision runs, never inferred after the fact.
    _project_copy_converted = False
    _range_clamped = False
    _bambu_widths_converted = False
    # Keep the untouched base templates for protected-setting comparison; gate the
    # final effective configs immediately before invoking Orca.
    base_profile = {**json.loads((templates / 'machine.json').read_text()),
                    **destination_process,
                    **json.loads(Path(filament_template).read_text())}
    # Conversion provenance compares carried author values against the
    # destination template (destination_process, read above), never against
    # the final selected process (which would make target == selected).
    effective_profile = {**machine, **process, **filament}
    placed_bounds = geometry.get('placed_bounds_mm')
    if placed_bounds and len(placed_bounds) >= 2:
        bounds_xy = (placed_bounds[0][0], placed_bounds[1][0], placed_bounds[0][1], placed_bounds[1][1])
    else:
        bounds_xy = None
    bed = tuple(state.get('bed_mm', BED))
    try:
        printable = machine.get('printable_area')
        if printable:
            points = [tuple(map(float, point.split('x'))) for point in printable]
            bed = (max(p[0] for p in points) - min(p[0] for p in points),
                   max(p[1] for p in points) - min(p[1] for p in points))
    except (TypeError, ValueError):
        logger.debug("Best-effort recovery from (TypeError, ValueError)", exc_info=True)
    # A single-color plate records T0 for provenance only. The pre-slice guard
    # compares map size with filament count, so it must not see that one-tool map.
    guard_mapping = mapping if mapped_profile else None
    if multi_tool:
        # Every toolhead is a guard-visible filament (four profiles were
        # loaded), and the mapping is the identity over all of them (#346).
        guard_mapping = {tool: tool + 1 for tool in range(int(printer.tool_count))}
    selected_slot = filament_slot or 1
    tool_slots = {int(tool): int(slot) for tool, slot in guard_mapping.items()} if guard_mapping else {0: int(selected_slot)}
    # Protected-key differences here include adapter-sanctioned profile assembly
    # (for example the resolved start-G-code template), not untrusted overrides.
    # Only block on geometric/tooling findings that this adapter can establish.
    used_materials = []
    if mapped_profile and mapping:
        from .nozzle import check_nozzle_material_safety
        for tool, physical_slot in mapping.items():
            slot = state.get('filament_slots', {}).get(str(physical_slot))
            if slot and slot.get('material'):
                used_materials.append(slot['material'])
                if multi_tool and int(tool) < len(_toolheads):
                    check_nozzle_material_safety(_toolheads[int(tool)]['nozzle_type'], slot['material'])
    if not used_materials:
        used_materials = filament.get('filament_type') or [state.get('spool', {}).get('material')]
    gate = pre_slice(bounds=bounds_xy, bed=bed, profile=effective_profile,
                     before_profile=None, filaments=len(filament_paths),
                     filament_slots=int(printer.slot_count), tool_slots=tool_slots,
                     nozzle_type=nozzle_type, materials=used_materials,
                     nozzle_temp=gate_nozzle_temp, nozzle_temp_is_effective=True)
    if gate.status == 'blocked':
        raise SliceFailure('Pre-slice guard blocked: ' + '; '.join(gate.blocked), kind='guard')
    # Unknown placement is advisory, never a false block.
    if bounds_xy is None:
        gate.warn('Placed mesh bounds are unavailable; adapter did not block on geometry bounds.')
    if input_path == source and source.suffix.lower() == '.3mf':
        # Never mutate the source of record; Orca reads a private copy we may sanitize.
        private = folder / ('orca_input' + source.suffix)
        private.write_bytes(source.read_bytes())
        input_path = private
        command[-1] = str(private)
    # The remap route (#1279) slices the source project itself, whose palette
    # has one entry per job filament: it adopts every loaded filament
    # profile, not the base profile's one entry, so its per-filament lists
    # (and a PrusaSlicer object's extruders) keep their numbering.
    _adopted_filament = (_job_filaments(filament, filament_paths)
                         if (geometry.get('slice_route') or {}).get('route') == 'remap' else filament)
    if input_path.suffix.lower() == '.3mf':
        # Every 3MF the slicer reads is a private copy here (orca_input.3mf or a derived
        # geometry.3mf): give prefixed core elements the raw names the slicer expects (#814).
        normalize_3mf_core_namespace(input_path)
        # Bambu's -1 auto sentinels are invalid in Orca 2.4. Normalize these
        # two known compatibility keys plus foreign motion provenance only on
        # the private working copy, never the original source. adopt_job_settings writes both steps' changes.
        pending = {}
        sanitized.update(sanitize_project_settings(
            input_path, templates=templates,
            slot_count=len(filament_paths) if mapped_profile else 1, filament_template=filament_template,
            slot_limit=int(printer.slot_count), tower_width=tower_mm,
            filament_profiles=filament_paths if mapped_profile else (), pending=pending))
        # Then the copy takes the job's own machine, process and filament values (#868): a derived
        # plate is a byte copy of a foreign project, and its settings must not reach Orca.
        rewritten.update(adopt_job_settings(input_path, {**machine, **process, **_adopted_filament}, pending=pending))
        _project_copy_converted = True
    # Never accept stale output if a failed slicer leaves the preceding artifact behind.
    output.unlink(missing_ok=True)
    primary = slicer_choice(printer)
    flash_studio_command = _flash_studio_command(printer)
    if flash_studio_command is not None:
        # This is an explicit, exclusive user choice, not an Orca fallback. Reuse
        # Print Handy's resolved CLI arguments but replace the configured Orca command.
        primary = 'flash_studio'
        command = [*flash_studio_command, *command[len(ORCA_COMMAND):]]
    verified = getattr(printer, 'verified_slicers', None)
    if verified is not None and primary not in verified:
        raise RuntimeError(f'{printer.label}: {primary} output is not verified for this printer; '
                           f'set [printer] slicer to one of {", ".join(verified)}. Nothing was sliced.')
    if purge_mode == 0 and primary != 'orca':
        # ZMod documents Nopoop for OrcaSlicer only; another slicer's tower purge is unproven here.
        raise RuntimeError(f'ZMod Nopoop (USE_TRASH_ON_PRINT=0) multicolour needs OrcaSlicer; the configured '
                           f'slicer is {primary}. Nothing was sliced.')
    # Everything up to the first engine run is preparation, including geometry,
    # imported profiles, safety checks and generated slicer inputs.
    _prepare_s = time.monotonic() - _slice_started
    if primary == 'bambu_studio':
        # Opt-in Bambu Studio as the primary slicer (vendor profile allows it, [printer] slicer picks it):
        # Orca never runs, so there is no Orca failure and no fallback.
        result = subprocess.CompletedProcess(command, 0, '', '')
    elif primary == 'flash_studio':
        _check_flash_studio_cli(command)
        result = _run_slicer(command, 'Flash Studio', folder, timing_sink=_slicer_runs)
        (folder / 'flash-studio.log').write_text(result.stdout + result.stderr)
        if result.returncode or not output.is_file() or output.stat().st_size == 0:
            raise SliceFailure(f'Flash Studio slicing failed ({result.returncode}) or produced no G-code; '
                               f'see {_keep_failure_logs(folder) / "flash-studio.log"}',
                               kind='engine', slicer='Flash Studio', returncode=result.returncode,
                               **_failure_evidence(folder))
    else:
        result = _run_slicer(command, 'OrcaSlicer', folder, timing_sink=_slicer_runs)
        (folder / 'orca.log').write_text(result.stdout + result.stderr)
        if result.returncode:
            # Bounded recovery clamps only keys named in Orca's range error.
            # Already-normalized sentinels are not rewritten by this path.
            fixed = clamp_rejected_settings(input_path, result.stdout + result.stderr)
            if fixed:
                _range_clamped = True
                sanitized.update(fixed)
                result = _run_slicer(command, 'OrcaSlicer', folder, timing_sink=_slicer_runs)
                (folder / 'orca.log').write_text(result.stdout + result.stderr)
    if (primary == 'orca' and result.returncode and _orca_slicing_rejected(folder)
            and any(process.get(k) != v for k, v in FLEX_PROFILE.items())):
        # Classic walls fail thin print-in-place features (Orca -100, e.g. flexy rings);
        # Arachne variable-width walls slice them. One retry with the flex-print profile, logged.
        logger.warning('Orca failed (rc=%s); retrying once with the arachne flex profile', result.returncode)
        # The flex profile turns supports and brim off; the operator's resolved
        # settings win over it, exactly as on the designer-arachne path above:
        # slice_job enables supports for orientations that require them, and a
        # retry that dropped them would approve an unsupported print (P2-65).
        resolved_support = process.get('enable_support')
        resolved_brim = (process.get('brim_type'), process.get('brim_width'))
        resolved_by = dict(selected_by)
        process.update(FLEX_PROFILE)
        _selected('compatibility_fallback', FLEX_PROFILE)
        if supports is not None or resolved_by.get('enable_support') == 'designer':
            # The operator's decision, and equally the designer's own supports or painted
            # enforcers, survive the flex retry (#1373 supports audit: painted supports
            # were silently switched off).
            process['enable_support'] = resolved_support
            selected_by['enable_support'] = resolved_by.get('enable_support', 'operator')
        if brim is not None or brim_policy is not None:
            process['brim_type'], process['brim_width'] = resolved_brim
            for key in ('brim_type', 'brim_width'):
                if key in resolved_by:
                    selected_by[key] = resolved_by[key]
                else:
                    selected_by.pop(key, None)
        geometry['thin_feature_profile'] = 'arachne flex (AD5X Flexy Ring guide)'
        configs[1].write_text(json.dumps(process, indent=2) + '\n')
        if input_path.suffix.lower() == '.3mf':
            rewritten.update(adopt_job_settings(input_path, {**machine, **process, **_adopted_filament}))
        output.unlink(missing_ok=True)
        (folder / 'result.json').unlink(missing_ok=True)
        result = _run_slicer(command, 'OrcaSlicer', folder, timing_sink=_slicer_runs)
        (folder / 'orca.log').write_text(result.stdout + result.stderr)
    if (primary == 'orca' and mapped_profile and geometry.get('prime_tower_xy_mm')
            and result.returncode and _orca_conflict(folder)
            and (purge_plan is None or purge_plan.prime_tower)):
        # Tower placement clears mesh bounds, but tree supports and brims can
        # still reach it. Retry the precomputed alternate tower origins only;
        # never relax Orca's conflict check.
        tried = [list(geometry['prime_tower_xy_mm'])]
        for tower_x, tower_y in geometry.get('prime_tower_candidates_mm', [])[1:]:
            process.update({'wipe_tower_x': str(tower_x), 'wipe_tower_y': str(tower_y)})
            _selected('job', ['wipe_tower_x', 'wipe_tower_y'])
            configs[1].write_text(json.dumps(process, indent=2) + '\n')
            output.unlink(missing_ok=True)
            (folder / 'result.json').unlink(missing_ok=True)
            result = _run_slicer(command, 'OrcaSlicer', folder, timing_sink=_slicer_runs)
            (folder / 'orca.log').write_text(result.stdout + result.stderr)
            tried.append([tower_x, tower_y])
            if not (result.returncode and _orca_conflict(folder)):
                break
        geometry['prime_tower_xy_mm'] = tried[-1]
        geometry['prime_tower_attempts_mm'] = tried
    slicer = {'flash_studio': 'Flash Studio', 'bambu_studio': 'Bambu Studio'}.get(primary, 'OrcaSlicer')
    fallback = None
    vendor = printer.model.vendor
    bambu_allowed = (primary == 'orca' and purge_mode != 0
                     and (vendor is None or vendor.fallback_slicer == 'bambu_studio')
                     and (verified is None or 'bambu_studio' in verified))
    orca_failed = primary == 'orca' and (result.returncode or not output.is_file()
                                         or output.stat().st_size == 0)
    bambu_executable = shutil.which(BAMBU_COMMAND[0]) if BAMBU_COMMAND else None
    bambu_available = bool(bambu_executable and os.access(bambu_executable, os.X_OK))
    if orca_failed and not bambu_allowed:
        details = _orca_failure_details(folder)
        cli_conflict = bool(re.search(r'G-code conflicts detected', result.stdout + '\n' + result.stderr, re.I))
        raise SliceFailure(f'Orca slicing failed ({result.returncode}) or no G-code output{details}; '
                           f'Bambu Studio fallback skipped: not eligible for this target or purge mode; '
                           f'see {_keep_failure_logs(folder) / "orca.log"}',
                           kind='conflict' if (cli_conflict or _orca_conflict(folder)) else 'engine',
                           slicer='OrcaSlicer', returncode=result.returncode,
                           **_failure_evidence(folder, conflict=cli_conflict))
    if primary == 'flash_studio' and (result.returncode or not output.is_file() or output.stat().st_size == 0):
        raise SliceFailure(f'Flash Studio slicing failed ({result.returncode}) or produced no G-code; '
                           f'see {_keep_failure_logs(folder) / "flash-studio.log"}',
                           kind='engine', slicer='Flash Studio', returncode=result.returncode,
                           **_failure_evidence(folder))
    if orca_failed and bambu_allowed and not bambu_available:
        # The fallback was never started (#1869), so the reason is Orca's own failure. A conflict
        # reported only on the CLI is still a conflict, as on the attempted-fallback path below.
        details = _orca_failure_details(folder)
        cli_conflict = bool(re.search(r'G-code conflicts detected', result.stdout + '\n' + result.stderr, re.I))
        raise SliceFailure(
            f'Orca slicing failed ({result.returncode}) or no G-code output{details}; '
            f'{_BAMBU_NOT_INSTALLED}; see {_keep_failure_logs(folder) / "orca.log"}',
            kind='conflict' if (cli_conflict or _orca_conflict(folder)) else 'launch', slicer='OrcaSlicer',
            returncode=result.returncode, **_failure_evidence(folder, conflict=cli_conflict))
    if primary == 'bambu_studio' or orca_failed:
        # Only an actual Orca execution failure (or the opt-in Bambu Studio primary) reaches this
        # branch. All Print Handy validation and placement refusals above remain fail-closed and
        # never invoke Bambu.
        details = _orca_failure_details(folder) if orca_failed else ''
        log_text = (result.stdout + '\n' + result.stderr).strip()
        if not orca_failed:
            orca_failure = 'Bambu Studio is the configured slicer'
        elif re.search(r'G-code conflicts detected', log_text, re.I) or _orca_conflict(folder):
            # A conflict is a slicer failure, not a Print Handy refusal. Bambu gets
            # one isolated attempt after Orca's own retry/candidate logic is exhausted.
            orca_failure = ('Orca detected G-code conflicts: inspect the model for '
                            'overlapping/intersecting parts, separate or reposition them, then retry; '
                            'Bambu Studio is now the fallback attempt' + details)
        else:
            orca_failure = (f'Orca slicing failed ({result.returncode}) or no G-code output{details}'
                            if details else
                            f'Orca slicing failed ({result.returncode}) or no G-code output')
        bambu_role = 'Bambu Studio fallback' if orca_failed else 'Bambu Studio'
        geometry_conflict = orca_failed and bool(
            re.search(r'G-code conflicts detected', log_text, re.I) or _orca_conflict(folder))

        def _no_fallback(why):
            # A geometry conflict is the real failure (#912): name it and its
            # objects rather than the missing second attempt.
            if geometry_conflict:
                return SliceFailure(
                    f'Orca found a geometry conflict between parts{details}; the parts overlap or interlock. '
                    f'Group them into one object or separate them, then retry; fallback failed: {why}',
                    kind='conflict', slicer='OrcaSlicer', returncode=why,
                    **_failure_evidence(folder, 'orca.log', conflict=True))
            return SliceFailure(f'{orca_failure}; {why}; {_BAMBU_NOT_INSTALLED}', kind='launch',
                                slicer='Bambu Studio' if primary == 'bambu_studio' else 'OrcaSlicer and Bambu Studio',
                                returncode=127, **_failure_evidence(folder, 'orca.log'))
        logger.warning('%s: %s', bambu_role, orca_failure)
        bambu_dir = folder / 'bambu'
        bambu_dir.mkdir(exist_ok=True)
        bambu_machine = bambu_dir / 'machine.json'
        bambu_process = bambu_dir / 'process.json'
        bambu_filaments = []
        # Bambu receives the already resolved production profiles. Do not use the
        # spike profile or its T[next_extruder] shortcut; this preserves the exact
        # production machine start/end and change-filament G-code values.
        bambu_machine.write_text(json.dumps(machine, indent=2) + '\n')
        # Bambu Studio reads Orca's percentage line widths as absolute millimeters.
        # Orca percentages are relative to the machine nozzle, not line_width.
        bambu_profile = dict(process)
        _width_rule = compat_registry.get_rule('orca-percent-line-width-to-bambu-mm').parameters
        percent_width_keys = [
            key for key, raw_value in bambu_profile.items()
            if key.endswith(_width_rule['key_suffix']) and str(raw_value).strip().endswith(_width_rule['percent_marker'])
        ]
        if percent_width_keys:
            try:
                nozzle_values = machine['nozzle_diameter']
                nozzle_diameter = float(nozzle_values[0] if isinstance(nozzle_values, list) else nozzle_values)
                bambu_profile = convert_percent_line_widths(bambu_profile, nozzle_diameter)
                _bambu_widths_converted = True
            except (KeyError, TypeError, ValueError, IndexError) as exc:
                raise RuntimeError(
                    f'cannot convert Orca percentage line widths for Bambu fallback: {exc}'
                ) from exc
        bambu_process.write_text(json.dumps(bambu_profile, indent=2) + '\n')
        for index, source_filament in enumerate(filament_paths):
            path = bambu_dir / f'filament_tool_{index}.json'
            path.write_bytes(source_filament.read_bytes())
            bambu_filaments.append(path)
        output.unlink(missing_ok=True)
        bambu_command = [
            *BAMBU_COMMAND, '--datadir', str(bambu_dir / 'datadir'),
            '--load-settings', f'{bambu_machine};{bambu_process}',
            '--load-filaments', ';'.join(map(str, bambu_filaments)),
            *(['--arrange', '0', '--orient', '0'] if (preserve_layout or item_shifts or prepositioned_scale or mapped_profile)
              else ['--arrange', '1', '--orient', '0', '--ensure-on-bed']),
            *(['--clone-objects', str(copies)] if (copies and int(copies) > 1) else []),
            '--allow-newer-file', '--slice', '0', '--outputdir', str(folder), str(input_path),
        ]
        try:
            bambu_result = _run_slicer(bambu_command, 'Bambu Studio', folder, timing_sink=_slicer_runs)
        except SliceFailure as exc:
            # _run_slicer wraps a timeout or launch error as a SliceFailure (#665). Keep its kind, so a
            # timeout stays retryable and a launch failure does not, and say why the fallback ran.
            raise SliceFailure(f'{orca_failure}; {bambu_role} failed to start: {exc}', kind=exc.kind,
                               slicer='Bambu Studio' if primary == 'bambu_studio' else 'OrcaSlicer and Bambu Studio',
                               returncode=exc.returncode) from exc
        except FileNotFoundError as exc:
            # Why Orca failed is the useful part: the missing fallback only explains why there
            # was no second attempt (#814 + #817).
            raise _no_fallback(result.returncode) from exc
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise RuntimeError(f'{orca_failure}; {bambu_role} failed to start: {exc}') from exc
        (folder / 'bambu.log').write_text(bambu_result.stdout + bambu_result.stderr)
        if bambu_result.returncode == 127 and 'failed to execute' in bambu_result.stderr:
            # taskset (the CPU-budget wrapper) exits 127 when the slicer binary is absent.
            raise _no_fallback(result.returncode)
        if bambu_result.returncode or not output.is_file() or output.stat().st_size == 0:
            if primary == 'bambu_studio':
                raise SliceFailure(
                    f'Bambu Studio is the configured slicer; Bambu Studio failed ({bambu_result.returncode}) '
                    f'or produced no G-code; see {_keep_failure_logs(folder) / "bambu.log"}',
                    kind='engine', slicer='Bambu Studio', returncode=bambu_result.returncode,
                    **_failure_evidence(folder, 'bambu.log')
                )
            raise SliceFailure(
                f'{orca_failure}; {bambu_role} failed ({bambu_result.returncode}) or produced no G-code; '
                + f'see {_keep_failure_logs(folder) / "bambu.log"}',
                kind='conflict' if geometry_conflict else 'engine',
                slicer='OrcaSlicer' if geometry_conflict else 'OrcaSlicer and Bambu Studio',
                returncode=result.returncode if geometry_conflict else bambu_result.returncode,
                **_failure_evidence(folder, 'orca.log', conflict=geometry_conflict)
            )
        if primary == 'bambu_studio':
            configs.extend([bambu_machine, bambu_process, *bambu_filaments])
            command = bambu_command
            slicer = 'Bambu Studio'
        else:
            configs.extend([bambu_machine, bambu_process, *bambu_filaments])
            command = bambu_command
            slicer = 'Bambu Studio'
            if orca_failed:
                fallback = {'from': 'OrcaSlicer', 'reason': orca_failure, 'orca_log': str(folder / 'orca.log'),
                            'bambu_log': str(folder / 'bambu.log')}
    text = output.read_text()
    # Identity is what the producing slicer actually writes (#434): a "; generated by" line for
    # OrcaSlicer and Flash Studio, the header block for Bambu Studio — read through the one shared
    # helper (core.slice_guard.generator_identity) so this gate and the printer guards cannot drift.
    # The Flash Studio path additionally requires the producer to be Flash Studio itself.
    generator = sg.generator_identity(text)
    if generator is None or (primary == 'flash_studio' and not generator.startswith('Flash Studio')):
        if primary == 'flash_studio':
            raise SliceFailure('Flash Studio did not generate recognized G-code; see '
                               f'{_keep_failure_logs(folder) / "flash-studio.log"}',
                               kind='output', slicer=slicer)
        raise SliceFailure(f'output is not generated by {slicer}', kind='output', slicer=slicer)
    _sub = {'inventory_s': _inventory_s, 'geometry_s': _geometry_s,
            'prepare_other_s': max(0.0, _prepare_s - _inventory_s - _geometry_s)}
    _t = time.monotonic()
    if multi_tool:
        # No finalize: Orca's output already addresses the toolheads
        # directly, and a multi_tool printer has no native slot contract (#346).
        pass
    elif mapped_profile or mapping:
        # Explicit T0 (one physical slot) and per-part maps share the mapped
        # finalizer: one slot record, one zmod_color_data line, one checksum.
        # mapped_profile stays the prime-tower flag; this branch does not
        # build a tower or a second filament profile. A printer without the ZMod
        # contract (the stock AD5X, #658) binds its slot from the job at launch.
        native = printer.native_or_none
        if native is not None:
            # The slice's map can name a tool Orca's output never selects (a
            # support filament's tool when no support was generated, #867);
            # that entry is dropped here, not refused (#1305).
            native.finalize(output, None, state, mapping, drop_unused=True)
    elif printer.has_native_screen:
        finalize_zmod(output, filament['filament_colour'][0], state['spool']['material'], printer)
    _sub['finalize_s'] = time.monotonic() - _t
    result_path = folder / 'result.json'
    # The finalized G-code, read once for every read-only check below (#1153):
    # the post-slice guard, the vendor start-code check and the printer's own
    # refusals used to read the whole file once each. The printer's own last
    # rewrite (OpenCreator's per-print start overrides, #1490) works on this
    # same text and is written back only when it changed anything, so every
    # check still sees exactly the bytes the printer will get, with no extra read.
    _t = time.monotonic()
    final_text = output.read_text(errors='replace')
    _sub['read_s'] = time.monotonic() - _t
    printer_final = printer.finalize_output(final_text)
    if printer_final != final_text:
        output.write_text(printer_final)
        final_text = printer_final
    if getattr(printer, 'tool_based', False):
        # The toolhead picked for the job is the one the file prints with (#2230 P08/P12).
        _require_printed_tools(final_text, mapping or {'0': 1}, printer)
    # One traversal of the finalized text feeds the post-slice guard and the baseline check (#1779).
    # The baseline reuses it only while the file on disk is still the bytes that were scanned
    # (size and mtime unchanged); any other state re-reads the file as before.
    _scan_started = time.monotonic()
    gcode_scan = sg.scan_gcode(final_text)
    _sub['scan_s'] = time.monotonic() - _scan_started
    _t = time.monotonic()
    post_gate = post_slice(final_text, scan=gcode_scan, result_json=None if slicer != 'OrcaSlicer' else (result_path if result_path.is_file() else None),
                           bed=bed, filament_slots=int(printer.slot_count), tool_slots=tool_slots,
                           templates=templates, profile_paths=filament_paths,
                           envelope=printer.motion_envelope_mm)
    _sub['post_slice_s'] = time.monotonic() - _t
    # Each vendor runs only its own start code: e.g. no Klipper/ZMod macro reaches a Bambu Lab printer.
    if vendor is not None:
        for problem in start_code_problems(final_text, vendor):
            post_gate.block(problem)
    # Printer-specific refusals: the A1's vendor blocks, modal toolpath bounds, limits and hardware record.
    _t = time.monotonic()
    for problem in printer.gcode_problems(final_text, state):
        # A start-time accept token means nothing to a slice refusal (#1336): plain text here.
        from .material_accept import TOKEN
        post_gate.block(TOKEN.sub('', problem))
    # Timed on its own (#2147): the U1 guard grew to most of a large slice's Python time unseen.
    _sub['printer_guard_s'] = time.monotonic() - _t
    # Each model approves its own protected settings; a model without a baseline file keeps the shared one.
    _t = time.monotonic()
    baseline_kw = {} if printer.baseline_path is None else {'path': printer.baseline_path}
    # Reuse the scan only if the file still decodes to exactly the scanned text. Size and mtime
    # are not proof (a same-size rewrite can restore its timestamp), so compare the content.
    _same_bytes = sg.artifact_matches_text(output, final_text)
    baseline_gate = (sg.enforce_approved_baseline(output, scan=gcode_scan if _same_bytes else None, **baseline_kw)
                     if output.stat().st_size > 1000 else sg.Result())
    _sub['baseline_s'] = time.monotonic() - _t
    if baseline_gate.status == 'blocked':
        raise SliceFailure('Post-slice protected-settings guard blocked: ' + '; '.join(baseline_gate.blocked),
                           kind='guard')
    if baseline_gate.warnings:
        post_gate.warn(*baseline_gate.warnings)
    # Which registry rules this slice applied, for the conversion provenance's
    # governing rules (#1110): decided here, before the post-slice verdict, so a
    # rule outside its declared versions can refuse readiness.
    _source_family, _source_slicer_version, _source_format = author_settings.source_identity(project)
    _candidates = set()
    if _source_format != 'unknown':
        # The carry and the process assembly run for every project source.
        _candidates.update(('author-intent-allowlist', 'orca-enum-fallback',
                            'designer-lowered-speed-carry', 'gap-fill-default'))
    if _source_family == 'prusaslicer':
        # read() translates a PrusaSlicer project through each of these.
        _candidates.update(('prusa-key-translation', 'prusa-value-translation',
                            'prusa-support-threshold-zero-drop', 'prusa-ironing-translation',
                            'prusa-support-style-translation', 'prusa-wall-sequence-translation'))
    if _project_copy_converted:
        _candidates.update(('imported-auto-sentinel-normalization', 'imported-template-override',
                            'settings-id-validation', 'wipe-tower-bed-clamp',
                            'foreign-machine-key-removal', 'bed-type-replacement',
                            'preset-bookkeeping-clearing', 'override-restriction'))
        if _source_family == 'prusaslicer':
            _candidates.add('prusa-plate-adoption-seeding')
    if geometry.get('thin_feature_profile'):
        _candidates.add('arachne-flex-profile')
    if any('Tree Hybrid' in note for note in author_notes):
        _candidates.add('organic-tree-hybrid-conversion')
    if any('painted support' in note for note in author_notes):
        _candidates.add('painted-supports-enable-generation')
    if _range_clamped:
        _candidates.add('orca-range-error-clamp')
    if _bambu_widths_converted:
        _candidates.add('orca-percent-line-width-to-bambu-mm')
    # Phase C remap rules (#1110 C11): the geometry exports and the
    # adoption pass reached these decision points when the sliced package
    # carries the members they govern.
    if Path(source).suffix.lower() == '.3mf' and zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as _archive:
            _member_names = set(_archive.namelist())
            if _LAYER_RANGES in _member_names:
                _candidates.add('height-range-extruder-remap')
            if any(name.lower().endswith('.model')
                   and b'mmu_segmentation' in painted_geometry.read_member(_archive, name)
                   for name in _member_names):
                _candidates.add('mmu-segmentation-paint-translation')
            if 'Metadata/project_settings.config' in _member_names:
                _project = json.loads(_archive.read('Metadata/project_settings.config'))
                if isinstance(_project, dict) and (
                        'support_filament' in _project or 'support_interface_filament' in _project):
                    _candidates.add('support-designation-remap')
                if isinstance(_project, dict) and 'flush_volumes_matrix' in _project:
                    _candidates.add('flush-matrix-permutation')
    _destination_family = {'OrcaSlicer': 'orca', 'Bambu Studio': 'bambu_studio',
                           'Flash Studio': 'flash_studio'}.get(slicer)
    _destination_slicer_version = sg.slicer_version(generator)
    _governing_rules, _rules_outside = author_settings.governing_rules(
        _candidates, _source_family, _source_slicer_version,
        _destination_family, _destination_slicer_version)
    if _source_format != 'unknown':
        # #1110 requirements 5 and 6: a foreign project converted by a rule
        # whose declared versions do not cover this slice (an unknown version
        # included) is an unsupported combination, refused like any other
        # post-slice block. A plain STL or native job is never refused here.
        for problem in author_settings.version_conflict_problems(_rules_outside):
            post_gate.block(problem)
    if post_gate.status == 'blocked':
        raise SliceFailure('Post-slice guard blocked: ' + '; '.join(post_gate.blocked), kind='guard')
    warnings = gate.warnings + post_gate.warnings + baseline_gate.warnings
    # #722: surface (never change) authored values that conflict with this printer's
    # verified machine limits, when the source profile demonstrably names another printer.
    from .source_profile_warnings import (machine_identity, machine_limits,
                                           source_printer_label, source_profile_warnings)
    profile_warnings = source_profile_warnings(
        author, source_label=source_printer_label(author),
        target_label=getattr(printer, 'label', ''), limits=machine_limits(templates),
        aliases=machine_identity(templates))
    _slicer_s = sum(_slicer_runs)
    # Provenance is a record about the slice, never a reason to lose it:
    # malformed or unexpected project data must not fail a finished slice.
    try:
        _conversion_provenance = author_settings.conversion_provenance(
            project, destination_process, process, author, author_notes,
            destination_slicer_version=_destination_slicer_version,
            destination_profile=author_settings.destination_profile_identity(
                destination_process, templates),
            governing_rules=_governing_rules,
            rules_outside_declared_versions=_rules_outside,
            selected_reasons=selected_by)
    except Exception:
        _conversion_provenance = None
    if _conversion_provenance is not None:
        # The record is its own authoritative job artifact, written beside the
        # slice output it describes; JOB.json keeps the same record embedded
        # and names the artifact. A failed write never loses the slice.
        try:
            artifact_path = folder / author_settings.PROVENANCE_ARTIFACT
            _conversion_provenance['artifact'] = author_settings.PROVENANCE_ARTIFACT
            artifact_path.write_text(json.dumps(_conversion_provenance, indent=2) + '\n')
        except (OSError, ValueError):
            _conversion_provenance.pop('artifact', None)
    # Per-plate usage (#1525, #1110 criterion 3): the source plates this
    # artifact prints, by the plater_id the per-plate usage records key on.
    # A derived plate file (preserve_layout) is not the source, so its caller
    # names the plates; unknown stays None, never a guess.
    selected_plates = None
    if not preserve_layout:
        from .remap_integrity import sliced_plates
        selected_plates = sliced_plates(source, object_ids)
    _source_digest, _gcode_digest = digest(source), digest(output)
    _slicer_wait_s = slicer_gate.waited_s() - _gate_waited
    _python_s = max(0.0, time.monotonic() - _slice_started - _slicer_s - _slicer_wait_s)
    # Include unattributed postprocessing, retries and fallback setup. Measuring
    # the remainder keeps new work visible without changing any guard.
    _sub['other_s'] = max(0.0, _python_s - sum(_sub.values()))
    return output, {'tool_mapping': mapping, 'source_sha256': _source_digest, 'gcode_sha256': _gcode_digest,
                    'selected_plates': selected_plates,
                    # #952: the orca_begin -> orca_finalize_done interval, split. slicer_s is the
                    # subprocess time; python_s is everything else slice_model did (profile
                    # assembly, finalize, the post-slice guard reads).
                    'timing_s': {'slicer_s': round(_slicer_s, 3),
                                 'python_s': round(_python_s, 3),
                                 # Only an early slice that waited for its turn has this (#2329).
                                 **({'slicer_wait_s': round(_slicer_wait_s, 3)} if _slicer_wait_s else {}),
                                 'python_subphases_s': {k: round(v, 3) for k, v in _sub.items()}},
                    # The temperatures this artifact was sliced at, preserved so a
                    # later verify checks against them instead of re-resolving
                    # (a Spoolman outage at verify time would otherwise fall
                    # back to material defaults and refuse a sound file, P2-275).
                    'temperatures': dict(state['temps_c']),
                    'layer_temperatures': (state.get('temperature_resolution') or {}).get('layer_temperatures', {}),
                    **({'tool_temperatures': tool_temperatures} if tool_temperatures else {}),
                    'flow_provenance': state.get('_flow_provenance'),
                    'temperature_resolution': state.get('temperature_resolution'),
                    'build_plate': _plate,
                    'hardware_resolution': {
                        'nozzle_type': nozzle_type,
                        'nozzle_type_source': nozzle_type_source,
                        'nozzle_diameter_mm': nozzle_dia,
                        'nozzle_diameter_source': nozzle_dia_source,
                        'build_plate': _plate,
                        'build_plate_source': _plate_source,
                        **({'toolheads': _toolheads} if len(_toolheads) > 1 and any(
                            _th['nozzle_type'] != nozzle_type or _th['nozzle_diameter_mm'] != nozzle_dia
                            for _th in _toolheads) else {}),
                    },
                    'config_sha256': {str(p): digest(p) for p in configs}, 'geometry': geometry,
                    'slice_guard': {'status': 'warnings' if warnings else 'ok', 'warnings': warnings,
                                    'effective_settings': post_gate.effective_settings},
                    "slicer_command": command, "generator": generator, "slicer": slicer,
                    'fallback': fallback,
                    'author_process': {k: author[k] for k in PROCESS_KEYS if k in author},
                    # What the author's values became (#868): lowered speeds kept, enum fallbacks, painted
                    # supports, Tree Hybrid; and which project keys the private 3MF copy took from the job.
                    'author_notes': author_notes,
                    'conversion_provenance': _conversion_provenance,
                    'project_settings_rewritten': sorted(rewritten),
                    'source_profile_warnings': profile_warnings,
                    # Orca's own non-fatal findings (floating cantilever ...), read on success too.
                    **slice_warnings.provenance_fields(folder, process, supports),
                    'sanitized_author_settings': sanitized,
                    'offline_geometry_and_slicer': True}, configs


_orig_slice_model = slice_model


def _orca_slicing_rejected(folder: Path) -> bool:
    """True when Orca's result.json reports -100 'Failed slicing the model' (thin features under Classic walls)."""
    try:
        payload = json.loads((folder / 'result.json').read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return payload.get('return_code') == -100 and not _orca_conflict(folder)


def _orca_conflict(folder: Path) -> bool:
    """True when Orca's result.json reports its G-code path conflict (-101)."""
    try:
        payload = json.loads((folder / 'result.json').read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return 'G-code conflicts detected' in str(payload.get('error_string', ''))


def _failure_evidence(folder: Path, only: str | None = None, *, conflict: bool = False) -> dict:
    """The known-signature id and one safe sentence from a failed slice's logs (#817).

    Returned as SliceFailure keyword arguments. ``only`` limits the read to one
    log (the Orca log when Bambu Studio failed as the fallback, so a missing
    Bambu binary cannot hide why Orca failed). ``conflict`` is the caller's
    classification (a conflict Orca reported only on its CLI output): the
    object names are kept then too, not only when result.json names the
    conflict. Never raises: evidence is a courtesy and must not mask the
    slicer error.
    """
    folder = Path(folder)
    text, error, code = '', '', None
    try:
        payload = json.loads((folder / 'result.json').read_text())
        if isinstance(payload, dict):
            error, code = str(payload.get('error_string') or ''), payload.get('return_code')
    except (OSError, ValueError):
        logger.debug("Best-effort recovery from (OSError, ValueError)", exc_info=True)
    try:
        for log in ([folder / only] if only else sorted(folder.glob('*.log'))):
            text += log.read_text(errors='replace')[-20000:] + '\n'
    except OSError:
        logger.debug("Best-effort recovery from OSError", exc_info=True)
    evidence = slicer_evidence(text, error, code if type(code) is int else None)
    if conflict or _orca_conflict(folder):
        evidence['conflict_objects'] = _orca_conflict_objects(folder)
    return evidence


def _orca_failure_details(folder: Path) -> str:
    """Summarize result.json errors and named objects in Orca's debug log."""
    details = ''
    try:
        payload = json.loads((folder / 'result.json').read_text())
    except (OSError, json.JSONDecodeError):
        payload = {}
    if isinstance(payload, dict):
        error = payload.get('error_string')
        code = payload.get('return_code')
        if code is not None or error:
            details = f"; Orca return_code {code}: {error}"

    if _orca_conflict(folder):
        names = _orca_conflict_objects(folder)
        if names:
            details += '; conflicting objects: ' + ' and '.join(names)
    return details


def _orca_conflict_objects(folder: Path) -> tuple[str, ...]:
    """Extract names from Orca's debug log or our CLI capture, not arbitrary stderr."""
    names = {}
    for name in ('00000.log', 'orca.log'):
        try:
            with (folder / name).open(errors='replace') as log:
                for line in log:
                    match = re.search(r'conflicts? found between\s+(.+?)\s+and\s+(.+?)\s*\.?$', line, re.I)
                    if match:
                        for label in match.groups():
                            names.setdefault(label.strip(), None)
                    if len(names) >= 8:
                        return tuple(names)
        except OSError:
            logger.debug("Could not read Orca conflict names from %s", name, exc_info=True)
    return tuple(names)


def quantity_buttons(max_copies: int) -> list[int]:
    """Offer 1, 2, and the verified maximum when physically possible."""
    if max_copies <= 1:
        return [1]
    return sorted({1, min(2, max_copies), max_copies})


def _source_plate_count(source) -> int:
    """Count source plates named in a 3MF project; 0 when none are declared."""
    try:
        with zipfile.ZipFile(source) as archive:
            names = set(archive.namelist())
            ids = {int(m.group(1)) for n in names if (m := re.fullmatch(r'Metadata/plate_(\d+)\.(?:png|gcode)', n))}
            if 'Metadata/model_settings.config' in names:
                root = ET.fromstring(archive.read('Metadata/model_settings.config'))
                for plate in root.iter('plate'):
                    for meta in plate.iter('metadata'):
                        if meta.get('key') == 'plater_id' and meta.get('value') is not None:
                            ids.add(int(meta.get('value')))
            return len(ids)
    except (zipfile.BadZipFile, ET.ParseError, ValueError, OSError):
        return 0


def _fit_exclusion_polygon(state=None):
    """Read the job printer's polygon, not the split planner's rectangle cover.

    The job's printer is ``state['printer_model']`` when the caller names it
    (intake does, see prepared_intake._fit_state); otherwise the default
    printer, which is the only printer of a single-printer install (#1195).
    Failed lookup is unknown, never permission to ignore a declared exclusion.
    """
    try:
        model_key = (state or {}).get('printer_model') or settings.current()['printer'].get('model')
        model = printers.MODELS[model_key] if model_key else None
        facts = getattr(getattr(model, 'adapter', None), 'facts', None) or {}
        polygon = tuple(tuple(map(float, p)) for p in
                        (getattr(facts.get('bed_exclude_area'), 'value', None) or ()))
        if polygon and (len(polygon) < 3 or any(len(p) != 2 or not all(map(math.isfinite, p)) for p in polygon)):
            raise ValueError('invalid bed exclusion polygon')
        return polygon
    except Exception as exc:
        raise RuntimeError(f'cannot resolve printer bed exclusions for fit probe: {exc}') from exc


def _multi_plate_capacity(source: Path, state: dict, scale: float = 1.0, single_margin: float = 1.0) -> int:
    """Check if all plates in a multi-plate 3MF fit the bed bounds at `scale`."""
    bed = state.get('bed_mm', BED)
    exclusion_polygon = _fit_exclusion_polygon(state)
    try:
        from ..jobs import slice as jobs_slice
        from . import color_geometry as cg
        max_h = float(state.get('max_print_height_mm', MAX_HEIGHT_MM))
        eff_w = float(bed[0]) - 2 * single_margin
        eff_d = float(bed[1]) - 2 * single_margin
        manifest = jobs_slice.plate_manifest(source)
        with zipfile.ZipFile(source) as archive:
            for p in manifest.get('plates', []):
                ids = {str(o) for o in p.get('object_ids', [])}
                if not ids:
                    continue
                boxes = cg._world_bounds(archive, ids)
                if not boxes:
                    continue
                min_x = min(b[0][0] for b in boxes)
                max_x = max(b[0][1] for b in boxes)
                min_y = min(b[1][0] for b in boxes)
                max_y = max(b[1][1] for b in boxes)
                min_z = min(b[2][0] for b in boxes)
                max_z = max(b[2][1] for b in boxes)
                dx = (max_x - min_x) * scale
                dy = (max_y - min_y) * scale
                dz = (max_z - min_z) * scale
                if dz > max_h:
                    return 0
                fits = (dx <= eff_w and dy <= eff_d) or (dy <= eff_w and dx <= eff_d)
                if not fits:
                    return 0
                if exclusion_polygon:
                    from .split_fit import _exclusion_rectangles, _placement
                    feature = max(0.0, single_margin - SINGLE_COPY_EDGE_MM)
                    zones = [(x0 - feature, y0 - feature, x1 + feature, y1 + feature)
                             for x0, y0, x1, y1 in _exclusion_rectangles(exclusion_polygon)]
                    if _placement((dx, dy), float(bed[0]), float(bed[1]), single_margin, zones) is None \
                            and _placement((dy, dx), float(bed[0]), float(bed[1]), single_margin, zones) is None:
                        return 0
        return 1
    except Exception as exc:
        # An uninspectable plate is unknown, not "fits once": callers treat raises as probe failures.
        raise RuntimeError(f'multi-plate fit check cannot inspect {source}: {exc}') from exc


def orca_plate_capacity(source: Path, state: dict, spacing_mm: float = 10.0, edge_margin_mm: float | None = None,
                        scale: float = 1.0, copy_limit: int = 16, allow_rotations: bool = False,
                        rotation=None, supports: bool | None = None, brim_policy=None) -> int:
    """Return the Orca-confirmed copy count; probe failures raise and are never treated as no-fit.

    Copies keep ``MULTI_COPY_EDGE_MM`` from the bed edge; a lone copy only needs
    ``SINGLE_COPY_EDGE_MM`` (brim/skirt are off by default), so a model that fits once
    but not with multi-copy margins reports 1 instead of a false 0. Height is checked too.
    ``supports`` probes with the same support setting the slice will use (None: the 3MF
    author's setting, else off). Tree supports can double a part's footprint, so a probe
    without them over-reports copies.

    Orca never turns the part here unless ``allow_rotations`` is passed: the slice
    centers the part in the pose the probe was given and never applies a turn Orca's
    arrange found, so a probe that turned it reported a fit the slice then refused
    (a 231 x 74 mm part judged to fit a 220 mm bed). A turn that fits is found by
    ``fit_options`` and recorded on the job as an exact ``rotation``.
    """
    import tempfile
    source = Path(source)
    scale = float(scale)
    if not scale > 0:
        raise ValueError('scale must be greater than 0')
    copy_limit = int(copy_limit)
    if copy_limit < 1:
        raise ValueError('copy_limit must be at least 1')
    bed = state.get('bed_mm', BED)
    bed_x, bed_y = float(bed[0]), float(bed[1])
    max_h = float(state.get('max_print_height_mm', MAX_HEIGHT_MM))
    exclusion_polygon = _fit_exclusion_polygon(state)
    multi_margin = MULTI_COPY_EDGE_MM if edge_margin_mm is None else float(edge_margin_mm)
    single_margin = SINGLE_COPY_EDGE_MM if edge_margin_mm is None else float(edge_margin_mm)
    if brim_policy is not None:
        state = {**state, 'brim_policy': brim_policy}
    feature_edge = required_feature_edge(state)
    multi_margin += feature_edge
    single_margin += feature_edge

    rotation = _check_rotation(rotation)
    if rotation is not None:
        allow_rotations = False  # the chosen yaw is exact; Orca must not turn it again
    if source.suffix.lower() == '.3mf' and rotation is None:
        if _source_plate_count(source) > 1:
            return _multi_plate_capacity(source, state, scale=scale, single_margin=single_margin)
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        # Orca's arrange only sees each object's XY convex hull, and the probe exports a
        # project without slicing. A prism of that hull arranges identically, but loads in
        # seconds instead of minutes for dense meshes (683k triangles took ~2 min per probe).
        # The hull is cached per file + rotation, so scale/rotation retries skip the mesh.
        hull, z_min, z_max = _footprint(source, rotation)
        if len(hull) < 3:
            raise RuntimeError(f'Orca fit probe cannot determine capacity for {source}: degenerate footprint')
        hdr = b'fit probe convex hull prism'.ljust(80, b'\0')
        min_x, max_x = min(p[0] for p in hull), max(p[0] for p in hull)
        min_y, max_y = min(p[1] for p in hull), max(p[1] for p in hull)
        w = max_x - min_x
        d = max_y - min_y
        # A lone copy is the loosest case this probe can report (the multi-copy
        # path falls back to it), so the shortcut uses the single-copy edge and
        # the same 0.1 mm tolerance as the arranged-bounds check below: it may
        # only refuse what that check would refuse anyway.
        if ((z_max - z_min) * scale > max_h
                or (not allow_rotations and not fit_envelope_fits(
                    (w, d, z_max - z_min), (bed_x, bed_y), max_h,
                    margin_mm=max(0.0, single_margin - 0.1), scale=scale))):
            return 0  # Orca arrange does not enforce height or the authored XY envelope.

        scaled_w, scaled_d = w * scale, d * scale
        expand_mm = max(0.0, (spacing_mm - 2.0) / 2.0)
        sx = (scaled_w + 2 * expand_mm) / w if w > 0 else 1.0
        sy = (scaled_d + 2 * expand_mm) / d if d > 0 else 1.0
        cx, cy = (min_x + max_x) / 2.0, (min_y + max_y) / 2.0

        z_lo, z_hi = 0.0, (z_max - z_min) * scale  # rest on the bed like _place_triangles
        if z_hi - z_lo < 0.01:
            z_hi = z_lo + 0.01

        def write_stl(path, fx, fy, center=None):
            ox, oy = (center[0] - cx, center[1] - cy) if center else (0.0, 0.0)
            pts = [(cx + ox + (x - cx) * fx, cy + oy + (y - cy) * fy) for x, y in hull]
            n = len(pts)
            tris = []
            for i in range(1, n - 1):  # hull is CCW: bottom faces down, top faces up
                tris.append(((*pts[0], z_lo), (*pts[i + 1], z_lo), (*pts[i], z_lo)))
                tris.append(((*pts[0], z_hi), (*pts[i], z_hi), (*pts[i + 1], z_hi)))
            for i in range(n):
                a, b = pts[i], pts[(i + 1) % n]
                tris.append(((*a, z_lo), (*b, z_lo), (*b, z_hi)))
                tris.append(((*a, z_lo), (*b, z_hi), (*a, z_hi)))
            with open(path, 'wb') as out:
                out.write(hdr)
                out.write(struct.pack('<I', len(tris)))
                for tri in tris:
                    out.write(struct.pack('<12fH', 0, 0, 0, *(c for p in tri for c in p), 0))

        dilated_stl = tmp / 'dilated.stl'
        write_stl(dilated_stl, sx, sy)
        single_stl = tmp / 'single.stl'
        # A lone copy is sliced bed-centered (export_geometry -> _place_triangles),
        # so it is probed centered too. Orca's --arrange leaves a single object
        # where the source put it: a 3MF laid out for a larger bed then failed
        # the edge here although the slice would print it (#1911).
        # An exact rotation is also probed with no arrange: Orca's arrange pass
        # otherwise rejects diagonal hulls the slice path would print (about 1 mm per side).
        exact_single = rotation is not None and copy_limit == 1
        write_stl(single_stl, scale, scale, center=(bed_x / 2.0, bed_y / 2.0))
        m_base = json.loads(Path(TEMPLATES / 'machine.json').read_text())
        ppath = TEMPLATES / 'process.json'
        fpath = TEMPLATES / 'filament.json'
        probe_author = {}
        if source.suffix.lower() == '.3mf':
            try:
                with zipfile.ZipFile(source) as archive:
                    probe_author = json.loads(archive.read('Metadata/project_settings.config'))
            except (KeyError, OSError, ValueError, zipfile.BadZipFile):
                probe_author = {}
        if supports is None:
            supports = str(probe_author.get('enable_support', '0')) == '1'
        if supports:
            p_tmpl = json.loads(ppath.read_text())
            p_tmpl['enable_support'] = '1'
            # The footprint of the supports the job will slice with (#1373 review): the
            # designer's type and style where Orca accepts them, else the template's.
            for key in ('support_type', 'support_style'):
                value = probe_author.get(key)
                value = value[0] if isinstance(value, list) and value else value
                if value and not author_settings.invalid_enum(key, value):
                    p_tmpl[key] = value
            p_tmpl.setdefault('support_type', 'tree(auto)')
            ppath = tmp / 'process_supports.json'
            ppath.write_text(json.dumps(p_tmpl, indent=2))

        def machine_for(edge):
            m_tmpl = dict(m_base)
            m_tmpl['printable_area'] = [f"{edge}x{edge}", f"{bed_x - edge}x{edge}",
                                        f"{bed_x - edge}x{bed_y - edge}", f"{edge}x{bed_y - edge}"]
            if exclusion_polygon:
                # Orca's native machine exclusion format is a polygon chain.
                m_tmpl['bed_exclude_area'] = [f'{float(x):g}x{float(y):g}' for x, y in exclusion_polygon]
            path = tmp / f'machine_{edge}.json'
            path.write_text(json.dumps(m_tmpl, indent=2))
            return path

        def probe(stl, copies, edge, tag):
            arrange = '0' if exact_single and tag == 'single' else '1'
            probe_dir = tmp / f'probe_{tag}_{copies}'
            probe_dir.mkdir(exist_ok=True)
            cmd = [
                *ORCA_COMMAND,
                '--load-settings', f'{machine_for(edge)};{ppath}',
                '--load-filaments', str(fpath),
                '--allow-newer-file', '--clone-objects', str(copies),
                '--arrange', arrange, *(['--allow-rotations'] if allow_rotations else []), '--orient', '0',
                '--ensure-on-bed',
                '--outputdir', str(probe_dir),
                '--export-3mf', 'probe.3mf',
                str(stl)
            ]
            try:
                result = _spawn_slicer(cmd, timeout=120, cwd=probe_dir)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f'Orca fit probe timed out for {copies} copies') from exc
            p3mf = probe_dir / 'probe.3mf'
            if result.returncode != 0:
                raise RuntimeError(
                    f'Orca fit probe failed ({result.returncode}) for {copies} copies: '
                    f'{result.stderr.strip() or result.stdout.strip()}'
                )
            if not p3mf.is_file() or p3mf.stat().st_size == 0:
                raise RuntimeError(f'Orca fit probe produced no valid project for {copies} copies')
            try:
                with zipfile.ZipFile(p3mf) as z:
                    cfg = z.read('Metadata/model_settings.config').decode('utf-8', errors='ignore')
                    root = ET.fromstring(cfg)
            except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError) as exc:
                raise RuntimeError(f'Orca fit probe output is malformed for {copies} copies') from exc
            plate_count = sum(1 for item in root.iter('plate')
                              if any(meta.get('key') == 'plater_id' for meta in item.iter('metadata')))
            if plate_count != 1:
                return False
            try:
                arranged = export_geometry(p3mf, probe_dir / 'arranged.stl')
                bounds = arranged['build_bounds_mm']
                x_bounds, y_bounds = bounds[0], bounds[1]
            except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
                raise RuntimeError(f'Orca fit probe cannot inspect arranged bounds for {copies} copies') from exc
            tolerance = 0.1
            if exclusion_polygon:
                # Exporting a project is not slicing: independently refuse
                # arranged envelopes that overlap excluded space. This is
                # conservative for concave parts or separated copies.
                from .split_fit import _exclusion_rectangles
                reserve = required_feature_edge(state)
                if any(float(x_bounds[1]) + reserve > x0 and float(x_bounds[0]) - reserve < x1
                       and float(y_bounds[1]) + reserve > y0 and float(y_bounds[0]) - reserve < y1
                       for x0, y0, x1, y1 in _exclusion_rectangles(exclusion_polygon)):
                    return False
            return (
                float(x_bounds[0]) >= edge - tolerance and
                float(x_bounds[1]) <= bed_x - edge + tolerance and
                float(y_bounds[0]) >= edge - tolerance and
                float(y_bounds[1]) <= bed_y - edge + tolerance
            )

        required = required_feature_edge(state)
        edge = single_margin
        if copy_limit == 1:
            m_base['printable_area'] = [f"{edge}x{edge}", f"{bed_x - edge}x{edge}",
                                        f"{bed_x - edge}x{bed_y - edge}", f"{edge}x{bed_y - edge}"]
            return 1 if probe(single_stl, 1, edge, 'single') else 0
        # Multi-copy uses the independent 3 mm layout margin plus only feature extent.
        multi_edge = multi_margin
        eff_edge = max(0.0, multi_edge - expand_mm)
        eff_w = bed_x - 2 * multi_edge
        eff_d = bed_y - 2 * multi_edge
        max_possible = max(1, min(copy_limit, int(
            (eff_w * eff_d) / max(1.0, (scaled_w + spacing_mm) * (scaled_d + spacing_mm)) * 1.5
        ) + 1))
        if not probe(dilated_stl, 1, eff_edge, 'multi'):
            return 1 if probe(single_stl, 1, edge, 'single') else 0
        best = 1
        for c in range(2, max_possible + 1):
            if probe(dilated_stl, c, eff_edge, 'multi'):
                best = c
            else:
                break
        return best


def verified_scale_choices(source: Path, state: dict, brim_policy=None) -> list[float]:
    """Return three verified uniform scales, led by the smallest reduction that fits.

    Fast path: the analytic footprint/height bound for the authored orientation gives a
    0.1% precise candidate that one or two Orca probes confirm (instead of ~8 sequential
    probes). Unreadable geometry falls back to the whole-percent Orca binary search.
    """
    source = Path(source)
    try:
        tris = source_triangles(source)
    except Exception:
        tris = None
    if source.suffix.lower() == '.3mf':
        count = _source_plate_count(source)
        if count > 1:
            if not tris:
                return []  # Painted multi-plate fine fit search is deferred; keep intake probe budget bounded.
            if count > 4:
                return []  # Avoid quadratic per-plate export/probe work for large projects.
    if brim_policy is not None:
        state = {**state, 'brim_policy': brim_policy}
    if tris:
        bound = _orientation_bound(_unique_points(tris), state, IDENTITY_ROT, yaw_search=False)[0]
        if bound >= 1.0 and orca_plate_capacity(source, state, scale=1.0, copy_limit=1, brim_policy=brim_policy) > 0:
            return [1.0]
        maximum = _confirm_scale(lambda s: orca_plate_capacity(source, state, scale=s, copy_limit=1, brim_policy=brim_policy) > 0,
                                 min(bound, 0.999))
        if maximum is not None:
            return _scale_ladder(maximum)
    if orca_plate_capacity(source, state, scale=1.0, copy_limit=1, brim_policy=brim_policy) > 0:
        return [1.0]
    if orca_plate_capacity(source, state, scale=0.5, copy_limit=1, brim_policy=brim_policy) < 1:
        return []

    low, high = 50, 99
    while low < high:
        middle = (low + high + 1) // 2
        if orca_plate_capacity(source, state, scale=middle / 100.0, copy_limit=1, brim_policy=brim_policy) > 0:
            low = middle
        else:
            high = middle - 1
    return _scale_ladder(low / 100.0)


def _scale_ladder(maximum):
    """Minimum shrink, a medium size, and the smallest structurally safe size (50%)."""
    if maximum < 0.52:
        return []
    medium = 0.75 if maximum > 0.75 else round((maximum + 0.5) / 2, 2)
    if medium >= maximum:
        medium = round(maximum - 0.01, 3)
    return [round(maximum, 3), medium, 0.5]


def _confirm_scale(fits, bound, window=0.03):
    """Largest 0.1%-step scale <= the analytic bound that Orca confirms.

    Tries the bound first (usually right), then bisects the window below it
    (~5 probes), then falls back to coarse 1% steps down to 50%. Orca occasionally
    aborts on a specific scale (boost bad_rational); retry once, then
    propagate failure rather than interpreting an unknown probe as no fit.
    """
    def safe(scale):
        for attempt in range(2):
            try:
                return fits(scale)
            except RuntimeError:
                if attempt:
                    raise

    hi = int(bound * 1000)
    if hi < 500:
        return None
    if safe(hi / 1000.0):
        return hi / 1000.0
    lo = max(500, hi - int(window * 1000))
    if not safe(lo / 1000.0):
        step = lo - 10
        while step >= 500:
            if safe(step / 1000.0):
                lo, hi = step, step + 10
                break
            step -= 10
        else:
            return None
    while hi - lo > 1:  # invariant: lo fits, hi does not
        middle = (lo + hi) // 2
        if safe(middle / 1000.0):
            lo = middle
        else:
            hi = middle
    return lo / 1000.0


def largest_fitting_scale(source, state, ceiling, **probe_kw):
    """Largest 0.1%-step scale below ``ceiling`` at which one copy fits, or None.

    ``ceiling`` is a size already known not to fit, so it is never re-probed;
    the search starts at the largest whole 0.1% step below it, finds the
    largest fitting 1% step down to the 50% floor (the same floor the fit
    ladder uses), then refines the fitting window to 0.1%. The floor itself
    is in range: a model that only fits just above 50% still gets its offer.
    Probe keys (rotation, supports, copy_limit, brim_policy) pass through to
    orca_plate_capacity, so the answer is for the same layout the caller
    just refused.

    The 1% steps are bisected rather than walked (about 6 probes instead of
    up to 54), which gives the same step as a top-down walk whenever fit
    shrinks monotonically with scale. Arrangement can be nondeterministic
    right at the boundary, so the step above the bisected answer is probed
    a second time; if it fits after all, the search walks up from there one
    1% step at a time until a step fails, as the walk would have.

    A probe that raises RuntimeError twice raises: a slicer failure is never
    reported as "does not fit".
    """
    top = math.floor((float(ceiling) - 1e-9) * 1000)
    if top < 500:
        return None

    def fits(step):
        try:
            return orca_plate_capacity(source, state, scale=step / 1000.0, **probe_kw) > 0
        except RuntimeError:  # one retry: Orca occasionally aborts on a specific scale
            return orca_plate_capacity(source, state, scale=step / 1000.0, **probe_kw) > 0

    if fits(top):
        return top / 1000.0
    coarse = top - top % 10
    if coarse == top:
        coarse -= 10
    if coarse < 500:
        return None
    # Bisect the 1% grid 500..coarse. Invariant: grid index lo fits (or is the
    # virtual index -1 below the floor), index hi does not (hi = n is the step
    # just under ``top``'s 1% bucket, which ``top`` failing already rules out).
    n = (coarse - 500) // 10 + 1
    lo, hi = -1, n
    while hi - lo > 1:
        middle = (lo + hi) // 2
        if fits(500 + middle * 10):
            lo = middle
        else:
            hi = middle
    if lo < 0:
        return None
    found = 500 + lo * 10
    # Confirm the step above really fails; if it fits on this second look,
    # walk up 1% at a time to the last fitting step below ``top``.
    while found + 10 < top and fits(found + 10):
        found += 10
    lo, hi = found, min(found + 10, top)  # lo fits; hi was probed and does not
    while hi - lo > 1:
        middle = (lo + hi) // 2
        if fits(middle):
            lo = middle
        else:
            hi = middle
    return lo / 1000.0


def largest_fitting_fraction(source, state, unit_factor, **probe_kw):
    """Largest fraction (50%-100%, 0.1% steps) of a unit-scaled size that fits, or None.

    For a size reached through a unit conversion (an inch-confirmed STL
    prints at ``unit_factor`` x its authored size): the fraction is of the
    converted size, and each probe runs at ``unit_factor * fraction``, so
    the 50% floor is half the converted size — not half the authored file,
    which is what largest_fitting_scale's absolute floor would mean here.
    """
    def fits(fraction):
        return orca_plate_capacity(source, state, scale=float(unit_factor) * fraction,
                                   **probe_kw) > 0

    return _confirm_scale(fits, 1.0)


def scale_label(scale):
    """98.6% / 75% style label: one decimal only when the scale is not a whole percent."""
    pct = round(float(scale) * 100, 1)
    return f'{pct:.1f}'.rstrip('0').rstrip('.') + '%'


# ---- Orientation search: offer rotated alternatives whenever a model does not fit as authored.

IDENTITY_ROT = [1, 0, 0, 0, 1, 0, 0, 0, 1]
# Map each model axis to "up" (Z). Upside-down Z is never a fit improvement, so it is omitted.
UP_AXES = {
    '+Y': ('Rotate 90° on X', [1, 0, 0, 0, 0, -1, 0, 1, 0]),
    '-Y': ('Rotate 90° on X', [1, 0, 0, 0, 0, 1, 0, -1, 0]),
    '+X': ('Rotate 90° on Y', [0, 0, -1, 0, 1, 0, 1, 0, 0]),
    '-X': ('Rotate 90° on Y', [0, 0, 1, 0, 1, 0, -1, 0, 0]),
}
SUPPORT_THRESHOLD_NZ = -0.866  # faces within 30° of a horizontal ceiling (process.json threshold 30°)


def support_threshold_nz(source=None):
    """The overhang threshold, as a face normal Z, the job's slice will use (#1373 review).

    The designer's ``support_threshold_angle`` when the project sets one (it is a kept
    setting, so the slice uses it), else the template's 30 degrees.
    """
    try:
        if source is not None and str(source).lower().endswith('.3mf'):
            with zipfile.ZipFile(source) as archive:
                author = json.loads(archive.read('Metadata/project_settings.config'))
            angle = author.get('support_threshold_angle')
            angle = angle[0] if isinstance(angle, list) and angle else angle
            angle = float(str(angle).strip())
            if 0 < angle < 90:
                return -math.cos(math.radians(angle))
    except Exception:  # noqa: BLE001 - an unreadable project uses the template's threshold
        logger.debug("Best-effort recovery from Exception", exc_info=True)
    return SUPPORT_THRESHOLD_NZ


def _matmul(a, b):
    return [sum(a[r * 3 + k] * b[k * 3 + c] for k in range(3)) for r in range(3) for c in range(3)]


def _yaw(degrees):
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return [c, -s, 0, s, c, 0, 0, 0, 1]


# [[triangles, point list or None, point array or None]]: the one model being
# fitted right now. Each form is built on first use from the other (#1790): the
# placement report of a large indexed mesh only ever needs the array.
_POINTS_CACHE: list = []


def _points_entry(tris):
    if _POINTS_CACHE and _POINTS_CACHE[0][0] is tris:
        return _POINTS_CACHE[0]
    if isinstance(tris, IndexedTriangles):
        entry = [tris, None, _unique_indexed_points(tris)]
    else:
        entry = [tris, list({p for tri in tris for p in tri}), None]
    _POINTS_CACHE[:] = [entry]
    return entry


def _unique_points(tris):
    """Deduplicated vertices, shared (do not mutate). One fit search asks for these
    several times for the same cached mesh, so the last answer is kept."""
    entry = _points_entry(tris)
    if entry[1] is None:
        points = []
        for start in range(0, len(entry[2]), 8192):
            points.extend(tuple(row) for row in entry[2][start:start + 8192].tolist())
        entry[1] = points
    return entry[1]


def _unique_points_array(tris):
    """``_unique_points(tris)`` as an (N, 3) float64 array: same values, same order (#1790)."""
    entry = _points_entry(tris)
    if entry[2] is None:
        from .placement_numpy import points_array
        entry[2] = points_array(entry[1])
    return entry[2]


def _points_array(points):
    """An ``_unique_points`` list as its (N, 3) array (the cached one when it is the cached list)."""
    if _POINTS_CACHE and _POINTS_CACHE[0][1] is points:
        return _unique_points_array(_POINTS_CACHE[0][0])
    from .placement_numpy import points_array
    return points_array(points)


def _unique_indexed_points(tris):
    """The vertices referenced by at least one face, deduplicated by value and sorted
    by (x, y, z): the set the legacy comprehension builds, without expanding faces,
    in ``np.unique(..., axis=0)`` order."""
    import numpy as np
    referenced = np.zeros(len(tris.vertices), dtype=bool)
    referenced[tris.faces.ravel()] = True
    from .placement_numpy import unique_rows
    return unique_rows(tris.vertices[referenced])


def _drop_interior(points):
    """Drop points strictly inside the octagon of the eight directional extremes.

    A point strictly inside a polygon whose corners are input points can never be
    a hull vertex, so the hull is unchanged. Dense meshes shed most of their
    vertices here, which keeps the pure-Python chain below short.
    """
    try:
        import numpy as np
        arr = np.asarray(points, dtype=float)
        if arr.ndim != 2 or arr.shape[1] != 2:
            return points
        corners = []
        for k in range(8):
            angle = math.radians(45 * k)
            corner = arr[int(np.argmax(arr[:, 0] * math.cos(angle) + arr[:, 1] * math.sin(angle)))]
            if not corners or not np.array_equal(corners[-1], corner):
                corners.append(corner)
        if len(corners) < 3:
            return points
        span = float(np.ptp(arr)) or 1.0
        inside = np.ones(len(arr), dtype=bool)
        for i, a in enumerate(corners):
            b = corners[(i + 1) % len(corners)]
            edge = (b[0] - a[0]) * (arr[:, 1] - a[1]) - (b[1] - a[1]) * (arr[:, 0] - a[0])
            inside &= edge > 1e-9 * span * span
        keep = arr[~inside]
        # Corners may be in either winding; only trust the prune when it removed
        # points and left a real polygon behind.
        return [tuple(row) for row in keep.tolist()] if 3 <= len(keep) < len(arr) else points
    except Exception:
        return points


def _hull(points):
    if len(points) > 4096:
        points = _drop_interior(points)
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts
    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def resolved_travel_sweep(state):
    """Conservative XY radius for resolved hop settings; Normal Lift sweeps zero."""
    resolved = state.get('resolved_hop_types') or state.get('filament_z_hop_types') or state.get('z_hop_types')
    if not resolved:
        # AD5X/stock machine templates resolve to Normal Lift; retain safe behavior
        # if the runtime state does not carry per-slot resolved settings yet.
        try:
            machine = json.loads((printers.current().templates_dir() / 'machine.json').read_text())
        except Exception:
            machine = {}
        resolved = machine.get('z_hop_types') or ['Normal Lift']
    if isinstance(resolved, dict):
        resolved = list(resolved.values())
    elif not isinstance(resolved, (list, tuple)):
        resolved = [resolved] if resolved else ['Normal Lift']
    if all(str(kind).strip().lower() in ('normal lift', 'normal') for kind in resolved):
        return 0.0
    try:
        machine = json.loads((printers.current().templates_dir() / 'machine.json').read_text())
    except Exception:
        machine = {}
    z_hop = float(state.get('z_hop', (machine.get('z_hop') or [0.4])[0]))
    slope = float(state.get('travel_slope', (machine.get('travel_slope') or [3.0])[0]))
    return z_hop / math.tan(math.radians(slope)) / (2 * math.pi)


def required_feature_edge(state, brim_policy=None):
    """Edge budget = explicit brim extent + resolved travel sweep."""
    policy = brim_policy or state.get('brim_policy') or {}
    # Orca brim_type options include brim_ears and outer_and_inner; both
    # create a brim whose declared width consumes bed clearance.
    brim = float(policy.get('width_mm', 0)) if policy.get('type') in (
        'outer_only', 'brim_ears', 'outer_and_inner', 'inner_only') else 0.0
    return brim + resolved_travel_sweep(state)


def _usable(state, single=True):
    bed = state.get('bed_mm', BED)
    margin = SINGLE_COPY_EDGE_MM if single else MULTI_COPY_EDGE_MM
    edge = margin + required_feature_edge(state)
    return (float(bed[0]) - 2 * edge, float(bed[1]) - 2 * edge,
            float(state.get('max_print_height_mm', MAX_HEIGHT_MM)))


def _orientation_bound(points, state, rotation, yaw_search=True):
    """Largest uniform scale (<=1) at which ``rotation`` (+ best yaw) fits one copy; returns
    (scale, yaw_degrees, dims_mm_at_full_size)."""
    eff_w, eff_d, max_h = _usable(state)
    hull, height = _orientation_hull(points, rotation)
    def footprint(deg):
        c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
        xs = [c * x - s * y for x, y in hull]
        ys = [s * x + c * y for x, y in hull]
        return max(xs) - min(xs), max(ys) - min(ys)
    def fit(deg):
        w, d = footprint(deg)
        xy = min(eff_w / w if w else 9, eff_d / d if d else 9)
        # When height binds, every yaw ties on scale: prefer the most XY clearance.
        return (round(min(xy, max_h / height if height else 9), 4), xy)
    best = 0.0
    if yaw_search:
        best = max((step * 1.0 for step in range(180)), key=fit)
        best = max((best + tenth / 10.0 for tenth in range(-10, 11)), key=fit)
    w, d = footprint(best)
    scale = min(eff_w / w if w else 9, eff_d / d if d else 9, max_h / height if height else 9)
    return min(1.0, scale), round(best % 180, 1), [round(w, 1), round(d, 1), round(height, 1)]


_FACE_CACHE: dict = {}


def _faces(tris):
    """Per-triangle (area, unit normal, vertices), computed once per mesh object."""
    hit = _FACE_CACHE.get(id(tris))
    if hit is None or hit[0] is not tris:
        faces = []
        for a, b, c in tris:
            u = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
            v = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
            n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
            length = math.sqrt(n[0] ** 2 + n[1] ** 2 + n[2] ** 2)
            if length:
                faces.append((length / 2, n[0] / length, n[1] / length, n[2] / length, a, b, c))
        _FACE_CACHE.clear()
        hit = _FACE_CACHE[id(tris)] = (tris, faces)
    return hit[1]


def _surface_stats_indexed(tris, rotation, threshold_nz=SUPPORT_THRESHOLD_NZ):
    """Batched twin of _surface_stats for large indexed meshes.

    Mirrors the scalar path exactly in structure: zero-length faces are
    excluded everywhere (including the floor), the floor is the minimum
    rotated Z over kept faces' points, and a kept face counts as contact when
    its rotated unit normal Z is below the support threshold and its highest
    point is within 0.3 mm of the floor, else as overhang.
    """
    import numpy as np
    r6, r7, r8 = (float(v) for v in rotation[6:9])
    vertices, faces = tris.vertices, tris.faces

    def chunks():
        for start in range(0, len(faces), 8192):
            pts = vertices[faces[start:start + 8192].ravel()].reshape((-1, 3, 3))
            a, b, c = pts[:, 0], pts[:, 1], pts[:, 2]
            u = (b[:, 0] - a[:, 0], b[:, 1] - a[:, 1], b[:, 2] - a[:, 2])
            v = (c[:, 0] - a[:, 0], c[:, 1] - a[:, 1], c[:, 2] - a[:, 2])
            n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
            length = np.sqrt(n[0] ** 2 + n[1] ** 2 + n[2] ** 2)
            rz = r6 * pts[:, :, 0] + r7 * pts[:, :, 1] + r8 * pts[:, :, 2]
            yield pts, n, length, rz

    floor = math.inf
    for _, _, length, rz in chunks():
        kept = length > 0
        if np.any(kept):
            floor = min(floor, float(rz[kept].min()))
    if floor == math.inf:
        raise ValueError('min() arg is an empty sequence')
    contact = overhang = 0.0
    for _, n, length, rz in chunks():
        kept = length > 0
        if not np.any(kept):
            continue
        safe_length = np.where(kept, length, 1.0)
        rnz = (r6 * (n[0] / safe_length) + r7 * (n[1] / safe_length)
               + r8 * (n[2] / safe_length))
        facing = kept & (rnz < threshold_nz)
        if not np.any(facing):
            continue
        area = length / 2
        top = rz.max(axis=1)
        contact += float(np.sum(area[facing & (top - floor < 0.3)]))
        overhang += float(np.sum(area[facing & ~(top - floor < 0.3)]))
    return contact, overhang


def _surface_stats(tris, rotation, threshold_nz=SUPPORT_THRESHOLD_NZ):
    """(bed contact area, unsupported overhang area) in mm² for an orientation."""
    if isinstance(tris, IndexedTriangles) and len(tris) >= 32768:
        return _surface_stats_indexed(tris, rotation, threshold_nz)
    r6, r7, r8 = (float(v) for v in rotation[6:9])
    faces = _faces(tris)
    floor = min(r6 * p[0] + r7 * p[1] + r8 * p[2] for f in faces for p in f[4:])
    contact = overhang = 0.0
    for area, nx, ny, nz, a, b, c in faces:
        # Rotating the mesh rotates its normals by the same matrix: only rotated nz matters.
        if r6 * nx + r7 * ny + r8 * nz < threshold_nz:
            top = max(r6 * p[0] + r7 * p[1] + r8 * p[2] for p in (a, b, c))
            if top - floor < 0.3:
                contact += area
            else:
                overhang += area
    return contact, overhang


def _euler_xyz(rotation):
    """Return deterministic XYZ Euler angles for a row-major rigid matrix."""
    r = rotation
    y = math.asin(max(-1.0, min(1.0, r[2])))
    if abs(math.cos(y)) > 1e-9:
        x, z = math.atan2(-r[5], r[8]), math.atan2(-r[1], r[0])
    else:
        x, z = math.atan2(r[7], r[4]), 0.0
    return [round(math.degrees(v), 3) for v in (x, y, z)]


# From this many points (or hull points times yaws) the placement loops run on
# arrays (placement_numpy, #1790). Below it the scalar loops are as fast and stay
# the oracle; tests/pipeline/test_placement_numpy.py moves it to force either path.
PLACEMENT_NUMPY_MIN_POINTS = 4096


def _orientation_hull(points, rotation):
    """(XY hull, Z extent) of ``points`` (a point list or its array) rotated by ``rotation``."""
    if len(points) >= PLACEMENT_NUMPY_MIN_POINTS:
        from . import placement_numpy
        array = points if isinstance(points, placement_numpy.np.ndarray) else _points_array(points)
        return placement_numpy.orientation(array, rotation)
    if not isinstance(points, list):
        points = [tuple(row) for row in points.tolist()]
    rotated = [_rotate(p, rotation) for p in points]
    zs = [p[2] for p in rotated]
    return _hull([(p[0], p[1]) for p in rotated]), max(zs) - min(zs)


def _yaw_extents(hull, yaws):
    """[(X extent, Y extent)] of an XY hull turned by each bed yaw (degrees)."""
    if len(hull) * len(yaws) >= PLACEMENT_NUMPY_MIN_POINTS:
        from . import placement_numpy
        return placement_numpy.yaw_extents(hull, yaws)
    found = []
    for yaw in yaws:
        ym = _yaw(yaw)
        moved = [(ym[0]*x + ym[1]*y, ym[3]*x + ym[4]*y) for x, y in hull]
        found.append((max(p[0] for p in moved) - min(p[0] for p in moved),
                      max(p[1] for p in moved) - min(p[1] for p in moved)))
    return found


def placement_candidates(path_or_triangles, printer_model=None, bed_mm=None, max_z_mm=None):
    """Pure offline placement report; never invokes OrcaSlicer or printer services."""
    tris = source_triangles(path_or_triangles) if isinstance(path_or_triangles, (str, Path)) else path_or_triangles
    if not tris:
        raise ValueError('placement report requires non-empty triangles')
    if isinstance(tris, IndexedTriangles):
        points = _unique_points_array(tris)
        if len(points) < PLACEMENT_NUMPY_MIN_POINTS:
            points = _unique_points(tris)
    else:
        points = _unique_points(tris)
    if len(points) >= PLACEMENT_NUMPY_MIN_POINTS:
        import numpy as np
        finite = bool(np.isfinite(points if isinstance(points, np.ndarray) else _points_array(points)).all())
    else:
        finite = all(math.isfinite(component) for point in points for component in point)
    if not finite:
        raise ValueError('placement report requires finite mesh coordinates')
    bed = tuple(float(v) for v in (bed_mm or BED))
    height_limit = float(max_z_mm if max_z_mm is not None else MAX_HEIGHT_MM)
    if len(bed) != 2 or not all(math.isfinite(v) for v in (*bed, height_limit)) or min(*bed, height_limit) <= 0:
        raise ValueError('bed_mm and max_z_mm must be positive dimensions')
    rows = []
    orientations = [('Upright', 'identity', IDENTITY_ROT)]
    orientations.extend((name, axis, matrix) for axis, (name, matrix) in UP_AXES.items())
    for name, axis, matrix in orientations:
        hull, z_extent = _orientation_hull(points, matrix)
        yaw_set = {0.0, 45.0, 90.0}
        for i, a in enumerate(hull):
            b = hull[(i + 1) % len(hull)]
            edge = round(math.degrees(math.atan2(b[1]-a[1], b[0]-a[0])) % 90.0, 6)
            yaw_set.add(edge)
            # The inverse rotations align an already-rotated footprint with
            # the bed axes (P2-49): -edge turns this edge back to 0 degrees,
            # and its quarter turn (90 - edge) aligns it with the other axis
            # instead — the fitting one on a rectangular bed. The positive
            # angle alone rotates the edge farther from both axes.
            yaw_set.add(round(-edge, 6))
            yaw_set.add(round(90.0 - edge, 6))
        yaws = sorted(yaw_set)
        # Yaw is about Z, so XY extents come from the 2D hull alone and Z is unchanged.
        for yaw, (width, depth) in zip(yaws, _yaw_extents(hull, yaws), strict=True):
            rot = _matmul(_yaw(yaw), matrix)
            dims = [width, depth, z_extent]
            mx, my, mz = bed[0]-dims[0], bed[1]-dims[1], height_limit-dims[2]
            euler = _euler_xyz(rot)
            rows.append({'label': name, 'axis': axis, 'rx_deg': euler[0], 'ry_deg': euler[1], 'rz_deg': euler[2],
                         # All three reported angles describe the row's matrix
                         # (P2-50); the bed yaw that produced it is its own
                         # field, used for candidate lookup and ranking.
                         'yaw_deg': round(yaw, 3),
                         'footprint_mm': [round(v, 3) for v in dims], 'margin_x_mm': round(mx, 3),
                         'margin_y_mm': round(my, 3), 'margin_z_mm': round(mz, 3),
                         'min_bed_margin_mm': round(min(mx, my, mz), 3),
                         'fits_bed': dims[0] <= bed[0] and dims[1] <= bed[1] and dims[2] <= height_limit,
                         'diagonal_gain_mm': 0.0, 'rotation': [round(v, 9) for v in rot]})
    cardinals = {}  # the first yaw-0 row per axis, as a scan of ``rows`` finds it
    for row in rows:
        if row['yaw_deg'] == 0.0:
            cardinals.setdefault(row['axis'], row)
    for row in rows:
        cardinal = cardinals.get(row['axis'], row)
        row['diagonal_gain_mm'] = round(max(0.0, cardinal['footprint_mm'][0]-row['footprint_mm'][0],
                                               cardinal['footprint_mm'][1]-row['footprint_mm'][1]), 3)
    rows.sort(key=lambda r: (not r['fits_bed'], 0 if r['axis']=='identity' and r['fits_bed'] else 1,
                             -r['min_bed_margin_mm'], r['footprint_mm'][2], r['label'], r['axis'], r['yaw_deg']))
    for rank, row in enumerate(rows, 1):
        row['rank'] = rank
        row['printer_model'] = printer_model
    return rows


def rotation_alternatives(source: Path, state: dict, authored_max: float = 0.0, limit: int = 2) -> list[dict]:
    """Rotated orientations that print larger than the authored orientation can.

    Each result is Orca-verified for one copy and carries an exact rigid rotation matrix
    (axis change plus the best bed yaw) for slicing, a 0.1% precise maximum scale, the
    resulting size, and whether new overhangs likely need supports.
    """
    import tempfile
    source = Path(source)
    if source.suffix.lower() == '.3mf' and _source_plate_count(source) > 1:
        return []  # multi-plate projects are split/merged by the planner, never re-oriented
    tris = source_triangles(source)
    points = _unique_points(tris)
    threshold = support_threshold_nz(source)
    _, authored_overhang = _surface_stats(tris, IDENTITY_ROT, threshold)
    candidates: list[dict] = []
    # Same model, turned on the bed (yaw only): no new overhangs.
    scale, yaw, dims = _orientation_bound(points, state, IDENTITY_ROT)
    # A quarter turn is not redundant on rectangular printable areas.
    if yaw != 0.0 and scale > authored_max + 0.004:
        candidates.append({'name': f'Turn {round(yaw)}° on the bed', 'axis': '+Z', 'rotation': _yaw(yaw),
                           'bound': scale, 'dims_full_mm': dims, 'supports': False})
    for axis_pair in (('+Y', '-Y'), ('+X', '-X')):
        options = []
        for axis in axis_pair:
            name, up = UP_AXES[axis]
            contact, overhang = _surface_stats(tris, up, threshold)
            options.append((contact, -overhang, axis, name, up, overhang))
        contact, _, axis, name, up, overhang = max(options)
        scale, yaw, dims = _orientation_bound(points, state, up)
        if scale <= authored_max + 0.004:
            continue
        needs = overhang > authored_overhang * 1.5 + 100.0
        if small_contact(contact, dims[0] * dims[1]):
            # The 5 mm brim this orientation will print with takes bed from it too.
            brim_state = {**state, 'brim_policy': {'type': 'outer_only', 'width_mm': ORIENTATION_BRIM_MM}}
            scale, yaw, dims = _orientation_bound(points, brim_state, up)
            if scale <= authored_max + 0.004:
                continue
            brim = True
        else:
            brim = False
        candidates.append({'name': name, 'axis': axis, 'rotation': _matmul(_yaw(yaw), up), 'bound': scale,
                           'dims_full_mm': dims, 'supports': needs, 'bed_contact_mm2': round(contact),
                           'overhang_mm2': round(overhang), 'brim': brim})
    # An envelope is not a placement: equal dimensions can hide different
    # contact faces, hulls and support geometry. Only identical transforms are
    # redundant; independently verify every distinct rigid placement.
    unique: list[dict] = []
    for row in candidates:
        if any(all(abs(a - b) < 1e-9 for a, b in zip(u['rotation'], row['rotation']))
               and u['supports'] == row['supports'] for u in unique):
            continue
        unique.append(row)
    candidates = unique
    if not candidates:
        return []
    verified = []
    # Sequential on purpose: concurrent flatpak Orca runs collide (exit 243).
    # The rotation goes straight to the probe, which uses the cached rotated hull
    # instead of writing and re-reading a dense rotated mesh per orientation.
    for row in candidates:
        brim_policy = ({'type': 'outer_only', 'width_mm': ORIENTATION_BRIM_MM} if row.get('brim') else None)
        fits = lambda s, rot=row['rotation'], sup=bool(row['supports']), bp=brim_policy: orca_plate_capacity(
            source, state, scale=s, copy_limit=1, allow_rotations=False, rotation=rot, supports=sup,
            brim_policy=bp) > 0
        verified.append(_confirm_scale(fits, row['bound']))
    results = []
    for row, scale in zip(candidates, verified):
        if scale is None or scale <= authored_max:
            continue
        row = dict(row, scale=scale, full_size=scale >= 1.0,
                   dims_mm=[round(v * scale, 1) for v in row['dims_full_mm']])
        row['rotation'] = [round(v, 9) for v in row['rotation']]
        row['brim'] = bool(row.get('brim'))  # decided with the bound above: its width is already budgeted
        extras = [x for x, on in (('supports', row['supports']), ('brim', row['brim'])) if on]
        row['label'] = (f"{row['name']}, {'full size' if scale >= 1.0 else scale_label(scale)}"
                        + (f" (needs {' + '.join(extras)})" if extras else ''))
        results.append(row)
    # At equal verified scale/support requirements, preserve the authored contact face.
    results.sort(key=lambda r: (-r['scale'], r['supports'], r['axis'] != '+Z'))
    return results[:limit]


ORIENTATION_BRIM_MM = 5.0


def small_contact(contact_mm2, footprint_mm2):
    """A tall part on a sliver of bed needs a brim so it does not topple."""
    return contact_mm2 is not None and (contact_mm2 < 400 or contact_mm2 < 0.05 * footprint_mm2)


def authored_needs_brim(source: Path) -> bool:
    """Whether the model as authored stands on too little bed to print without a brim.

    A wide, flat base does not need one, and a tight-fit brim would only take bed
    from it. Anything that cannot be measured answers True (the old behavior:
    try the widest brim that fits).
    """
    try:
        tris = source_triangles(source)
        if not tris:
            return True
        points = _unique_points(tris)
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        contact, _ = _surface_stats(tris, IDENTITY_ROT, support_threshold_nz(source))
        return small_contact(contact, (max(xs) - min(xs)) * (max(ys) - min(ys)))
    except Exception:
        return True


def fit_options(source: Path, state: dict, brim_override=None) -> dict:
    """Everything the intake needs after a no-fit, in one worker call.

    ``scales``: verified authored-orientation ladder (may be empty).
    ``rotations``: Orca-verified rotated orientations that print larger than the
    best authored scale (stood upright etc.), each with supports/brim warnings.
    ``state['fit_rearrange_checked']`` skips the one-plate rearrangement probe
    when the caller already ran its own (intake's ``model_job.full_size_one_plate``).
    """
    source = Path(source)
    # Tight fits must not inherit auto_brim: choose a fitting explicit policy.
    # An operator override is authoritative and its width is included in clearance.
    requested = brim_override if brim_override is not None else state.get('brim_override')
    no_brim = {'type': 'no_brim', 'width_mm': 0.0, 'label': 'No brim'}
    if requested is not None:
        policies = [{'type': 'outer_only', 'width_mm': float(requested), 'label': f'Outer-only brim, {float(requested):g} mm'}]
    elif not authored_needs_brim(source):
        policies = [no_brim]  # wide flat base: a brim would only shrink the part
    else:
        policies = ([{'type': 'outer_only', 'width_mm': w, 'label': f'Outer-only brim, {w:g} mm'} for w in (3.0, 2.0, 1.0)]
                    + [no_brim])
    policy = policies[-1]
    scales = []
    for candidate in policies:
        candidate_scales = verified_scale_choices(source, state, brim_policy=candidate)
        if candidate_scales:
            policy, scales = candidate, candidate_scales
            break
    try:
        # Explicit operator brim clearance applies to every candidate, including yaw.
        rotation_state = {**state, 'brim_policy': policies[0]} if requested is not None else state
        rotations = rotation_alternatives(source, rotation_state, authored_max=scales[0] if scales else 0.0)
    except (RuntimeError, ValueError, OSError) as exc:
        return {'scales': scales, 'rotations': [], 'rotation_error': str(exc)}
    result = {'scales': scales, 'rotations': rotations,
              # The policy is the one the winning scale was verified under,
              # however close to full size that scale is: intake stores it
              # and the slice applies it, so dropping it for a near-full-size
              # option would silently change the brim the job was offered
              # with (P2-254). With no verified scale there is no policy to
              # preserve — the loop variable is then only the unverified
              # last-resort fallback.
              'brim_policy': policy if scales else None,
              'fit_search_deferred': bool(source.suffix.lower() == '.3mf' and _source_plate_count(source) > 1)}
    try:
        if state.get('fit_rearrange_checked'):
            raise LookupError('the caller already checked a one-plate rearrangement')
        from .geometry_layout import probe_single_plate_rearrange
        bed = tuple(state.get('bed_mm') or BED)
        max_h = float(state.get('max_print_height_mm', MAX_HEIGHT_MM))
        rearrange = probe_single_plate_rearrange(source, bed=(float(bed[0]), float(bed[1]), max_h))
        if rearrange is not None:
            result['rearrange_100'] = rearrange
    except Exception:
        logger.debug("Best-effort recovery from Exception", exc_info=True)
    if source.suffix.lower() == '.3mf':
        try:
            from . import color_geometry
            from .source_colors import inventory
            manifest = inventory(source)
            # Per-part fit at 100%: every authored object is evaluated on its
            # own against the usable bed, the Z limit and dimension-preserving
            # yaws before any shrink scale is offered (#76). A part that fits
            # no plate alone is blocking: separate plates cannot cure it.
            per_part = {}
            try:
                from . import split_fit
                bed = tuple(state.get('bed_mm') or BED)
                # Judge the parts under the same brim policy the scale
                # search settled on: without it a part the chosen brim
                # blocks is reported as fitting at full size (P2-80).
                per_part = {row['object_id']: row for row in split_fit.per_part_fit(
                    source, bed=(float(bed[0]), float(bed[1])),
                    height=float(state.get('max_print_height_mm', MAX_HEIGHT_MM)),
                    brim_policy=policy, state=state)}
            except Exception:
                per_part = {}
            details = []
            checked = ['authored XY', 'yaw sweep 0-90 degrees'] if per_part else ['authored XY']
            with zipfile.ZipFile(source) as archive:
                for part in manifest.get('parts', []):
                    box = color_geometry._world_bounds(archive, {str(part['object_id'])})[0]
                    dims = [round(box[i][1] - box[i][0], 1) for i in range(3)]
                    row = {'name': part.get('name') or f"Object {part['object_id']}",
                           'object_id': str(part['object_id']),
                           'extent_mm': dims, 'orientations_checked': checked}
                    fit = per_part.get(str(part['object_id']))
                    if fit is not None:
                        row.update({'fits_full_size': fit['fits_full_size'],
                                    'best_yaw_deg': fit['best_yaw_deg'],
                                    'best_extent_mm': fit['best_extent_mm'],
                                    'usable_mm': fit['usable_mm'],
                                    'height_limit_mm': fit['height_limit_mm'],
                                    'blocking_reason': fit['blocking_reason'],
                                    **({'placement_mm': fit['placement_mm']}
                                       if fit.get('placement_mm') else {})})
                    details.append(row)
            result['parts'] = details
            blocking = [row['name'] for row in details if row.get('fits_full_size') is False]
            if blocking:
                result['blocking_parts'] = blocking
        except (RuntimeError, OSError, zipfile.BadZipFile, KeyError, ValueError):
            result['parts'] = []
    return result


_SUPPORT_EXCLUDE_TYPES = frozenset({'custom', 'skirt', 'prime tower', 'wipe tower'})
_GCODE_MOVE_RE = re.compile(r'^(G[0123])\b(.*)$', re.I)
_GCODE_G92_RE = re.compile(r'^G92\b(.*)$', re.I)
_GCODE_WORD_RE = re.compile(r'([XYEIJ])([-+]?(?:\d+\.?\d*|\.\d+))', re.I)
_GCODE_WIDTH_RE = re.compile(
    r'^;\s*(outer_wall_line_width|initial_layer_line_width)\s*=\s*([-+]?(?:\d+\.?\d*|\.\d+))\s*$',
    re.I,
)


def _canonical_hull(points):
    """Convex hull shifted to (0, 0), rounded to 0.001 mm, starting at its smallest vertex."""
    pts = [(round(float(x), 3), round(float(y), 3)) for x, y in _hull(points)]
    if not pts:
        return []
    lo_x = min(p[0] for p in pts)
    lo_y = min(p[1] for p in pts)
    shifted = [(round(x - lo_x, 3), round(y - lo_y, 3)) for x, y in pts]
    start = min(range(len(shifted)), key=lambda i: shifted[i])
    return shifted[start:] + shifted[:start]


def gcode_printed_hull(gcode_text: str, *, half_line_width_mm: float = 0.21) -> list[tuple[float, float]]:
    """Normalized XY convex hull of all printed extrusions (including supports and brim).

    Excludes untyped start/end moves, custom G-code, skirts, and prime/wipe towers.
    Handles both relative (M83) and absolute (M82) extrusion and G2/G3 arcs. Positions are
    kept in machine coordinates: a ``G92 X``/``G92 Y`` renames the point the nozzle is at
    without moving it, so the offset it sets is added to every later X or Y word.
    """
    current_type = ''
    relative_e = True
    last_e = 0.0
    pos_x = None
    pos_y = None
    off_x = 0.0
    off_y = 0.0
    detected_widths = {}
    points = []

    for raw in gcode_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(';'):
            if line.upper().startswith(';TYPE:'):
                current_type = line.split(':', 1)[1].strip().casefold()
            else:
                width_match = _GCODE_WIDTH_RE.match(line)
                if width_match:
                    try:
                        val = float(width_match.group(2))
                    except ValueError:
                        val = 0.0
                    if math.isfinite(val) and val > 0:
                        detected_widths[width_match.group(1).casefold()] = val
            continue
        code_part = line.split(';', 1)[0].strip()
        if not code_part:
            continue
        upper = code_part.upper()
        if upper == 'M83' or upper.startswith('M83 '):
            relative_e = True
            continue
        if upper == 'M82' or upper.startswith('M82 '):
            relative_e = False
            continue
        g92 = _GCODE_G92_RE.match(code_part)
        if g92:
            for axis, num in _GCODE_WORD_RE.findall(g92.group(1)):
                axis = axis.upper()
                val = float(num)
                if axis == 'E':
                    last_e = val
                elif axis == 'X':
                    if pos_x is None:
                        pos_x = val + off_x
                    else:
                        off_x = pos_x - val
                elif axis == 'Y':
                    if pos_y is None:
                        pos_y = val + off_y
                    else:
                        off_y = pos_y - val
            continue
        move = _GCODE_MOVE_RE.match(code_part)
        if not move:
            continue
        cmd = move.group(1).upper()
        words = {}
        for axis, num in _GCODE_WORD_RE.findall(move.group(2)):
            words[axis.upper()] = float(num)
        prev_x, prev_y = pos_x, pos_y
        new_x = words['X'] + off_x if 'X' in words else prev_x
        new_y = words['Y'] + off_y if 'Y' in words else prev_y
        extruding = False
        if 'E' in words:
            e_val = words['E']
            if relative_e:
                extruding = e_val > 1e-9
            else:
                extruding = e_val > last_e + 1e-9
            last_e = e_val
        if (extruding and current_type and current_type not in _SUPPORT_EXCLUDE_TYPES
                and prev_x is not None and prev_y is not None
                and new_x is not None and new_y is not None):
            points.append((prev_x, prev_y))
            points.append((new_x, new_y))
            if cmd in ('G2', 'G3') and ('I' in words or 'J' in words):
                cx = prev_x + words.get('I', 0.0)
                cy = prev_y + words.get('J', 0.0)
                radius = math.hypot(prev_x - cx, prev_y - cy)
                if radius > 1e-6:
                    a0 = math.atan2(prev_y - cy, prev_x - cx)
                    a1 = math.atan2(new_y - cy, new_x - cx)
                    turn = 2.0 * math.pi
                    # G3 runs counterclockwise and G2 clockwise; the same start and end
                    # point is a full circle either way.
                    sweep = ((a1 - a0) % turn or turn) if cmd == 'G3' else -((a0 - a1) % turn or turn)
                    steps = max(2, math.ceil(abs(sweep) / math.radians(10.0)))
                    for step in range(1, steps):
                        ang = a0 + sweep * (step / steps)
                        points.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
                    # The points furthest out along X and Y set the hull's size, so each one
                    # the arc passes through is added exactly instead of being cut off
                    # between two samples.
                    for quarter in range(4):
                        ang = quarter * math.pi / 2.0
                        along = (ang - a0) % turn if sweep > 0 else (a0 - ang) % turn
                        if along <= abs(sweep):
                            points.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
        pos_x, pos_y = new_x, new_y

    if not points:
        raise RuntimeError('sliced G-code contained no printed outline')
    width = detected_widths.get('outer_wall_line_width') or detected_widths.get('initial_layer_line_width')
    radius = float(half_line_width_mm)
    if width is not None and half_line_width_mm == 0.21:
        radius = width / 2.0
    base_hull = _hull(points)
    expanded = []
    for x, y in base_hull:
        expanded.extend(((x - radius, y - radius), (x + radius, y - radius),
                         (x + radius, y + radius), (x - radius, y + radius)))
    return _canonical_hull(expanded)


def _support_templates_dir(cfg):
    """Return ``(adapter_or_none, templates_path)`` for support-room measurement."""
    model_key = ((cfg or {}).get('printer') or {}).get('model')
    adapter = None
    if model_key:
        try:
            adapter = printers.get(model_key, cfg)
        except Exception as exc:
            logger.debug('could not load printer adapter %r for support measurement: %r', model_key, exc)
            adapter = None
    templates_raw = ((cfg or {}).get('orca') or {}).get('templates')
    if templates_raw:
        templates_dir = Path(templates_raw)
    elif adapter is not None:
        templates_dir = adapter.templates_dir()
    else:
        templates_dir = None
    if templates_dir is None or not (templates_dir / 'filament.json').is_file():
        raise RuntimeError("the printer's slicer profile is not configured")
    return adapter, templates_dir


def resolve_support_measurement_filament(cfg, state=None, *, declared_material=None) -> dict:
    """Pick the loaded filament when unambiguous, else the printer's default template."""
    from . import filament_families, printer_state
    adapter, templates_dir = _support_templates_dir(cfg)
    default_path = templates_dir / 'filament.json'
    default_data = json.loads(default_path.read_text(encoding='utf-8'))
    raw_default = default_data.get('filament_type')
    default_material = str((raw_default[0] if isinstance(raw_default, list) and raw_default else raw_default) or 'PLA')
    fallback = {'source': 'printer_default', 'material': default_material,
                'template_path': default_path, 'profile': None}

    loaded = None
    spool_material = None
    if isinstance(state, dict):
        slots = state.get('filament_slots') if isinstance(state.get('filament_slots'), dict) else {}
        slot_materials = [
            row['material'].strip()
            for row in slots.values()
            if isinstance(row, dict) and isinstance(row.get('material'), str) and row['material'].strip()
        ]
        spool = state.get('spool') if isinstance(state.get('spool'), dict) else {}
        if isinstance(spool.get('material'), str) and spool['material'].strip():
            spool_material = spool['material'].strip()
        if declared_material:
            candidates = slot_materials if slot_materials else ([spool_material] if spool_material else [])
            for mat in candidates:
                if printer_state.same_material(mat, declared_material):
                    loaded = mat
                    break
        elif slot_materials:
            first = slot_materials[0]
            if all(printer_state.same_material(mat, first) for mat in slot_materials[1:]):
                loaded = first
        elif spool_material:
            loaded = spool_material

    if not loaded:
        return fallback

    try:
        filament_template = (adapter.filament_template(templates_dir, loaded)
                             if adapter is not None else default_path)
        template_data = json.loads(Path(filament_template).read_text(encoding='utf-8'))
    except Exception as exc:
        logger.debug('could not load filament template for %r: %r', loaded, exc)
        return fallback

    nozzle_temp = None
    temps_c = state.get('temps_c') if isinstance(state, dict) and isinstance(state.get('temps_c'), dict) else {}
    raw_nozzle = temps_c.get('nozzle')
    if (spool_material and printer_state.same_material(spool_material, loaded)
            and not isinstance(raw_nozzle, bool) and isinstance(raw_nozzle, (int, float))
            and math.isfinite(float(raw_nozzle)) and 0 < float(raw_nozzle) <= 300):
        nozzle_temp = float(raw_nozzle)
    else:
        try:
            _family, resolved, _sources = printer_state.resolve_material_temperatures(loaded, {}, config=cfg)
            nozzle_temp = float(resolved['nozzle'])
        except Exception as exc:
            logger.debug('could not resolve material temperatures for %r: %r', loaded, exc)
            raw_tmpl_nozzle = template_data.get('nozzle_temperature')
            candidate = raw_tmpl_nozzle[0] if isinstance(raw_tmpl_nozzle, list) and raw_tmpl_nozzle else raw_tmpl_nozzle
            try:
                val = float(candidate)
                if math.isfinite(val) and 0 < val <= 300:
                    nozzle_temp = val
            except (TypeError, ValueError):
                nozzle_temp = None

    data, _note = filament_families.apply_family_overrides(template_data, loaded, nozzle_temp)
    data['filament_type'] = [loaded]
    if nozzle_temp is not None:
        temp_text = f'{nozzle_temp:g}'
        data['nozzle_temperature'] = [temp_text]
        data['nozzle_temperature_initial_layer'] = [temp_text]
    return {'source': 'loaded', 'material': loaded,
            'template_path': Path(filament_template), 'profile': data}


def measure_support_footprint(part_path, *, cfg, state=None, brim_mm=0.0,
                              declared_material=None, timeout=30.0) -> dict:
    """Slice one part alone with supports enabled and return its printed XY hull."""
    from . import design, geometry_layout
    part_path = Path(part_path)
    _adapter, templates_dir = _support_templates_dir(cfg)
    for name in ('machine.json', 'process.json', 'filament.json'):
        if not (templates_dir / name).is_file():
            raise RuntimeError("the printer's slicer profile is not configured")
    filament_info = resolve_support_measurement_filament(
        cfg, state=state, declared_material=declared_material)

    # Flatpak Orca has a private /tmp, so stage work inside the part's folder.
    with tempfile.TemporaryDirectory(prefix='.support-measure-', dir=part_path.parent) as work_str:
        work = Path(work_str)
        out_dir = work / 'out'
        out_dir.mkdir()
        machine = json.loads((templates_dir / 'machine.json').read_text(encoding='utf-8'))
        volume = design.build_volume(cfg)
        if volume is not None:
            bx, by = float(volume[0]), float(volume[1])
            machine['printable_area'] = ['0x0', f'{bx:g}x0', f'{bx:g}x{by:g}', f'0x{by:g}']
            if volume[2]:
                machine['printable_height'] = f'{float(volume[2]):g}'
        process = json.loads((templates_dir / 'process.json').read_text(encoding='utf-8'))
        apply_supports_decision(process, True, lambda: False)
        process.setdefault('support_type', 'tree(auto)')
        process['skirt_loops'] = '0'
        process['enable_prime_tower'] = '0'
        brim = float(brim_mm or 0.0)
        if brim > 0.0:
            process['brim_type'] = 'outer_only'
            process['brim_width'] = f'{brim:g}'
        else:
            process['brim_type'] = 'no_brim'
            process['brim_width'] = '0'

        machine_path = work / 'machine.json'
        process_path = work / 'process.json'
        filament_path = work / 'filament.json'
        machine_path.write_text(json.dumps(machine, indent=2, sort_keys=True), encoding='utf-8')
        process_path.write_text(json.dumps(process, indent=2, sort_keys=True), encoding='utf-8')
        if filament_info['profile'] is not None:
            filament_path.write_text(
                json.dumps(filament_info['profile'], indent=2, sort_keys=True), encoding='utf-8')
        else:
            shutil.copyfile(filament_info['template_path'], filament_path)

        cmd = [
            *ORCA_COMMAND,
            '--load-settings', f'{machine_path};{process_path}',
            '--load-filaments', str(filament_path),
            '--arrange', '1', '--orient', '0', '--ensure-on-bed',
            '--allow-newer-file', '--slice', '0',
            '--outputdir', str(out_dir),
            str(part_path),
        ]
        try:
            result = _spawn_slicer(cmd, timeout=max(1.0, float(timeout)), cwd=out_dir)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError('support room slice timed out') from exc
        if result.returncode != 0:
            raise RuntimeError(f'support room slice failed ({result.returncode})')
        gcode_path = out_dir / 'plate_1.gcode'
        if not gcode_path.is_file():
            candidates = sorted(out_dir.glob('*.gcode'))
            gcode_path = candidates[0] if candidates else None
        if gcode_path is None or not gcode_path.is_file() or gcode_path.stat().st_size == 0:
            raise RuntimeError('support room slice produced no G-code')
        hull = gcode_printed_hull(gcode_path.read_text(encoding='utf-8', errors='replace'))

    stl_hull = _canonical_hull(geometry_layout._xy_hull(read_stl_triangles(part_path)))
    if stl_hull:
        gw = max(p[0] for p in hull) - min(p[0] for p in hull)
        gd = max(p[1] for p in hull) - min(p[1] for p in hull)
        sw = max(p[0] for p in stl_hull) - min(p[0] for p in stl_hull)
        sd = max(p[1] for p in stl_hull) - min(p[1] for p in stl_hull)
        if gw < sw or gd < sd:
            gcx = (min(p[0] for p in hull) + max(p[0] for p in hull)) / 2.0
            gcy = (min(p[1] for p in hull) + max(p[1] for p in hull)) / 2.0
            scx = (min(p[0] for p in stl_hull) + max(p[0] for p in stl_hull)) / 2.0
            scy = (min(p[1] for p in stl_hull) + max(p[1] for p in stl_hull)) / 2.0
            shifted_stl = [(x - scx + gcx, y - scy + gcy) for x, y in stl_hull]
            hull = _canonical_hull([*hull, *shifted_stl])

    return {
        'hull': [[round(x, 3), round(y, 3)] for x, y in hull],
        'filament_source': filament_info['source'],
        'filament_material': filament_info['material'],
    }
