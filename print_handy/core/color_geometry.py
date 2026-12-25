"""Source-bound, instance-preserving multipart core 3MF for Orca."""
import collections
import functools
import io
import logging
import copy
import json
import math
import re
from pathlib import Path
import posixpath
import xml.etree.ElementTree as ET
import zipfile
from operator import itemgetter

import numpy as np

from .. import settings
from . import mesh_text as mesh_bytes, painted_geometry, source_colors
from .source_colors import inventory
from .orca_adapter import PROCESS_KEYS, _check_rotation, digest, transform_mirrors
from .threemf_canonical import require_millimeter

_LOG = logging.getLogger(__name__)

CORE = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
IDENTITY = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]


def _kept_part_settings(settings):
    """The per-volume author settings a rebuilt export may carry (#867): the kept
    author-intent keys (orca_adapter.PROCESS_KEYS) with values Orca accepts.
    Everything else about a volume is the job profiles' business; the slicer
    copy's adoption pass applies the same restriction to authored files."""
    if not settings:
        return []
    from . import author_settings
    return [(key, settings[key]) for key in sorted(settings)
            if key in PROCESS_KEYS and not author_settings.invalid_enum(key, settings[key])]


def _dropped_part_settings(settings):
    """The per-volume author setting keys a rebuilt export does NOT carry (#1110 C9).

    The allowlist restriction itself is unchanged (registry rule
    author-intent-allowlist); what Phase C changes is that the drop is named
    in the export report instead of silent, so a dropped feature/support
    assignment is a recorded decision, never an invisible one.
    """
    if not settings:
        return []
    kept = {key for key, _value in _kept_part_settings(settings)}
    return sorted(key for key in settings if key not in kept)
# Triangle paint whose subdivision tree is read against the triangle's own
# vertex order (the slicers' TriangleSelector encoding): support enforcers
# and blockers, seam painting and fuzzy-skin painting, in the Orca/Bambu
# ``paint_*`` and the PrusaSlicer ``slic3rpe:custom_*`` / ``fuzzy_skin``
# spellings. Color paint (``paint_color`` / ``mmu_segmentation``) has the
# same encoding and is handled by each exporter on its own terms (#1195).
_ORDER_PAINT = frozenset(('paint_supports', 'paint_seam', 'paint_fuzzy_skin',
                          'custom_supports', 'custom_seam', 'fuzzy_skin'))


def _order_paint(mesh):
    """Names of vertex-order-dependent paint attributes a mesh's triangles carry."""
    found = set()
    for node in mesh.iter():
        if node.tag.split('}')[-1] == 'triangle':
            for key, value in node.attrib.items():
                local = key.split('}')[-1].split(':')[-1]
                if value and local in _ORDER_PAINT:
                    found.add(local)
    return sorted(found)


def _refuse_mirrored_order_paint(mesh):
    """Refuse to rewind a reflected leaf whose support/seam paint would move.

    Rewinding swaps two vertices of every triangle; a subdivided paint tree
    read against the new order paints different sub-triangles, so painted
    support enforcers or seams would land somewhere the author never
    painted. No paint-tree permutation is attempted (#1195, the same rule
    as mirrored color paint).
    """
    kinds = _order_paint(mesh)
    if kinds:
        raise RuntimeError('mirrored geometry with painted ' + ', '.join(kinds)
                           + ' cannot be flattened safely; export an unmirrored source '
                           'or remove that painting')


def _rewound(mesh):
    """A copy of a 3MF mesh element with every triangle's winding reversed.

    Used when a leaf is flattened through a mirroring transform: the copied
    triangles get world-space vertices, so their order must be reversed to
    keep the solid's normals pointing outward (orca_adapter.transform_mirrors).
    """
    mesh = copy.deepcopy(mesh)
    for node in mesh.iter():
        if node.tag.split('}')[-1] == 'triangle':
            v2, v3 = node.get('v2'), node.get('v3')
            node.set('v2', v3)
            node.set('v3', v2)
    return mesh


def _child_count(mesh, name):
    """How many children a mesh's ``name`` element (vertices, triangles) has."""
    if isinstance(mesh, mesh_bytes.MeshBody):
        return mesh.triangle_count if name == 'triangles' else len(mesh.vertices)
    node = next((n for n in mesh if n.tag.split('}')[-1] == name), None)
    if node is None:
        # the same failure the full export meets iterating the missing element
        raise TypeError(f"'NoneType' object is not iterable (part mesh has no {name})")
    return len(node)


def _check_paint_remap(mesh, paint_table):
    """Run the written export's paint remap on every distinct code of a mesh.

    The measure-only export copies no triangles, but it must refuse what
    the written export refuses: the same ``remap_code`` call is made once
    per distinct ``paint_color`` (or PrusaSlicer ``mmu_segmentation``) code,
    in triangle order, so the first bad code raises the same error.
    """
    if isinstance(mesh, mesh_bytes.MeshBody):
        for code in mesh.paint_codes():
            painted_geometry.remap_code(code, paint_table)
        return True
    triangles = next(n for n in mesh if n.tag.split('}')[-1] == 'triangles')
    seen = set()
    for tri in triangles:
        code = tri.get('paint_color')
        if not code:
            mmu_key = next((k for k in tri.attrib if k.split('}')[-1] == 'mmu_segmentation'), None)
            code = tri.get(mmu_key) if mmu_key is not None else None
            if code is None:
                continue
        if code not in seen:
            painted_geometry.remap_code(code, paint_table)
            seen.add(code)
    return True


def _volume_leaves(manifest, key, mesh, points):
    """[(instance key, mesh, points)] for one resolved mesh leaf, PrusaSlicer volumes split (#1260).

    A PrusaSlicer object is one mesh holding every volume's triangles; inventory
    names each volume's triangle ranges ('triangle_ranges' on the part row that
    keeps the leaf's key and on each '<key>/volume<N>' cutter row). Each row
    gets a mesh of only its own triangles, with its vertices compacted and
    reindexed and the matching points, so a modifier, negative or support
    volume rides as its own typed volume and is never part of the printed
    body. The ranges must cover the leaf's triangles exactly once, or the
    export refuses rather than print a volume as solid plastic. A leaf with
    no split rows is returned unchanged.
    """
    rows = [row for row in list(manifest.get('parts') or []) + list(manifest.get('cutters') or [])
            if row.get('triangle_ranges')
            and (row['instance_key'] == key or row['instance_key'].startswith(key + '/volume'))]
    if not rows:
        return [(key, mesh, points)]
    local = lambda node: node.tag.split('}')[-1]
    vertices = next(n for n in mesh if local(n) == 'vertices')
    triangles = next(n for n in mesh if local(n) == 'triangles')
    vertex_nodes, triangle_nodes = list(vertices), list(triangles)
    covered = sorted((first, last) for row in rows for first, last in row['triangle_ranges'])
    expected = 0
    for first, last in covered:
        if first != expected or last < first:
            raise RuntimeError(f'PrusaSlicer volume ranges of {key} do not cover its mesh exactly '
                               'once; refusing rather than print a volume as solid plastic')
        expected = last + 1
    if expected != len(triangle_nodes):
        raise RuntimeError(f'PrusaSlicer volume ranges of {key} cover {expected} triangles but its '
                           f'mesh has {len(triangle_nodes)}; refusing rather than print a volume '
                           'as solid plastic')
    out = []
    for row in rows:
        kept = [triangle_nodes[i] for first, last in row['triangle_ranges'] for i in range(first, last + 1)]
        used = sorted({int(tri.get(v)) for tri in kept for v in ('v1', 'v2', 'v3')})
        if used and (used[0] < 0 or used[-1] >= len(vertex_nodes)):
            raise RuntimeError(f'3MF triangle vertex index out of range in {key}')
        renumber = {old: new for new, old in enumerate(used)}
        sub = ET.Element(mesh.tag, dict(mesh.attrib))
        sub_vertices = ET.SubElement(sub, vertices.tag, dict(vertices.attrib))
        for old in used:
            sub_vertices.append(copy.deepcopy(vertex_nodes[old]))
        sub_triangles = ET.SubElement(sub, triangles.tag, dict(triangles.attrib))
        for tri in kept:
            node = copy.deepcopy(tri)
            for v in ('v1', 'v2', 'v3'):
                node.set(v, str(renumber[int(tri.get(v))]))
            sub_triangles.append(node)
        if isinstance(points, np.ndarray):
            sub_points = points[np.asarray(used, dtype=np.intp)].reshape((-1, 3))
        else:
            sub_points = [points[i] for i in used]
        out.append((row['instance_key'], sub, sub_points))
    return out


def _sum3(a, b, c):
    """CPython's ``sum((a, b, c))`` of float columns, elementwise and bit for bit (#2152).

    Since Python 3.12, sum() of floats is compensated: it starts from
    ``0 + a``, adds the rest with Neumaier's correction and adds the
    correction at the end when it is nonzero and finite. A plain
    ``a + b + c`` rounds differently for about one triple in five, so the
    vectorized transforms use this instead.
    """
    with np.errstate(all='ignore'):
        total = 0.0 + a
        correction = np.zeros_like(total)
        for x in (b, c):
            t = total + x
            correction = correction + np.where(np.abs(total) >= np.abs(x), (total - t) + x, (x - t) + total)
            total = t
        return np.where((correction != 0) & np.isfinite(correction), total + correction, total)


def _transform_points(points, m):
    """A 3MF 12-value transform of float64 (N, 3) points, bit-identical to the scalar
    ``tuple(sum(p[j] * m[j * 3 + i] for j in range(3)) + m[9 + i] for i in range(3))``."""
    x, y, z = points[:, 0], points[:, 1], points[:, 2]
    with np.errstate(all='ignore'):
        return np.stack([_sum3(x * m[i], y * m[3 + i], z * m[6 + i]) + m[9 + i] for i in range(3)], axis=1)


def _rotate_points(points, m):
    """orca_adapter._rotate of float64 (N, 3) points, bit-identical to it."""
    x, y, z = points[:, 0], points[:, 1], points[:, 2]
    with np.errstate(all='ignore'):
        return np.stack((m[0] * x + m[1] * y + m[2] * z,
                         m[3] * x + m[4] * y + m[5] * z,
                         m[6] * x + m[7] * y + m[8] * z), axis=1)


def _leaf_points_scalar(vertices, chain):
    """The per-vertex world points loop, kept for its exact refusals (first bad vertex first)."""
    points = []
    for vertex in vertices:
        point = tuple(float(vertex.get(k)) for k in ('x', 'y', 'z'))
        for matrix in chain:
            point = tuple(sum(point[j] * matrix[j * 3 + i] for j in range(3)) + matrix[9 + i] for i in range(3))
        if not all(math.isfinite(v) for v in point):
            raise RuntimeError('nonfinite 3MF vertex')
        points.append(point)
    return np.asarray(points, dtype=np.float64).reshape((-1, 3))


def _leaf_points(vertices, chain):
    """float64 (N, 3) world points of a mesh's ``<vertex>`` elements through ``chain`` (#2152).

    Every coordinate is parsed with float() exactly as before and every
    transform is applied in numpy with the scalar loop's arithmetic, so the
    values are bit-identical. A coordinate that does not parse or a
    nonfinite result reruns the scalar loop, which raises for the same
    vertex with the same error.
    """
    try:
        flat = [float(v) for vertex in vertices for v in (vertex.get('x'), vertex.get('y'), vertex.get('z'))]
    except (TypeError, ValueError):
        return _leaf_points_scalar(vertices, chain)
    points = _world_points_of(np.asarray(flat, dtype=np.float64).reshape((-1, 3)), chain)
    return _leaf_points_scalar(vertices, chain) if points is None else points


def _world_points_of(points, chain):
    """float64 (N, 3) ``points`` through ``chain``, or None when a coordinate comes out nonfinite."""
    for matrix in chain:
        points = _transform_points(points, matrix)
    return points if np.isfinite(points).all() else None


def _mesh_of(obj):
    return next((n for n in obj if n.tag.split('}')[-1] == 'mesh'), None)


def _objects_by_id(root):
    return {n.get('id'): n for r in root if r.tag.split('}')[-1] == 'resources'
            for n in r if n.tag.split('}')[-1] == 'object'}


def _model_parts(archive, name):
    """``(root, objects by id, mesh bodies by id)`` of one ``.model`` member for the rebuilt export (#2230).

    The root comes without its mesh bodies when ``mesh_text`` can rewrite them as bytes; no element is then
    built per vertex and triangle. Otherwise the root is the whole parsed member and the bodies are None.
    """
    from . import mesh_fast
    data = painted_geometry.read_member(archive, name)
    try:
        structure, tables = mesh_fast.archive_tables(archive, name)
    except (ArithmeticError, KeyError, ValueError) as exc:  # the elements below give this export's own refusal
        _LOG.debug('mesh tables of %s not used: %s', name, exc)
        structure, tables = None, None
    if tables:
        root = ET.fromstring(structure)
        objects = _objects_by_id(root)
        parsed = functools.cache(lambda: _objects_by_id(ET.fromstring(data)))
        order = [oid for oid, node in objects.items() if _mesh_of(node) is not None]
        bodies = mesh_bytes.mesh_bodies(data, tables, order, lambda oid: _mesh_of(parsed()[oid]))
        if bodies is not None:
            return root, objects, bodies
    root = ET.fromstring(data)
    return root, _objects_by_id(root), None


def _axis_extremes(arrays, axis):
    """(min, max) of one coordinate over float64 (N, 3) arrays, as Python's min()/max()
    over the same values in order would give (#2152).

    numpy and Python agree on a finite nonzero extreme; for a zero extreme
    (``-0.0`` and ``0.0`` compare equal and Python keeps the first) or a
    nonfinite or empty column the Python builtins run over the values.
    """
    lows, highs = [], []
    for points in arrays:
        if not len(points):
            break
        column = points[:, axis]
        low, high = float(column.min()), float(column.max())
        if not (math.isfinite(low) and math.isfinite(high)) or low == 0.0 or high == 0.0:
            break
        lows.append(low)
        highs.append(high)
    else:
        return min(lows), max(highs)
    values = [value for points in arrays for value in points[:, axis].tolist()]
    return min(values), max(values)


def _write_part_settings(pc, settings, features=()):
    for key, value in _kept_part_settings(settings):
        ET.SubElement(pc, 'metadata', key=key, value=str(value))
    for key, value in features:
        ET.SubElement(pc, 'metadata', key=key, value=str(value))


def _part_feature_filaments(part, filament_tool, notes):
    """[(key, tool filament)] for a part's feature and support filament overrides (#1155).

    The rebuilt export renumbers filaments into the job's tools, so an object
    or part override naming source filament N is written naming the tool the
    same decisions gave N (filament_tool), exactly as the parts are. 0 names
    no override and is not written. A value with no tool in this job, past the
    palette, or not a filament number is unknown usage: it is not written (the
    part's own tool prints the feature), never becomes a used filament or a
    refusal, and is named in notes.
    """
    from .package_remap import OBJECT_FILAMENT_KEYS, _filament_number
    out = []
    for key in OBJECT_FILAMENT_KEYS:
        raw = (part.get('settings') or {}).get(key)
        if raw is None:
            continue
        value = _filament_number(raw)
        if value == 0:
            continue
        tool = filament_tool(value) if value is not None else None
        if tool is None:
            notes.append({'key': key, 'where': f"part {part['key']}", 'source_value': raw,
                          'status': 'unknown', 'written': None,
                          'reason': f'{key} {raw!r} names no filament this job loads; '
                                    "recorded as unknown usage, the part's own tool prints it"})
            continue
        out.append((key, tool))
    return out


@painted_geometry.decode_scoped
def _tool_mapping(source, manifest, choices, painted, identity_tools):
    """The tool mapping the decisions give one selection, and its working parts.

    (mapping, slots, paint_table, base_state): the construction
    export_color_geometry runs before it reads geometry — the painted branch
    decodes each selected part's leaf states, the plain branch reads the part
    rows, and both add the slots of height-based color changes (#870). Every
    refusal raised here is one the export raises at the same point, so a
    caller that only needs the map gets the export's own answer.
    """
    paint_table, base_state = {}, {}
    if painted:
        # Triangle paint: each painted state N is source filament N; unpainted
        # triangles and state 0 use the part's own extruder. Map every state
        # actually present to a contiguous tool for the chosen physical slot.
        used = set()
        base_state = {}
        for part in manifest['parts']:
            row = painted_geometry.leaf_states(source, part)
            # Fully painted parts never print their base extruder; give the
            # object-level extruder the part's dominant paint instead.
            dominant = max(row['states'], key=row['states'].get) if row['states'] else None
            base_state[part['key']] = part['source_extruder'] if row['unpainted'] or not dominant else dominant
            used |= {state or part['source_extruder'] for state in row['states']}
            if row['unpainted']:
                used.add(part['source_extruder'])
        missing = sorted(n for n in used if f'filament:{n}' not in choices)
        if missing:
            raise RuntimeError(f'painted source filament(s) {missing} have no slot choice')
        slots = sorted({choices[f'filament:{n}']['slot'] for n in used})
        # A height-based color change to a filament no triangle paints with
        # still needs its slot in the tool numbering (#870).
        for row in manifest.get('layer_changes') or []:
            sel = choices.get(f"filament:{row.get('source_extruder')}")
            if sel is not None:
                slots = sorted(set(slots) | {sel['slot']})
        paint_table = {n: (choices[f'filament:{n}']['slot'] if identity_tools
                           else slots.index(choices[f'filament:{n}']['slot']) + 1) for n in used}
    else:
        # A support-designation row (#867) names the supports' spool, not the
        # part's, so it may differ from the part choices for the same source
        # extruder. A height-change row for that extruder is not exempt: it
        # prints the parts themselves (#870).
        layer_exts = {row.get('source_extruder') for row in manifest.get('layer_changes') or []}
        designated = manifest.get('support_filaments') or {}
        support_only = {e for e in (designated.get('base'), designated.get('interface'))
                        if e and e not in layer_exts}
        for part in manifest['parts']:
            palette = choices.get(f"filament:{part['source_extruder']}")
            if (palette and part['source_extruder'] not in support_only
                    and palette != choices['part:' + part['key']]):
                raise RuntimeError('part selection contradicts its source filament selection')
        slots = sorted({choices['part:' + part['key']]['slot'] for part in manifest['parts']})
        # Height-based color changes (#870): the slots their filaments were
        # picked for are tools of this job too, not only the parts' slots.
        for row in manifest.get('layer_changes') or []:
            sel = choices.get(f"filament:{row.get('source_extruder')}")
            if sel is not None:
                slots = sorted(set(slots) | {sel['slot']})
    if not slots:
        raise RuntimeError('multipart selection requires at least one slot')
    if not identity_tools and len(slots) > 4:
        # The compacted mapping is bounded by the four physical IFS slots. An
        # identity (toolhead) mapping is bounded by the machine's toolheads
        # instead — five on the XL — which intake and the adapter's tool
        # mapping contract already enforce.
        raise RuntimeError('multipart selection requires one to four IFS slots')
    mapping = ({str(slot - 1): slot for slot in slots} if identity_tools
               else {str(i): slot for i, slot in enumerate(slots)})
    return mapping, slots, paint_table, base_state


def _narrow_manifest_for_objects(manifest, object_ids):
    """Narrow a manifest to ``object_ids``, including plate_usage and layer_changes."""
    want = {str(o) for o in object_ids}
    full_parts = manifest['parts']
    selected_parts = [p for p in full_parts if str(p['object_id']) in want]
    if not selected_parts:
        raise RuntimeError('object subset selects no source parts')
    selected_keys = {p['key'] for p in selected_parts}
    selected_plates = {str(p['plate']) for p in selected_parts if p.get('plate') is not None}
    narrowed = dict(manifest, parts=selected_parts)
    if manifest.get('plate_usage'):
        narrowed_usage = {}
        for pid, entry in manifest['plate_usage'].items():
            entry_keys = set(entry.get('part_keys') or [])
            if not ((entry_keys & selected_keys) or str(pid) in selected_plates):
                continue
            if entry_keys and not (entry_keys <= selected_keys):
                kept_keys = sorted(entry_keys & selected_keys)
                kept_filaments = sorted({
                    p['source_extruder'] for p in selected_parts
                    if p['key'] in entry_keys and p.get('source_extruder') is not None
                })
                narrowed_usage[pid] = {
                    **entry,
                    'part_keys': kept_keys,
                    'source_filaments': kept_filaments,
                }
            else:
                narrowed_usage[pid] = entry
        narrowed['plate_usage'] = narrowed_usage
    if manifest.get('layer_changes') and selected_plates:
        narrowed['layer_changes'] = [
            r for r in manifest['layer_changes']
            if r.get('plate') is None or str(r.get('plate')) in selected_plates
        ]
    return narrowed


def _validate_subset_choices(choices, manifest, full_manifest, planner, object_ids):
    """Ensure selected objects have decisions without demanding keys for unselected plates."""
    full_expected = {row['key'] for row in planner(full_manifest)}
    if object_ids is not None:
        selected_expected = {row['key'] for row in planner(manifest)}
        valid_choices = selected_expected <= set(choices) <= full_expected
    else:
        valid_choices = set(choices) == full_expected
    if not valid_choices:
        raise RuntimeError('incomplete part/source-filament decisions')


def selection_tool_map(source, decisions, object_ids=None):
    """The tool mapping an export of the selection would use, without exporting.

    Runs the same inventory, selection and decision checks the export runs
    before it reads geometry, so it refuses exactly where the export would
    before its tower placement. Inside a decode/inventory scope the parsed
    source and the inventory are the caller's shared ones, so recovering a
    map an export's tower refusal hid costs no second parse (#1697).
    """
    full_manifest = inventory(source)
    if object_ids is not None:
        object_ids = {str(o) for o in object_ids}
        manifest = _narrow_manifest_for_objects(full_manifest, object_ids)
    else:
        manifest = full_manifest
    if decisions.get('source_sha256') != manifest['source_sha256'] or decisions.get('mode') != 'per_part':
        raise RuntimeError('multicolor geometry requires exact-source per_part decisions')
    with zipfile.ZipFile(source) as _archive:
        source_members = _archive.namelist()
        # PrusaSlicer volumes (#1260) are split by inventory; a model config
        # that cannot be read leaves them unknown, which refuses here.
        source_colors.prusa_volume_layout(_archive, strict=True)
        if 'Metadata/layer_config_ranges.xml' in source_members and \
                b'opt_key="extruder"' in _archive.read('Metadata/layer_config_ranges.xml'):
            raise RuntimeError('source carries Metadata/layer_config_ranges.xml height-range '
                               'extruder assignments, which the rebuilt geometry export cannot '
                               'translate (it renumbers object ids); refusing rather than drop '
                               'them silently')
    painted = bool(manifest['painted'])
    choices = decisions['choices']
    schema = decisions.get('schema')
    if schema not in (None, 'part_slots_v1'):
        raise RuntimeError('unknown color decision schema')
    planner = source_colors.canonical_prompts if schema == 'part_slots_v1' else source_colors.prompts
    _validate_subset_choices(choices, manifest, full_manifest, planner, object_ids)
    mapping, _slots, _paint_table, _base_state = _tool_mapping(source, manifest, choices, painted, False)
    return mapping


@painted_geometry.decode_scoped
def export_color_geometry(source, target, decisions, item_shifts=None, object_ids=None, scale=None, fit_by_object=None,
                          identity_tools=False, tower_mm=None, layer_mode=None, *, ranges_carried=False,
                          rotation=None, printer_geometry=None, preserve_layout=False):
    """object_ids limits export to those build objects (one authored plate);
    scale shrinks the selection uniformly before bed centering.

    target None measures without writing (#1246): every check and
    refusal runs exactly as for a written export, and the report carries
    the same part records, build bounds and prime tower placement, but no
    mesh is copied, no package is built and nothing is written
    (``converted_sha256`` is None, ``measure_only`` True). The painted-plate
    fit measures each scale step this way; slicing always writes. Inside a
    decode scope (``painted_geometry.decode_scope``) the parsed source is
    shared between calls, so the steps of one fit parse it once.

    identity_tools (#346, multi_tool printers): a part assigned to position
    n exports as slicer tool n-1 — the toolhead itself — instead of the
    compacted tool order the IFS merge uses, and the returned mapping is
    the identity {tool: position}.

    fit_by_object ({object_id: {'rotation': [9]}}) turns individual
    exported objects in the bed plane (#221 R2b, the merge path's analogue
    of export_single_color_plate's per-object fit): each named object's
    leaves — including its cutter volumes, so a turned object stays rigid
    — rotate by the recorded matrix about the world origin, and the
    object's item_shifts entry then places the rotated bounds, which is
    the placement the merge plan proved. It therefore requires
    item_shifts, refuses a resized export (the shifts were planned at
    authored size), an unknown or unexported object, a non-authored
    scale, and any rotation that is not a rigid rotation.

    rotation (a rigid 3x3 matrix, row-major) turns the whole exported
    assembly as one rigid body before bed centering: every part and
    cutter rotates by the same matrix about the world origin, so the
    parts keep their positions relative to each other (an inlay stays
    seated in its plaque). It is the multicolor analogue of the
    whole-model rotation a single-color slice applies, and it cannot be
    combined with item_shifts or fit_by_object, which place objects one
    by one.

    preserve_layout keeps the source build items at their existing world
    coordinates (zero rigid translation, skipping bed centering and
    tower-lane sliding) while still validating placed bounds and exclusions
    against ``printer_geometry``. Cannot be combined with item_shifts,
    fit_by_object, rotation, or non-unit scale.

    ranges_carried (#1279) is for a measure-only call by the remap route
    (slice_route), which slices the source package with its height ranges
    remapped instead of this export: the height-range refusal below is then
    not this export's to make. A written export always refuses them.
    """
    if layer_mode not in (None, 'pause'):
        raise RuntimeError("layer_mode must be None or 'pause'")
    if preserve_layout and item_shifts is not None:
        raise RuntimeError('preserve_layout cannot be combined with item_shifts')
    if preserve_layout and fit_by_object is not None:
        raise RuntimeError('preserve_layout cannot be combined with fit_by_object')
    if preserve_layout and rotation is not None:
        raise RuntimeError('preserve_layout cannot be combined with rotation')
    measure = target is None
    if ranges_carried and not measure:
        raise RuntimeError('only a measure-only export may leave height ranges to its caller')
    full_manifest = inventory(source)
    full_parts = full_manifest['parts']
    if object_ids is not None:
        object_ids = {str(o) for o in object_ids}
        manifest = _narrow_manifest_for_objects(full_manifest, object_ids)
    else:
        manifest = full_manifest
    scale = float(scale) if scale is not None else 1.0
    if not scale > 0:
        raise RuntimeError('painted export scale must be greater than 0')
    if preserve_layout and scale != 1.0:
        raise RuntimeError('preserve_layout cannot be combined with scale')
    if decisions.get('source_sha256') != manifest['source_sha256'] or decisions.get('mode') != 'per_part':
        raise RuntimeError('multicolor geometry requires exact-source per_part decisions')
    # Height ranges (Phase C, #1110 criterion 4): this rebuilt export renumbers
    # object ids, and layer_config_ranges.xml keys its ranges by source object
    # id, so its extruder options cannot be translated honestly here. A source
    # carrying them is refused by name; the package remapper
    # (package_remap.remap_package) and the single-color copy, which preserve
    # object ids, remap the same member instead. Copy paths are unaffected.
    with zipfile.ZipFile(source) as _archive:
        source_members = _archive.namelist()
        # PrusaSlicer volumes (#1260) are split by inventory; a model config
        # that cannot be read leaves them unknown, which refuses here.
        source_colors.prusa_volume_layout(_archive, strict=True)
        if not ranges_carried and 'Metadata/layer_config_ranges.xml' in source_members and \
                b'opt_key="extruder"' in _archive.read('Metadata/layer_config_ranges.xml'):
            raise RuntimeError('source carries Metadata/layer_config_ranges.xml height-range '
                               'extruder assignments, which the rebuilt geometry export cannot '
                               'translate (it renumbers object ids); refusing rather than drop '
                               'them silently')
    painted = bool(manifest['painted'])
    choices = decisions['choices']
    schema = decisions.get('schema')
    if schema not in (None, 'part_slots_v1'):
        raise RuntimeError('unknown color decision schema')
    planner = source_colors.canonical_prompts if schema == 'part_slots_v1' else source_colors.prompts
    _validate_subset_choices(choices, manifest, full_manifest, planner, object_ids)
    # Parts and their source palette rows are distinct UI decisions, but a part
    # cannot silently disagree with the palette assignment it refers to.
    mapping, slots, paint_table, base_state = _tool_mapping(source, manifest, choices, painted,
                                                            identity_tools)
    palette_ids = {int(f['source_extruder']) for f in manifest.get('filaments') or []
                   if str(f.get('source_extruder', '')).isdigit()}

    def filament_tool(source):
        """The 1-based tool filament the decisions give source filament N, or None (#1155)."""
        if palette_ids and source not in palette_ids:
            return None
        if painted and source in paint_table:
            return paint_table[source]
        selection = choices.get(f'filament:{source}')
        if selection is None:
            own = (next((p for p in manifest['parts'] if p.get('source_extruder') == source), None)
                   or next((p for p in full_parts if p.get('source_extruder') == source), None))
            selection = choices.get('part:' + own['key']) if own else None
        if not isinstance(selection, dict) or selection.get('slot') not in slots:
            return None
        return selection['slot'] if identity_tools else slots.index(selection['slot']) + 1

    feature_notes = []
    features_by_mesh = {}

    def read_leaves():
        """(build key, mesh element, authored-size world points) per selected leaf."""
        with zipfile.ZipFile(source) as archive:
            models = {}
            for name in archive.namelist():
                if name.endswith('.model'):
                    models[name] = _model_parts(archive, name)
                    require_millimeter(models[name][0])
            split_keys = {row['instance_key'].split('/volume')[0]
                          for row in list(manifest.get('parts') or []) + list(manifest.get('cutters') or [])
                          if row.get('triangle_ranges')}
            leaves = []

            def transform(node):
                values = list(map(float, node.get('transform', ' '.join(map(str, IDENTITY))).split()))
                if len(values) != 12 or not all(math.isfinite(v) for v in values):
                    raise RuntimeError('invalid 3MF transform')
                return values

            def visit(name, oid, chain, key):
                obj = models[name][1][oid]
                mesh = _mesh_of(obj)
                if mesh is not None:
                    if models[name][2] is not None:
                        body = models[name][2][oid]
                        # A mirrored leaf is rewound, a PrusaSlicer volume split is reindexed and a
                        # nonfinite coordinate is refused by vertex: those need the elements.
                        points = (None if key in split_keys or transform_mirrors(chain)
                                  else _world_points_of(body.vertices, chain))
                        if points is not None:
                            leaves.append((key, body, points))
                            return
                        mesh = body.element()
                    vertices = next(n for n in mesh if n.tag.split('}')[-1] == 'vertices')
                    # float64 (N, 3), bit-identical to the scalar loop (#2152).
                    points = _leaf_points(vertices, chain)
                    if not len(points):
                        raise RuntimeError('empty part geometry')
                    # Paint subdivision trees depend on triangle vertex order.
                    # Refuse rather than emit an inside-out solid or guess a
                    # paint-tree permutation when flattening a reflected leaf.
                    if transform_mirrors(chain):
                        if painted:
                            raise RuntimeError('mirrored painted geometry cannot be flattened safely; '
                                               'export an unmirrored source or a geometry-only model')
                        _refuse_mirrored_order_paint(mesh)
                        mesh = _rewound(mesh)
                    leaves.extend(_volume_leaves(manifest, key, mesh, points))
                    return
                components = next(n for n in obj if n.tag.split('}')[-1] == 'components')
                for i, component in enumerate(components):
                    path = next((v for k, v in component.attrib.items() if k.split('}')[-1] == 'path'), None)
                    path = path.lstrip('/') if path and path.startswith('/') else posixpath.normpath(posixpath.join(posixpath.dirname(name), path)) if path else name
                    visit(path, component.get('objectid'), [transform(component)] + chain, f'{key}/{i}')

            root = models['3D/3dmodel.model'][0]
            build = next(n for n in root if n.tag.split('}')[-1] == 'build')
            for i, item in enumerate(build):
                if object_ids is not None and item.get('objectid') not in object_ids:
                    continue
                if item.get('printable', '1') != '1':
                    raise RuntimeError('nonprintable build item requires explicit selection')
                path = next((v for k, v in item.attrib.items() if k.split('}')[-1] == 'path'), None)
                path = path.lstrip('/') if path and path.startswith('/') else posixpath.normpath(posixpath.join('3D', path)) if path else '3D/3dmodel.model'
                visit(path, item.get('objectid'), [transform(item)], f'build:{i}')
        for _key, _mesh, points in leaves:
            # Shared within a decode scope: read-only, every later step makes a new array.
            points.flags.writeable = False
        return tuple(leaves)

    # One parse per decode scope (#1246): a painted fit measures several
    # scales of one plate, and the parsed leaves do not depend on the scale.
    # The meshes and point arrays are never changed in place (the writers
    # read them or deep-copy them, and each placement step below makes new
    # arrays), so sharing them is safe.
    leaves = list(painted_geometry.scoped(
        ('geometry_leaves', frozenset(object_ids) if object_ids is not None else None, painted),
        read_leaves, source=source))
    if scale != 1.0:
        leaves[:] = [(k, m, pts * scale) for k, m, pts in leaves]
    if rotation is not None:
        if item_shifts is not None or fit_by_object is not None:
            raise RuntimeError('a whole-assembly rotation cannot be combined with per-object placement')
        try:
            assembly_turn = _check_rotation(rotation)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f'assembly {exc}') from exc
        if assembly_turn is not None:
            # One matrix for every leaf (cutters included): the assembly
            # turns as one rigid body, and the bed centering below places it.
            leaves[:] = [(k, m, _rotate_points(pts, assembly_turn)) for k, m, pts in leaves]
    rotations = {}
    if fit_by_object is not None:
        if item_shifts is None:
            raise RuntimeError('a per-object fit requires the recorded item shifts that place the turned objects')
        if scale != 1.0:
            raise RuntimeError('a per-object fit cannot be combined with a resized export')
        if not isinstance(fit_by_object, dict) or not fit_by_object:
            raise RuntimeError('fit_by_object must be a mapping of object id to a per-object fit')
        exported = {str(p['object_id']) for p in manifest['parts']}
        for raw_id, raw_fit in fit_by_object.items():
            if str(raw_id) not in exported:
                raise RuntimeError(f'per-object fit names object(s) that are not exported: {raw_id}')
            if not isinstance(raw_fit, dict):
                raise RuntimeError('per-object fit must be a mapping with a rotation')
            try:
                fit_scale = float(raw_fit.get('scale') or 1.0)
            except (TypeError, ValueError) as exc:
                raise RuntimeError('per-object fit scale must be numeric') from exc
            if fit_scale != 1.0:
                raise RuntimeError('per-object fit must keep the authored scale')
            try:
                matrix = _check_rotation(raw_fit.get('rotation'))
            except (TypeError, ValueError) as exc:
                raise RuntimeError(f'per-object fit {exc}') from exc
            if matrix is None:
                raise RuntimeError('per-object fit requires a rotation')
            rotations[str(raw_id)] = matrix
    if rotations:
        object_of_leaf = {p['instance_key']: str(p['object_id']) for p in manifest['parts']}
        object_of_leaf.update({c['instance_key']: str(c['object_id'])
                               for c in manifest.get('cutters', [])})
        leaves[:] = [(key, mesh, _rotate_points(points, rotations[object_of_leaf[key]])
                      if object_of_leaf.get(key) in rotations else points)
                     for key, mesh, points in leaves]
    # Negative/modifier volumes ride along inside their own object, never as a
    # separate solid (a solid cutter collides with its body: Orca -101).
    cutter_rows = {c['instance_key']: c for c in manifest.get('cutters', [])
                   if object_ids is None or str(c['object_id']) in object_ids}
    cut_leaves = [leaf for leaf in leaves if leaf[0] in cutter_rows]
    leaves[:] = [leaf for leaf in leaves if leaf[0] not in cutter_rows]
    if len(leaves) != len(manifest['parts']):
        raise RuntimeError('geometry and selection inventory disagree')
    bounds = [_axis_extremes([ps for _, _, ps in leaves], a) for a in range(3)]
    from .printer_geometry import bed_xy
    if printer_geometry is None:
        bed, tower_bed, exclusions = (220.0, 220.0), None, ()
    else:
        if not isinstance(printer_geometry, dict) or 'bed_mm' not in printer_geometry or 'exclusions_mm' not in printer_geometry:
            raise RuntimeError('printer geometry requires bed dimensions and exclusions')
        bed = bed_xy(printer_geometry['bed_mm'])
        tower_bed, exclusions = bed, printer_geometry['exclusions_mm']
        if not isinstance(exclusions, (list, tuple)) or any(
                not isinstance(r, (list, tuple)) or len(r) != 4 or
                any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in r) or
                r[0] >= r[2] or r[1] >= r[3] for r in exclusions):
            raise RuntimeError('printer geometry has invalid exclusions')
    if preserve_layout:
        delta = [0.0, 0.0, 0.0]
    else:
        delta = [bed[a] / 2 - sum(bounds[a]) / 2 for a in (0, 1)] + [-bounds[2][0]]
        if item_shifts is None:
            delta = _tower_friendly_delta(bounds, delta, bed=bed if printer_geometry is not None else BED_MM,
                                          tower=tower_mm, exclusions=exclusions)
    if item_shifts is not None and {str(k) for k in item_shifts} != {str(p['object_id']) for p in manifest['parts']}:
        raise RuntimeError('item shifts must name exactly the source objects')
    tag = lambda name: '{' + CORE + '}' + name
    ET.register_namespace('', CORE)
    model = ET.Element(tag('model'), unit='millimeter')
    resources = ET.SubElement(model, tag('resources'))
    config = ET.Element('config')
    # One plate object per source build leaf. A single assembly makes Orca
    # treat every part as one object, so the wipe tower cannot sit between them
    # and slicing returns -101 (placeable areas / gcode conflict).
    plate = ET.SubElement(config, 'plate')
    ET.SubElement(plate, 'metadata', key='plater_id', value='1')
    build = ET.SubElement(model, tag('build'))
    records = []
    part_bounds = []
    settings_by_mesh = {}
    group_of = {}
    # Group per source build item (not object id: repeated instances of one
    # object stay separate). Parts of one build item share space by design;
    # exported as separate Orca objects they overlap and fail as G-code
    # conflicts, and auto-arrange scatters them into the tower lane. Build
    # items whose footprints overlap or touch (an inlay seated in a body that
    # the author kept as its own item, #912) are one assembly for the same
    # reason, so they are merged too (union-find over items).
    item_of = lambda instance_key: instance_key.split('/')[0]
    part_by_key = {p['instance_key']: p for p in manifest['parts']}
    leaf_boxes = {}
    for key, _mesh, points in leaves:
        # Footprints are compared where the leaves land, because per-object
        # shifts can move touching items apart or together.
        leaf_move = ([float(v) for v in item_shifts[str(part_by_key[key]['object_id'])]]
                     if item_shifts is not None else delta)
        footprint = []
        for a in (0, 1):
            low, high = _axis_extremes([points], a)
            footprint.append((low + leaf_move[a], high + leaf_move[a]))
        leaf_boxes.setdefault(item_of(key), []).append(footprint)
    # Orca's conflict checker uses extrusion paths, so touching or near-touching
    # footprints (within one perimeter-ish gap) also count as overlapping.
    touch = lambda a, b: all(a[i][0] < b[i][1] + 1 and b[i][0] < a[i][1] + 1 for i in (0, 1))
    overlapping_items = {item for item, boxes in leaf_boxes.items()
                         if any(touch(a, b) for i, a in enumerate(boxes) for b in boxes[i + 1:])}
    parent = {item: item for item in leaf_boxes}

    def find(item):
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    # Negative volumes subtract from every part of their Orca object, so an
    # item that carries cutters is never merged with another item: its cutter
    # would also cut the other item's geometry (a plug seated in a cut recess
    # would vanish). Such an item keeps its own assembly.
    cut_items = {item_of(cutter_rows[k]['instance_key']) for k, _, _ in cut_leaves}
    ordered_items = list(leaf_boxes)
    for i, first in enumerate(ordered_items):
        for second in ordered_items[i + 1:]:
            if first in cut_items or second in cut_items:
                continue
            if find(first) != find(second) and any(
                    touch(a, b) for a in leaf_boxes[first] for b in leaf_boxes[second]):
                parent[find(second)] = find(first)
    members = {}
    for item in ordered_items:
        members.setdefault(find(item), []).append(item)
    first_part_of = {}
    for part in manifest['parts']:
        first_part_of.setdefault(item_of(part['instance_key']), part)
    for root, items in members.items():
        if painted or len(items) > 1 or any(i in cut_items or i in overlapping_items for i in items):
            lead = first_part_of[items[0]]
            shared = {'name': lead.get('object_name') or lead['name'], 'parts': [], 'cutters': [], 'root': root}
            for item in items:
                group_of[item] = shared
    remapped = {}

    def remap(code):
        """painted_geometry.remap_code through this export's table, once per distinct code (#2152)."""
        value = remapped.get(code)
        if value is None:
            value = remapped[code] = painted_geometry.remap_code(code, paint_table)
        return value

    # Mesh text written directly (#2152), keyed by placeholder index: each
    # placeholder <mesh> holds its token until _splice_mesh_text puts the
    # text in its place in the serialized model.
    mesh_text = {}

    def place_mesh_text(obj, mesh, text):
        token = f'\x00MESH{len(mesh_text)}\x00'
        placeholder = ET.SubElement(obj, tag('mesh'))
        placeholder.text = token
        placeholder.tail = mesh.tail
        mesh_text[len(mesh_text)] = text

    for i, ((key, mesh, points), part) in enumerate(zip(leaves, manifest['parts']), 1):
        # inventory metadata may reorder parts: match resolved build instance.
        part = next(p for p in manifest['parts'] if p['instance_key'] == key)
        if painted:
            tool = paint_table[base_state[part['key']]] - 1
            slot = choices[f'filament:{base_state[part["key"]]}']['slot'] if identity_tools else slots[tool]
        else:
            slot = choices['part:' + part['key']]['slot']
            tool = slot - 1 if identity_tools else slots.index(slot)
        mesh_id = str(i)
        if part.get('settings'):
            settings_by_mesh[mesh_id] = part['settings']
            features_by_mesh[mesh_id] = _part_feature_filaments(part, filament_tool, feature_notes)
        group = group_of.get(item_of(part['instance_key']))
        obj = ET.SubElement(resources, tag('object'), id=mesh_id, type='model', name=part['name'])
        if measure:
            # Measure only (#1246): the placed points and the counts the
            # report carries, without copying the mesh or rewriting it. The
            # paint remap the written export runs is still run (once per
            # distinct code per scope), so a code it refuses is refused here.
            triangle_count = _child_count(mesh, 'triangles')
            if painted:
                painted_geometry.scoped(
                    ('paint_remap', key, frozenset(object_ids) if object_ids is not None else None,
                     tuple(sorted(paint_table.items()))),
                    lambda: _check_paint_remap(mesh, paint_table), source=source)
            move = [float(v) for v in item_shifts[str(part['object_id'])]] if item_shifts is not None else delta
            placed = points + np.asarray(move, dtype=np.float64)
        else:
            move = [float(v) for v in item_shifts[str(part['object_id'])]] if item_shifts is not None else delta
            placed = points + np.asarray(move, dtype=np.float64)
            # Core per-triangle material properties name resources this rebuilt
            # package does not carry; leaving them would emit a dangling
            # reference. The face colors themselves stay disclosed through the
            # inventory's face_colors_ignored note (Phase C, #1110 C10).
            # PrusaSlicer paint is translated to the paint_color form the Orca
            # destination reads, remapped through the same table (registry rule
            # mmu-segmentation-paint-translation).
            direct = _color_mesh_xml(mesh, placed, 'painted' if painted else 'plain', remap)
            if direct is not None:
                # #2152: the mesh text is written straight from the parsed
                # element (no deep copy, no ElementTree serialization of
                # its vertices and triangles), byte for byte what the
                # rewrite below produces.
                text, triangle_count = direct
                place_mesh_text(obj, mesh, text)
            else:
                new_mesh = copy.deepcopy(mesh.element() if isinstance(mesh, mesh_bytes.MeshBody) else mesh)
                for node in new_mesh.iter():
                    node.tag = tag(node.tag.split('}')[-1])
                for tri in new_mesh.find(tag('triangles')):
                    for attr in _TRIANGLE_MATERIAL_ATTRS:
                        tri.attrib.pop(attr, None)
                    mmu_key = next((k for k in tri.attrib if k.split('}')[-1] == 'mmu_segmentation'), None)
                    if painted:
                        code = tri.get('paint_color')
                        if code:
                            tri.set('paint_color', remap(code))
                        elif mmu_key is not None:
                            tri.set('paint_color', remap(tri.get(mmu_key)))
                    else:
                        tri.attrib.pop('paint_color', None)
                    if mmu_key is not None:
                        del tri.attrib[mmu_key]
                count = 0
                for vertex, xyz in zip(new_mesh.find(tag('vertices')), placed.tolist()):
                    count += 1
                    for a, axis in enumerate(('x', 'y', 'z')):
                        vertex.set(axis, repr(xyz[a]))
                placed = placed[:count]
                obj.append(new_mesh)
                triangle_count = len(new_mesh.find(tag('triangles')))
        if group is not None:
            # Volumes of one source object stay one Orca object (assembly of
            # parts); separate objects would overlap and fail as G-code conflicts.
            group['parts'].append((mesh_id, part['name'], tool))
        else:
            obj_config = ET.SubElement(config, 'object', id=mesh_id)
            ET.SubElement(obj_config, 'metadata', key='name', value=part['name'])
            ET.SubElement(obj_config, 'metadata', key='extruder', value=str(tool + 1))
            pc = ET.SubElement(obj_config, 'part', id=mesh_id, subtype='normal_part')
            ET.SubElement(pc, 'metadata', key='name', value=part['name'])
            ET.SubElement(pc, 'metadata', key='extruder', value=str(tool + 1))
            _write_part_settings(pc, part.get('settings'), features_by_mesh.get(mesh_id, ()))
            instance = ET.SubElement(plate, 'model_instance')
            ET.SubElement(instance, 'metadata', key='object_id', value=mesh_id)
            ET.SubElement(instance, 'metadata', key='instance_id', value='0')
            ET.SubElement(build, tag('item'), objectid=mesh_id, printable='1')
        box = [_axis_extremes([placed], a) for a in range(3)]
        if printer_geometry is not None:
            # Check the exact transformed vertices, not source or assembly bounds.
            # This also applies to towerless jobs and pre-planned item shifts.
            dims = printer_geometry['bed_mm']
            max_z = float(dims[2]) if isinstance(dims, (list, tuple)) and len(dims) > 2 else None
            if max_z is not None and (not math.isfinite(max_z) or max_z <= 0):
                raise RuntimeError('target printer height is invalid')
            if (not np.isfinite(placed).all()
                    or any(box[a][0] < -1e-6 or box[a][1] > bed[a] + 1e-6 for a in (0, 1))
                    or box[2][0] < -1e-3
                    or (max_z is not None and box[2][1] > max_z + 1e-6)):
                raise RuntimeError('placed part does not fit the target printer build volume')
            if exclusions:
                from .orca_adapter import _hull
                from .printer_geometry import check_exclusions_for_hulls
                check_exclusions_for_hulls({part['key']: _hull([tuple(p) for p in placed[:, :2].tolist()])},
                                           exclusions)
        part_bounds.append(box)
        # orca_object names the Orca object this part was written into: touching build items and
        # the volumes of one item share one object, so G-code labels count these, not source parts.
        records.append({'part_key': part['key'], 'build_key': key, 'tool': tool, 'slot': slot,
                        'vertices': len(points), 'triangles': triangle_count,
                        'bounds_mm': box,
                        'orca_object': f"group:{group['root']}" if group is not None else f'mesh:{mesh_id}'})
    next_id = len(leaves) + 1
    cutter_bounds = {}
    for key, mesh, points in cut_leaves:
        row = cutter_rows[key]
        group = group_of[item_of(row['instance_key'])]
        move = [float(v) for v in item_shifts[str(row['object_id'])]] if item_shifts is not None else delta
        cut_id = str(next_id)
        next_id += 1
        obj = ET.SubElement(resources, tag('object'), id=cut_id, type='model', name=row['name'])
        placed = points + np.asarray(move, dtype=np.float64)
        direct = None if measure else _color_mesh_xml(mesh, placed, 'cutter')
        if direct is not None:
            place_mesh_text(obj, mesh, direct[0])
        elif not measure:
            new_mesh = copy.deepcopy(mesh.element() if isinstance(mesh, mesh_bytes.MeshBody) else mesh)
            for node in new_mesh.iter():
                node.tag = tag(node.tag.split('}')[-1])
                node.attrib.pop('paint_color', None)
            count = 0
            for vertex, xyz in zip(new_mesh.find(tag('vertices')), placed.tolist()):
                count += 1
                for a, axis in enumerate(('x', 'y', 'z')):
                    vertex.set(axis, repr(xyz[a]))
            placed = placed[:count]
            for tri in new_mesh.find(tag('triangles')):
                for attr in _TRIANGLE_MATERIAL_ATTRS:
                    tri.attrib.pop(attr, None)
                for key in [k for k in tri.attrib if k.split('}')[-1] == 'mmu_segmentation']:
                    del tri.attrib[key]
            obj.append(new_mesh)
        if row.get('settings'):
            settings_by_mesh[cut_id] = row['settings']
        # A modifier with its own extruder (#1155) prints its region with that
        # filament: written as the tool the same decisions give the filament,
        # like a part. With no tool in this job it is unknown usage: not
        # written (the body's tool prints the region) and named in the report.
        modifier_tool = None
        if row.get('modifier_extruder'):
            modifier_tool = filament_tool(int(row['modifier_extruder']))
            if modifier_tool is None:
                feature_notes.append({
                    'key': 'extruder', 'where': f"modifier {row['key']} ({row['name']})",
                    'source_value': row['modifier_extruder'], 'status': 'unknown', 'written': None,
                    'reason': f"modifier part names filament {row['modifier_extruder']}, which no "
                              "tool of this job loads; recorded as unknown usage, the body's tool "
                              'prints the region'})
        group['cutters'].append((cut_id, row['name'], row['subtype'], modifier_tool))
        # The report's part rows carry bounds but cutter rows never did, so
        # the merged-placement proof compared part-only landed bounds
        # against all-volume authored bounds and refused sound exports
        # whose cutter reaches past the body (P2-85).
        box = [_axis_extremes([placed], a) for a in range(3)]
        oid = str(row['object_id'])
        prev = cutter_bounds.get(oid)
        cutter_bounds[oid] = box if prev is None else [
            (min(prev[a][0], box[a][0]), max(prev[a][1], box[a][1])) for a in range(3)]
    for group in {id(g): g for g in group_of.values()}.values():
        wrapper_id = str(next_id)
        next_id += 1
        wrapper = ET.SubElement(resources, tag('object'), id=wrapper_id, type='model', name=group['name'])
        comps = ET.SubElement(wrapper, tag('components'))
        obj_config = ET.SubElement(config, 'object', id=wrapper_id)
        ET.SubElement(obj_config, 'metadata', key='name', value=group['name'])
        ET.SubElement(obj_config, 'metadata', key='extruder', value=str(group['parts'][0][2] + 1))
        for mesh_id, name, tool in group['parts']:
            ET.SubElement(comps, tag('component'), objectid=mesh_id)
            pc = ET.SubElement(obj_config, 'part', id=mesh_id, subtype='normal_part')
            ET.SubElement(pc, 'metadata', key='name', value=name)
            ET.SubElement(pc, 'metadata', key='extruder', value=str(tool + 1))
            _write_part_settings(pc, settings_by_mesh.get(mesh_id), features_by_mesh.get(mesh_id, ()))
        for cut_id, name, subtype, modifier_tool in group['cutters']:
            ET.SubElement(comps, tag('component'), objectid=cut_id)
            pc = ET.SubElement(obj_config, 'part', id=cut_id, subtype=subtype)
            ET.SubElement(pc, 'metadata', key='name', value=name)
            if modifier_tool is not None:
                ET.SubElement(pc, 'metadata', key='extruder', value=str(modifier_tool))
            _write_part_settings(pc, settings_by_mesh.get(cut_id))
        instance = ET.SubElement(plate, 'model_instance')
        ET.SubElement(instance, 'metadata', key='object_id', value=wrapper_id)
        ET.SubElement(instance, 'metadata', key='instance_id', value='0')
        ET.SubElement(build, tag('item'), objectid=wrapper_id, printable='1')
    if group_of:
        # Tower clearance is per printed object, i.e. per assembly.
        merged = {}
        for record, box in zip(records, part_bounds):
            item = item_of(record['build_key'])
            oid = group_of[item]['root'] if item in group_of else item
            prev = merged.get(oid)
            merged[oid] = box if prev is None else [(min(prev[a][0], box[a][0]), max(prev[a][1], box[a][1])) for a in range(3)]
        part_bounds = list(merged.values())
    # Height-based color changes (#870): carry the source's per-layer tool
    # changes into the exported geometry, remapped onto the job's tools, so
    # Orca emits them at their heights. In 'pause' mode (a single-extruder job
    # whose operator chose manual swaps) each change becomes a pause instead.
    layer_payload, layer_report = None, None
    layer_expected = 0  # height color changes the written package must carry (#1525)
    if manifest.get('layer_changes'):
        from . import layer_gcode
        with zipfile.ZipFile(source) as archive:
            xml = archive.read(layer_gcode.MEMBER)
            if object_ids is not None and 'Metadata/model_settings.config' in archive.namelist():
                plate_id = layer_gcode.plate_id_for_objects(
                    archive.read('Metadata/model_settings.config'), object_ids)
                if plate_id is None:
                    xml = None
                else:
                    xml = layer_gcode.for_plate(xml, plate_id)
        if xml is not None:
            layer_expected = len(layer_gcode.tool_changes(layer_gcode.parse(xml)))
        if xml is None:
            layer_report = {'kept': 0, 'dropped': len(manifest['layer_changes']),
                            'reason': 'the exported objects are not on a plate the per-layer entries name'}
        elif layer_mode == 'pause':
            layer_payload, layer_report = layer_gcode.as_pauses(xml, z_scale=scale or 1.0)
        else:
            tool_map = {}
            for row in manifest['layer_changes']:
                ext = row.get('source_extruder')
                if not ext or ext in tool_map:
                    continue
                if painted and ext in paint_table:
                    tool_map[ext] = paint_table[ext]
                    continue
                selection = choices.get(f'filament:{ext}')
                if selection is None:
                    part = next((p for p in full_parts if p.get('source_extruder') == ext), None)
                    selection = choices.get('part:' + part['key']) if part else None
                if selection is None:
                    continue
                tool_map[ext] = selection['slot'] if identity_tools else slots.index(selection['slot']) + 1
            # Phase C (#1110 C7): align the in-export path with remap_archive —
            # a tool change whose extruder has no mapping refuses, never drops
            # silently. (The member-level remap() drop behavior stays for its
            # other callers; this caller has the decisions to know better.)
            unresolved = sorted({row['source_extruder']
                                 for row in layer_gcode.tool_changes(layer_gcode.parse(xml))
                                 if row['source_extruder'] not in tool_map})
            if unresolved:
                raise RuntimeError(f'per-layer tool change(s) to source extruder(s) {unresolved} '
                                   'have no slot choice; refusing rather than drop them')
            layer_payload, layer_report = layer_gcode.remap(xml, tool_map, z_scale=scale or 1.0)
        if layer_report is not None and not layer_report.get('kept'):
            layer_payload = None
    from . import layer_gcode as _layer_gcode_module
    from .package_remap import write_package_atomically
    if measure:
        # Measure only (#1246): the verdicts a fit reads -- every part's
        # placed bounds, the build bounds and the prime tower placement
        # (which raises exactly as below when no position clears the parts)
        # -- with no package built, serialized or written.
        towers = prime_tower_candidates(part_bounds, bed=tower_bed, tower=tower_mm, exclusions=exclusions)
        tower = towers[0] if towers else None
        return mapping, {'source_sha256': digest(source), 'converted_sha256': None,
                         'measure_only': True, 'parts': records,
                         **({'layer_changes': layer_report} if layer_report is not None else {}),
                         **({'cutter_bounds_by_object': cutter_bounds} if cutter_bounds else {}),
                         'build_bounds_mm': bounds, 'translation_mm': delta if item_shifts is None else None,
                         'merged_placement': item_shifts is not None,
                         'prime_tower_xy_mm': list(tower) if tower else None,
                         'prime_tower_candidates_mm': [list(t) for t in towers]}
    payload = {'[Content_Types].xml': '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>',
               '_rels/.rels': '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>',
               '3D/3dmodel.model': _splice_mesh_text(ET.tostring(model, encoding='utf-8', xml_declaration=True),
                                                     mesh_text),
               'Metadata/model_settings.config': ET.tostring(config, encoding='utf-8', xml_declaration=True)}
    if layer_payload is not None:
        payload[_layer_gcode_module.MEMBER] = layer_payload
    # Remap integrity (#1525): before anything is written, the rebuilt
    # package must carry every non-printing volume of the exported objects,
    # every printable part, only this job's tools, every painted triangle
    # and every height color change, or the export refuses by name.
    from .remap_integrity import verify_rebuilt_package
    painted_triangles = 0
    if painted:
        part_of = {p['key']: p for p in manifest['parts']}
        for record in records:
            painted_triangles += record['triangles'] - painted_geometry.leaf_states(
                source, part_of[record['part_key']])['unpainted']
    verify_rebuilt_package(
        payload, roles=collections.Counter(row['subtype'] for row in cutter_rows.values()),
        printable_parts=len(records), tools={int(tool) + 1 for tool in mapping},
        painted_triangles=painted_triangles, layer_entries=layer_expected,
        layer_kind='pause' if layer_mode == 'pause' else 'tool_change')
    # Staged write (Phase C, #1110 C1): a failure during the write itself can
    # no longer leave a truncated destination; the staging file validates
    # (zip integrity) before it replaces the target.
    # Prove the tower before replacing an existing destination.
    towers = prime_tower_candidates(part_bounds, bed=tower_bed, tower=tower_mm, exclusions=exclusions)
    # zlib's fastest level, as delivery.py and gcode_3mf.py use: a third of the time on a large
    # painted model for a file the slicer reads once (#2230).
    write_package_atomically(target, payload, compresslevel=1)
    tower = towers[0] if towers else None  # None: a towerless plan (#832)
    carried_features = {(record['part_key'], key)
                        for record, mesh_id in zip(records, (str(i) for i in range(1, len(records) + 1)))
                        for key, _tool in features_by_mesh.get(mesh_id, ())}
    dropped_part_settings = [{'part_key': row['key'], 'key': key}
                             for row in list(manifest['parts']) + list(manifest.get('cutters', []))
                             for key in _dropped_part_settings(row.get('settings'))
                             if (row['key'], key) not in carried_features]
    # Print-wide feature filaments (#1155): the rebuilt package carries no
    # project settings and names a tool on every object and part, so the
    # print-wide values never apply to it; each one that names a filament is
    # named here with the tool the same decisions give it, never dropped
    # silently.
    from .package_remap import FEATURE_FILAMENT_KEYS, _filament_number
    with zipfile.ZipFile(source) as _archive:
        try:
            _project = (json.loads(_archive.read('Metadata/project_settings.config'))
                        if 'Metadata/project_settings.config' in source_members else {})
        except ValueError:
            _project = {}
    for key in FEATURE_FILAMENT_KEYS:
        if not isinstance(_project, dict) or key not in _project:
            continue
        value = _filament_number(_project[key])
        if value == 0:
            continue
        tool = filament_tool(value) if value is not None else None
        feature_notes.append({'key': key, 'where': 'project', 'source_value': _project[key],
                              'status': 'not_carried' if tool is not None else 'unknown',
                              'tool_filament': tool, 'written': None,
                              'reason': 'the rebuilt export carries no print-wide settings; every '
                                        'object and part names its own tool'
                                        + ('' if tool is not None else
                                           '; the value names no filament this job loads, '
                                           'recorded as unknown usage')})
    governing = ['author-intent-allowlist']
    if any(b'mmu_segmentation' in painted_geometry.model_member(source, name)
           for name in source_members if name.lower().endswith('.model')):
        governing.append('mmu-segmentation-paint-translation')
    return mapping, {'source_sha256': digest(source), 'converted_sha256': digest(target), 'parts': records,
                     'dropped_members': sorted(set(source_members) - set(payload)),
                     'dropped_part_settings': dropped_part_settings,
                     'feature_filaments': feature_notes,
                     'governing_rules': governing,
                     **({'layer_changes': layer_report} if layer_report is not None else {}),
                     **({'cutter_bounds_by_object': cutter_bounds} if cutter_bounds else {}),
                     'build_bounds_mm': bounds, 'translation_mm': delta if item_shifts is None else None, 'merged_placement': item_shifts is not None, 'prime_tower_xy_mm': list(tower) if tower else None,
                     'prime_tower_candidates_mm': [list(t) for t in towers],
                     **({'fit_by_object': {oid: {'rotation': matrix} for oid, matrix in rotations.items()}} if rotations else {}),
                     'policy': 'all mesh leaves as independent build items; component transforms; one rigid translation; float64 XML'
                     if not rotations else
                     'all mesh leaves as independent build items; component transforms; per-object yaw rotations about the world origin, each composed with its per-object translation; float64 XML'}


def export_volume_plate(source, target, scale=1.0, rotation=None, bed=None):
    """Single-filament 3MF that keeps negative/modifier volumes inside their object.

    Same placement contract as orca_adapter.export_geometry (optional rigid
    rotation, uniform scale, center XY on ``bed`` -- the target printer's (x, y)
    bed, the 220 mm AD5X bed when omitted -- lowest printed vertex on Z0) but
    cutters stay typed volumes so Orca subtracts them instead of printing them
    as a colliding solid.
    """
    from .orca_adapter import _check_rotation, _rotate
    from . import source_colors
    scale = float(scale) if scale is not None else 1.0
    if not scale > 0:
        raise ValueError('scale must be greater than 0')
    rotation = _check_rotation(rotation)
    manifest = inventory(source)
    kind = {p['instance_key']: (p, p.get('subtype', 'normal_part'))
            for p in manifest['parts'] + manifest.get('cutters', [])}
    from . import mesh_fast
    import numpy as np
    with zipfile.ZipFile(source) as archive:
        # PrusaSlicer volumes (#1260) are split by inventory; a model config
        # that cannot be read leaves them unknown, which refuses here.
        prusa_layout = source_colors.prusa_volume_layout(archive, strict=True)
        models = {}
        fast_tables_by_model = {}
        et_models = {}

        def _load_et_mesh(mname, oid, mirrored):
            if mname not in et_models:
                with zipfile.ZipFile(source) as lazy_archive:
                    eroot = ET.fromstring(painted_geometry.read_member(lazy_archive, mname))
                require_millimeter(eroot)
                et_models[mname] = {
                    n.get('id'): n for r in eroot if r.tag.split('}')[-1] == 'resources'
                    for n in r if n.tag.split('}')[-1] == 'object'
                }
            eobj = et_models[mname][oid]
            emesh = next(n for n in eobj if n.tag.split('}')[-1] == 'mesh')
            return _rewound(emesh) if mirrored else emesh

        for name in archive.namelist():
            if name.endswith('.model'):
                structure, fast_tables = mesh_fast.archive_tables(archive, name)
                if (not prusa_layout and fast_tables is not None
                        and all(isinstance(t, mesh_fast.MeshTable) and t.plain_xml for t in fast_tables.values())):
                    root = ET.fromstring(structure)
                    fast_tables_by_model[name] = fast_tables
                else:
                    root = ET.fromstring(painted_geometry.read_member(archive, name))
                require_millimeter(root)
                models[name] = (root, {n.get('id'): n for r in root if r.tag.split('}')[-1] == 'resources'
                                       for n in r if n.tag.split('}')[-1] == 'object'})
        leaves = []

        def transform(node):
            values = list(map(float, node.get('transform', ' '.join(map(str, IDENTITY))).split()))
            if len(values) != 12 or not all(math.isfinite(v) for v in values):
                raise RuntimeError('invalid 3MF transform')
            return values

        def visit(name, oid, chain, key, item_id):
            obj = models[name][1][oid]
            mesh = next((n for n in obj if n.tag.split('}')[-1] == 'mesh'), None)
            if mesh is not None:
                model_tables = fast_tables_by_model.get(name)
                if model_tables is not None and oid in model_tables:
                    table = model_tables[oid]
                    pts_arr = np.asarray(table.vertices, dtype=np.float64).reshape((-1, 3))
                    for m in chain:
                        pts_arr = _transform_points(pts_arr, m)
                    if rotation is not None:
                        pts_arr = _rotate_points(pts_arr, rotation)
                    if scale != 1.0:
                        pts_arr = pts_arr * scale
                    mirrored = transform_mirrors(chain)
                    leaf_mesh = _TableMesh(
                        tail=mesh.tail, table=table, mirrored=mirrored,
                        load_et=lambda mname=name, moid=oid, mmir=mirrored: _load_et_mesh(mname, moid, mmir),
                    )
                    leaves.append((key, item_id, leaf_mesh, pts_arr))
                    return
                verts = next(n for n in mesh if n.tag.split('}')[-1] == 'vertices')
                pts = []
                for vertex in verts:
                    pt = tuple(float(vertex.get(k)) for k in ('x', 'y', 'z'))
                    for m in chain:
                        pt = _apply(m, pt)
                    if rotation is not None:
                        pt = _rotate(pt, rotation)
                    pts.append(tuple(c * scale for c in pt))
                # Color paint is dropped below, so a mirrored leaf can be
                # rewound to keep its normals outward, unless it carries
                # support or seam paint, which the export keeps (#1195).
                if transform_mirrors(chain):
                    _refuse_mirrored_order_paint(mesh)
                    mesh = _rewound(mesh)
                # A PrusaSlicer volume split (#1260) gives each volume its own leaf.
                for sub_key, sub_mesh, sub_pts in _volume_leaves(manifest, key, mesh, pts):
                    leaves.append((sub_key, item_id, sub_mesh, sub_pts))
                return
            comps = next(n for n in obj if n.tag.split('}')[-1] == 'components')
            for i, comp in enumerate(comps):
                path = next((v for k, v in comp.attrib.items() if k.split('}')[-1] == 'path'), None)
                path = path.lstrip('/') if path and path.startswith('/') else posixpath.normpath(posixpath.join(posixpath.dirname(name), path)) if path else name
                visit(path, comp.get('objectid'), [transform(comp)] + chain, f'{key}/{i}', item_id)

        root = models['3D/3dmodel.model'][0]
        build = next(n for n in root if n.tag.split('}')[-1] == 'build')
        for i, item in enumerate(build):
            if item.get('printable', '1') != '1':
                raise RuntimeError('nonprintable build item requires explicit selection')
            path = next((v for k, v in item.attrib.items() if k.split('}')[-1] == 'path'), None)
            path = path.lstrip('/') if path and path.startswith('/') else posixpath.normpath(posixpath.join('3D', path)) if path else '3D/3dmodel.model'
            visit(path, item.get('objectid'), [transform(item)], f'build:{i}', i)
    if set(k for k, *_ in leaves) != set(kind):
        raise RuntimeError('geometry and volume inventory disagree')
    lo = [math.inf, math.inf, math.inf]
    hi = [-math.inf, -math.inf, -math.inf]
    has_printed = False
    for k, _, _, pts in leaves:
        if kind[k][1] != 'normal_part':
            continue
        if isinstance(pts, np.ndarray):
            if not len(pts):
                continue
            has_printed = True
            c_lo = pts.min(axis=0)
            c_hi = pts.max(axis=0)
            for a in range(3):
                lo[a] = min(lo[a], float(c_lo[a]))
                hi[a] = max(hi[a], float(c_hi[a]))
        else:
            for pt in pts:
                has_printed = True
                for a in range(3):
                    lo[a] = min(lo[a], pt[a])
                    hi[a] = max(hi[a], pt[a])
    if not has_printed:
        raise RuntimeError('3MF contains no printable volume')
    bounds = [(lo[a], hi[a]) for a in range(3)]
    center = [float(v) / 2 for v in (bed or (220.0, 220.0))[:2]]
    delta = [center[a] - sum(bounds[a]) / 2 for a in (0, 1)] + [-bounds[2][0]]
    tag = lambda name: '{' + CORE + '}' + name
    ET.register_namespace('', CORE)
    model = ET.Element(tag('model'), unit='millimeter')
    resources = ET.SubElement(model, tag('resources'))
    config = ET.Element('config')
    plate = ET.SubElement(config, 'plate')
    ET.SubElement(plate, 'metadata', key='plater_id', value='1')
    out_build = ET.SubElement(model, tag('build'))
    groups, next_id, counts = {}, 1, {}
    mesh_xml = {}
    recorded = []  # (mesh id, source points, faces) of each directly written mesh, for the mesh sidecar
    fallback = False
    for key, item_id, mesh, pts in leaves:
        part, subtype = kind[key]
        mesh_id = str(next_id)
        next_id += 1
        obj = ET.SubElement(resources, tag('object'), id=mesh_id, type='model', name=part['name'])
        inner = _plain_mesh_xml(mesh, pts, delta)
        if inner is not None:
            # #1940: write the mesh text directly. The placeholder keeps the
            # element's place and tail in the tree; its token is replaced by
            # the same bytes ElementTree would have written for the mesh.
            inner, faces = inner
            token = f'\x00MESH{len(mesh_xml)}\x00'
            placeholder = ET.SubElement(obj, tag('mesh'))
            placeholder.text = token
            placeholder.tail = mesh.tail
            mesh_xml[token.encode()] = inner.encode('utf-8')
            recorded.append((mesh_id, pts, faces))
        else:
            fallback = True
            if isinstance(mesh, _TableMesh):
                mesh = mesh.load_et()
                pts = [tuple(float(v) for v in row) for row in pts.tolist()] if isinstance(pts, np.ndarray) else pts
            new_mesh = copy.deepcopy(mesh)
            for node in new_mesh.iter():
                node.tag = tag(node.tag.split('}')[-1])
                node.attrib.pop('paint_color', None)
                for key in [k for k in node.attrib if k.split('}')[-1] == 'mmu_segmentation']:
                    del node.attrib[key]
                if node.tag.split('}')[-1] == 'triangle':
                    for attr in ('pid', 'p1', 'p2', 'p3'):
                        node.attrib.pop(attr, None)
            for vertex, pt in zip(new_mesh.find(tag('vertices')), pts):
                for a, axis in enumerate(('x', 'y', 'z')):
                    vertex.set(axis, repr(pt[a] + delta[a]))
            obj.append(new_mesh)
        counts[subtype] = counts.get(subtype, 0) + 1
        groups.setdefault(item_id, {'name': part.get('object_name') or part['name'], 'vols': []})['vols'].append(
            (mesh_id, part['name'], subtype, part.get('settings')))
    for group in groups.values():
        if not any(sub == 'normal_part' for _, _, sub, _ in group['vols']):
            raise RuntimeError('object has only negative/modifier volumes')
        wrapper_id = str(next_id)
        next_id += 1
        wrapper = ET.SubElement(resources, tag('object'), id=wrapper_id, type='model', name=group['name'])
        comps = ET.SubElement(wrapper, tag('components'))
        obj_config = ET.SubElement(config, 'object', id=wrapper_id)
        ET.SubElement(obj_config, 'metadata', key='name', value=group['name'])
        ET.SubElement(obj_config, 'metadata', key='extruder', value='1')
        for mesh_id, name, subtype, settings in group['vols']:
            ET.SubElement(comps, tag('component'), objectid=mesh_id)
            pc = ET.SubElement(obj_config, 'part', id=mesh_id, subtype=subtype)
            ET.SubElement(pc, 'metadata', key='name', value=name)
            if subtype == 'normal_part':
                ET.SubElement(pc, 'metadata', key='extruder', value='1')
            _write_part_settings(pc, settings)
        instance = ET.SubElement(plate, 'model_instance')
        ET.SubElement(instance, 'metadata', key='object_id', value=wrapper_id)
        ET.SubElement(instance, 'metadata', key='instance_id', value='0')
        ET.SubElement(out_build, tag('item'), objectid=wrapper_id, printable='1')
    from .package_remap import write_package_atomically
    model_bytes = ET.tostring(model, encoding='utf-8', xml_declaration=True)
    from . import mesh_sidecar
    skeleton = model_bytes
    for token, inner in mesh_xml.items():
        model_bytes = model_bytes.replace(b'<mesh>' + token + b'</mesh>', b'<mesh>' + inner + b'</mesh>', 1)
        skeleton = skeleton.replace(
            b'<mesh>' + token + b'</mesh>',
            b'<mesh><vertices>' + mesh_sidecar.PLACEHOLDER_VERTEX.encode() + b'</vertices><triangles>'
            + mesh_sidecar.PLACEHOLDER_TRIANGLE.encode() + b'</triangles></mesh>', 1)
    mesh_sidecar.discard(target)
    write_package_atomically(target, {
        '[Content_Types].xml': '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>',
        '_rels/.rels': '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>',
        '3D/3dmodel.model': model_bytes,
        'Metadata/model_settings.config': ET.tostring(config, encoding='utf-8', xml_declaration=True)})
    placed = [(bounds[a][0] + delta[a], bounds[a][1] + delta[a]) for a in range(3)]
    if recorded and not fallback:
        # Later intake steps (the copies clone arrangement) read these tables
        # instead of parsing the model XML we just wrote (#1790, #1940).
        import numpy as np
        offset = np.asarray(delta, dtype=np.float64)
        mesh_sidecar.write(target, [skeleton.decode('utf-8')],
                           [(mesh_id, np.asarray(pts, dtype=np.float64).reshape((-1, 3)) + offset,
                             np.asarray(faces, dtype=np.int32)) for mesh_id, pts, faces in recorded])
    res = {'volumes': counts, 'build_bounds_mm': bounds, 'translation_mm': delta, 'placed_bounds_mm': placed,
           'converted_sha256': digest(target),
           'policy': 'printed volumes plus typed negative/modifier volumes per object; rigid translation; float64 XML'}
    if scale != 1.0:
        res['uniform_scale'] = str(scale)
    if rotation is not None:
        res['rotation_matrix'] = rotation
    return res


_UNSAFE_ATTR = re.compile('[&<>"\r\n\t]')
_DROPPED_TRIANGLE_ATTRS = frozenset(('paint_color', 'pid', 'p1', 'p2', 'p3'))


def _plain_text(text):
    """Indentation only: ElementTree writes whitespace text as is (cdata escapes just & < >)."""
    return text is None or not text.strip()


class _TableMesh:
    """Shared MeshTable leaf proxy for direct 3MF volume-plate writing (#1779)."""

    def __init__(self, *, tail, table, mirrored, load_et):
        self.tail = tail
        self.table = table
        self.mirrored = mirrored
        self.load_et = load_et


def _plain_mesh_xml(mesh, pts, delta):
    """The text ElementTree writes between ``<mesh>`` and ``</mesh>`` for a leaf, or None (#1940).

    ``export_volume_plate`` used to deep copy every mesh element and serialize
    the copy, which cost ~26 s for a 358k triangle part. This writes the same
    bytes straight from the parsed element: ``<vertices>`` and ``<triangles>``
    only, bare ``x y z`` vertices, triangle attributes in their source order
    minus color paint, material ids and ``mmu_segmentation``. Anything else
    (extra children, namespaced or unusual attributes, text that needs
    escaping, an empty body) returns None and the caller keeps the
    ElementTree path.
    """
    if isinstance(mesh, _TableMesh):
        layout = mesh.table.xml_layout
        if not mesh.table.plain_xml or layout is None:
            return None
        mesh_text, verts_text, verts_tail, v_mid, v_last, tris_text, tris_tail, t_mid, t_last = layout
        import numpy as np
        shifted = np.asarray(pts, dtype=np.float64).reshape((-1, 3)) + np.asarray(delta, dtype=np.float64)
        if not len(shifted) or not len(mesh.table.triangles):
            return None
        faces = mesh.table.triangles[:, [0, 2, 1]] if mesh.mirrored else mesh.table.triangles
        v_body = v_mid.join(f'<vertex x="{x!r}" y="{y!r}" z="{z!r}" />' for x, y, z in shifted.tolist()) + v_last
        t_body = t_mid.join(f'<triangle v1="{a}" v2="{b}" v3="{c}" />' for a, b, c in faces.tolist()) + t_last
        text = f'{mesh_text}<vertices>{verts_text}{v_body}</vertices>{verts_tail}<triangles>{tris_text}{t_body}</triangles>{tris_tail}'
        return text, faces

    def local(node):
        return node.tag.split('}')[-1]

    kids = list(mesh)
    if mesh.attrib or len(kids) != 2 or [local(k) for k in kids] != ['vertices', 'triangles']:
        return None
    verts, tris = kids
    if verts.attrib or tris.attrib or not len(verts) or not len(tris) or len(verts) != len(pts):
        return None
    if not all(_plain_text(t) for t in (mesh.text, verts.text, verts.tail, tris.text, tris.tail)):
        return None
    d0, d1, d2 = delta
    vertex_parts = []
    for vertex, pt in zip(verts, pts):
        if len(vertex) or vertex.text or list(vertex.attrib) != ['x', 'y', 'z'] or not _plain_text(vertex.tail):
            return None
        tail = vertex.tail or ''
        vertex_parts.append(f'<vertex x="{pt[0] + d0!r}" y="{pt[1] + d1!r}" z="{pt[2] + d2!r}" />{tail}')
    triangle_parts = []
    faces = []
    for tri in tris:
        if len(tri) or tri.text or not _plain_text(tri.tail):
            return None
        try:
            faces.append((int(tri.attrib['v1']), int(tri.attrib['v2']), int(tri.attrib['v3'])))
        except (KeyError, ValueError):
            return None
        attrs = []
        for name, value in tri.attrib.items():
            if name in _DROPPED_TRIANGLE_ATTRS or name.split('}')[-1] == 'mmu_segmentation':
                continue
            if '{' in name or '}' in name or _UNSAFE_ATTR.search(value):
                return None
            attrs.append(f'{name}="{value}"')
        triangle_parts.append('<triangle' + ''.join(' ' + a for a in attrs) + f' />{tri.tail or ""}')
    text = (f'{mesh.text or ""}<vertices>{verts.text or ""}{"".join(vertex_parts)}</vertices>{verts.tail or ""}'
            f'<triangles>{tris.text or ""}{"".join(triangle_parts)}</triangles>{tris.tail or ""}')
    return text, faces


_TRIANGLE_MATERIAL_ATTRS = ('pid', 'p1', 'p2', 'p3')
_PAINT_IN_PLACE, _PAINT_TRANSLATED = 1, 2


def _color_triangle_plan(keys, mode):
    """How export_color_geometry's ElementTree rewrite treats a triangle with these
    attribute names, in this order, as ``(format, getter, paint kind, paint arg)``;
    None when the direct writer does not reproduce it (#2152).

    The rewrite drops the core material ids (``pid``, ``p1``-``p3``) and the
    first ``mmu_segmentation`` (any namespace). A painted export remaps
    ``paint_color`` in place, or translates the PrusaSlicer code into a new
    ``paint_color`` written last; an unpainted one drops ``paint_color``. A
    cutter drops ``paint_color`` and every ``mmu_segmentation``. A kept
    namespaced attribute, or a triangle carrying both paint spellings (the
    rewrite then depends on the value), takes the ElementTree path.
    """
    mmu = [key for key in keys if key.split('}')[-1] == 'mmu_segmentation']
    drop = set(_TRIANGLE_MATERIAL_ATTRS)
    kind, arg = None, None
    if mode == 'cutter':
        drop.update(mmu)
        drop.add('paint_color')
    else:
        if mmu:
            drop.add(mmu[0])
        if mode == 'plain':
            drop.add('paint_color')
        elif 'paint_color' in keys:
            if mmu:
                return None
            kind = _PAINT_IN_PLACE
        elif mmu:
            kind, arg = _PAINT_TRANSLATED, mmu[0]
    kept = [key for key in keys if key not in drop]
    if len(kept) < 2 or any('{' in key or '}' in key for key in kept):
        return None
    if kind == _PAINT_IN_PLACE:
        arg = kept.index('paint_color')
    names = kept + (['paint_color'] if kind == _PAINT_TRANSLATED else [])
    fmt = '<triangle' + ''.join(f' {name}="{{}}"' for name in names) + ' />{}'
    return fmt, itemgetter(*kept), kind, arg


def _color_mesh_xml(mesh, placed, mode, remap=None):
    """The text ElementTree writes between ``<mesh>`` and ``</mesh>`` for
    export_color_geometry's rewrite of one leaf, as ``(text, triangle count)``,
    or None (#2152).

    The rewrite deep-copied the mesh, retagged it to the core namespace,
    edited each triangle's attributes (``_color_triangle_plan``; ``mode`` is
    'painted', 'plain' or 'cutter', ``remap`` the painted export's
    ``paint_color`` remap) and set each vertex to ``repr`` of its ``placed``
    row, then serialized it through ElementTree. This writes the same bytes
    from the parsed element without copying it, the way ``_plain_mesh_xml``
    does for the volume plate (#1940): ``<vertices>`` and ``<triangles>`` only,
    bare ``x y z`` vertices, triangle attributes in the rewrite's order.
    Anything else (extra children or attributes, text or values that need
    escaping, an empty body) returns None and the caller keeps the
    ElementTree path. A ``mesh_text.MeshBody`` is rewritten as bytes, to the
    same text (#2230).
    """
    if isinstance(mesh, mesh_bytes.MeshBody):
        return mesh.rewritten(placed, remap if mode == 'painted' else None), mesh.triangle_count

    def local(tag):
        return tag.split('}')[-1]

    kids = list(mesh)
    if mesh.attrib or len(kids) != 2 or [local(k.tag) for k in kids] != ['vertices', 'triangles']:
        return None
    verts, tris = kids
    if verts.attrib or tris.attrib or not len(verts) or not len(tris) or len(verts) != len(placed):
        return None
    if not all(_plain_text(t) for t in (mesh.text, verts.text, verts.tail, tris.text, tris.tail)):
        return None
    if any(local(t) != 'vertex' for t in {v.tag for v in verts}) or \
            any(local(t) != 'triangle' for t in {t.tag for t in tris}):
        return None
    vertex_tails = []
    for vertex in verts:
        if len(vertex) or vertex.text or tuple(vertex.attrib) != ('x', 'y', 'z'):
            return None
        vertex_tails.append(vertex.tail or '')
    if not all(_plain_text(t) for t in set(vertex_tails)):
        return None
    vertex_body = ''.join([f'<vertex x="{x!r}" y="{y!r}" z="{z!r}" />{tail}'
                           for (x, y, z), tail in zip(placed.tolist(), vertex_tails)])
    plans = {}
    written = []
    triangle_tails = set()
    triangle_parts = []
    for tri in tris:
        if len(tri) or tri.text:
            return None
        attrib = tri.attrib
        keys = tuple(attrib)
        plan = plans.get(keys)
        if plan is None:
            plan = plans[keys] = _color_triangle_plan(keys, mode) or False
        if plan is False:
            return None
        fmt, get, kind, arg = plan
        values = get(attrib)
        if kind == _PAINT_IN_PLACE:
            code = values[arg]
            if code:
                values = values[:arg] + (remap(code),) + values[arg + 1:]
        elif kind == _PAINT_TRANSLATED:
            values = values + (remap(attrib[arg]),)
        written.extend(values)
        tail = tri.tail
        triangle_tails.add(tail)
        triangle_parts.append(fmt.format(*values, tail or ''))
    if not all(_plain_text(t) for t in triangle_tails) or _UNSAFE_ATTR.search('\x00'.join(written)):
        return None
    text = (f'{mesh.text or ""}<vertices>{verts.text or ""}{vertex_body}</vertices>{verts.tail or ""}'
            f'<triangles>{tris.text or ""}{"".join(triangle_parts)}</triangles>{tris.tail or ""}')
    return text, len(tris)


def _splice_mesh_text(model_bytes, mesh_text):
    """Put each directly written mesh text where its placeholder ``<mesh>`` was serialized (#2152).

    ``mesh_text`` maps placeholder index n (token ``\\x00MESH<n>\\x00``) to the
    mesh's text; the placeholders were made in document order, so they must
    appear in the serialized model in that order, exactly once each.
    """
    if not mesh_text:
        return model_bytes
    pieces = re.split(rb'<mesh>\x00MESH(\d+)\x00</mesh>', model_bytes)
    order = [int(n) for n in pieces[1::2]]
    if order != list(range(len(mesh_text))):
        raise RuntimeError('rebuilt model lost a mesh placeholder; refusing to write it')
    out = [pieces[0]]
    for n, after in zip(order, pieces[2::2]):
        text = mesh_text[n]
        out += (b'<mesh>', text if isinstance(text, bytes) else text.encode('utf-8'), b'</mesh>', after)
    return b''.join(out)


PROD = 'http://schemas.microsoft.com/3dmanufacturing/production/2015/06'


def export_production_plate(source, target, decisions, slot_colors):
    """Copy a production 3MF and recolor the filament the plate already uses.

    Orca 2.4.2 slices this Bambu package only when every zip entry stays
    byte-identical except filament_colour. Rewriting model_settings extruder
    values aborts inside a vector access, and shortening the filament arrays
    does the same. Every plate object already names one filament index, so
    that index is recolored to the one slot the whole plate selected. A plate
    that mixes slots is refused rather than sliced as one color.
    """
    manifest = inventory(source)
    if decisions.get('source_sha256') != manifest['source_sha256'] or decisions.get('mode') != 'per_part':
        raise RuntimeError('multicolor geometry requires exact-source per_part decisions')
    choices = decisions['choices']
    expected = {row['key'] for row in source_colors.canonical_prompts(manifest)}
    if set(choices) != expected:
        raise RuntimeError('incomplete part/source-filament decisions')
    chosen = {choices['part:' + part['key']]['slot'] for part in manifest['parts']}
    if len(chosen) != 1:
        raise RuntimeError('production plate uses one filament index; mixed slots need per-object extruders')
    slot = chosen.pop()
    # The color only recolors the plate's filament label and preview. A
    # slot without a code gets its name's color or the neutral default
    # (with a WARNING) rather than a refused slice.
    from .filament_color import slot_hex
    color = slot_hex(slot, slot_colors.get(str(slot)) or slot_colors.get(slot))
    with zipfile.ZipFile(source) as archive:
        # Every member rides along, Auxiliaries/ included (Phase C, #1110 C10):
        # the copy's preservation contract is the whole member set, and what a
        # Bambu package keeps under Auxiliaries/ is not the exporter's to drop.
        names = archive.namelist()
        if 'Metadata/project_settings.config' not in names or 'Metadata/model_settings.config' not in names:
            raise RuntimeError('production plate export requires project and model settings')
        cfg = archive.read('Metadata/model_settings.config').decode()
        indexes = {meta.split('value="')[1].split('"')[0]
                   for meta in re.findall(r'<metadata key="extruder" value="\d+"', cfg)}
        if len(indexes) != 1:
            raise RuntimeError('production plate objects name more than one filament index')
        index = int(indexes.pop())
        project = archive.read('Metadata/project_settings.config')
        colours = json.loads(project)['filament_colour']
        if not 1 <= index <= len(colours):
            raise RuntimeError('plate filament index is outside the project filament list')
        current = colours[index - 1]
        payload = {name: archive.read(name) for name in names}
    # Recolor only the plate's own array entry. The same hex repeats, so match
    # by position inside the filament_colour array, not by value.
    lines = project.split(b'\n')
    start = next(i for i, line in enumerate(lines) if line.strip().startswith(b'"filament_colour"'))
    entries = [i for i in range(start + 1, len(lines)) if lines[i].strip().startswith(b'"#')]
    end = next(i for i in range(start + 1, len(lines)) if b']' in lines[i])
    entries = [i for i in entries if i < end]
    if len(entries) != len(colours):
        raise RuntimeError('filament colour list does not match the project JSON')
    target_line = entries[index - 1]
    old = ('"' + current + '"').encode()
    if old not in lines[target_line]:
        raise RuntimeError('filament colour entry was not found verbatim')
    lines[target_line] = lines[target_line].replace(old, b'"' + color.encode() + b'"', 1)
    payload['Metadata/project_settings.config'] = b'\n'.join(lines)
    from .package_remap import write_package_atomically
    write_package_atomically(target, payload)
    return {str(index - 1): slot}, {'source_sha256': digest(source), 'converted_sha256': digest(target),
                                    'filament_index': index, 'filament_colour': color,
                                    'policy': 'production package copy; one filament colour byte patch'}


_S = settings.current()
# Prime tower math assumes a square bed; use the short side so a rectangle stays safe.
BED_MM = min(_S['printer']['bed_mm'])
TOWER_MM = _S['prime_tower']['size_mm']
TOWER_MARGIN_MM = _S['prime_tower']['part_clearance_mm']
TOWER_EDGE_MM = _S['prime_tower']['edge_mm']


def effective_tower_mm(nozzle_dia=None):
    """The one prime-tower width placement and the emitted Orca profile agree on.

    The larger of the configured ``prime_tower.size_mm`` and the fitted
    nozzle's tuned profile width: a bigger nozzle purges more and needs the
    wider tower, and a configured size below that cannot shrink the tower
    the slicer will actually build. Geometry that reserves the smaller
    number approves space the emitted tower cannot occupy (P2-2, P2-34).
    """
    width = float(TOWER_MM)
    if nozzle_dia is not None:
        from .nozzle import get_tuned_nozzle_profile
        profile = get_tuned_nozzle_profile(float(nozzle_dia))
        if profile is not None:
            width = max(width, float(profile.prime_tower_width))
    return width


def _compose(outer, inner):
    """Apply inner, then outer.

    3MF transforms act on row vectors (see _apply): p' = p . A + t. Applying
    inner then outer gives A = A_inner . A_outer and t = t_inner . A_outer + t_outer.
    """
    out = [0.0] * 12
    for row in range(3):
        for col in range(3):
            out[row * 3 + col] = sum(inner[row * 3 + k] * outer[k * 3 + col] for k in range(3))
    for col in range(3):
        out[9 + col] = sum(inner[9 + k] * outer[k * 3 + col] for k in range(3)) + outer[9 + col]
    return out


def fit_transform(fit):
    """World-space 3MF transform for an operator-chosen fit, or None.

    fit is {'scale': s, 'rotation': [9 row-major, column-vector convention]},
    the same rotation orca_adapter.export_geometry applies (q = s * R * p).
    In 3MF row-vector form that is A = s * R^T with no translation, so the
    whole selection turns and scales rigidly about one common origin.
    """
    if not fit:
        return None
    from .orca_adapter import _check_rotation
    scale = float(fit.get('scale') or 1.0)
    if not scale > 0:
        raise RuntimeError('fit scale must be greater than 0')
    try:
        rotation = _check_rotation(fit.get('rotation')) or [1, 0, 0, 0, 1, 0, 0, 0, 1]
    except ValueError as exc:
        raise RuntimeError(f'fit {exc}') from exc
    if scale == 1.0 and rotation == [1, 0, 0, 0, 1, 0, 0, 0, 1]:
        return None
    return [scale * rotation[col * 3 + row] for row in range(3) for col in range(3)] + [0.0, 0.0, 0.0]


def _apply(matrix, point):
    x, y, z = point
    return (
        sum((x * matrix[0], y * matrix[3], z * matrix[6])) + matrix[9],
        sum((x * matrix[1], y * matrix[4], z * matrix[7])) + matrix[10],
        sum((x * matrix[2], y * matrix[5], z * matrix[8])) + matrix[11],
    )


def _matrix(node):
    values = list(map(float, node.get('transform', ' '.join(map(str, IDENTITY))).split()))
    if len(values) != 12 or not all(math.isfinite(v) for v in values):
        raise RuntimeError('invalid 3MF transform')
    return values


# Parsed 3MF model parts, keyed by archive path + member CRC/size. The fit
# planners (split_fit, plate_merge) ask for one object's world points dozens
# of times per intake; re-parsing the whole model XML on every call was the
# bulk of a ~2 minute fit check on dense multi-part models. Entries are
# immutable once built and the key changes whenever the member's bytes do.
_MODEL_CACHE = {}
_MODEL_CACHE_MAX = 8


def _cached_model(archive, member, build):
    """``build(structure, tables)`` of one model part, as ``mesh_fast.archive_tables`` reads it.

    That reader keeps the mesh bodies out of ElementTree (#2230): on a large painted model the
    element tree of every vertex and triangle was most of the merge plan's time. A member it
    declines comes back whole with no tables, and ``build`` parses it as before.
    """
    from . import mesh_fast
    filename = getattr(archive, 'filename', None)
    if not filename:
        return build(*mesh_fast.archive_tables(archive, member))
    info = archive.getinfo(member)
    key = (build.__name__, str(Path(filename).resolve()), member, info.CRC, info.file_size, info.compress_size)
    hit = _MODEL_CACHE.get(key)
    if hit is None:
        hit = build(*mesh_fast.archive_tables(archive, member))
        while len(_MODEL_CACHE) >= _MODEL_CACHE_MAX:
            _MODEL_CACHE.pop(next(iter(_MODEL_CACHE)))
        _MODEL_CACHE[key] = hit
    return hit


def _model_index(root):
    """Build tree view of a model: (objects by id, build items) for the item walk."""
    objects = {node.get('id'): node for node in root.iter() if node.tag.split('}')[-1] == 'object'}
    items = [node for node in root.iter() if node.tag.split('}')[-1] == 'item']
    return objects, items


def _structure_index(structure, _tables):
    """``_model_index`` of one model part; the item walk never reads a mesh."""
    return _model_index(ET.fromstring(structure))


def _model_vertices(structure, tables):
    """float64 (N, 3) vertices per object id of one model part."""
    if tables is not None:
        return {oid: table.vertices for oid, table in tables.items()}
    return {
        o.get('id'): np.asarray([(float(v.get('x')), float(v.get('y')), float(v.get('z')))
                                 for v in o.iter() if v.tag.split('}')[-1] == 'vertex'],
                                dtype=np.float64).reshape((-1, 3))
        for o in ET.fromstring(structure).iter() if o.tag.split('}')[-1] == 'object'
    }


def _world_item_arrays(archive, object_ids, fit=None):
    """World-space mesh vertices per selected build item, one float64 (N, 3) array each.

    fit (a fit_transform matrix) is applied after the item transform, so the
    points are those of the scaled/rotated group. Original transforms stay in
    the archive; callers use the points to measure or place the derived plate.
    ``_transform_points`` is ``_apply`` over a column, bit for bit (#2152).
    """
    objects, build_items = _cached_model(archive, '3D/3dmodel.model', _structure_index)
    model_object_points = {}
    items = []
    for item in build_items:
        if item.get('objectid') not in object_ids:
            # Plain core assembly (#716): the inventory keys each same-file
            # component as its own part, so a selected id may be a component
            # of this build item. Each such component is its own item.
            comps = [node for node in objects[item.get('objectid')].iter()
                     if node.tag.split('}')[-1] == 'component' and node.get('objectid') in object_ids
                     and not any(key.split('}')[-1] == 'path' for key in node.attrib)]
            if comps:
                if '3D/3dmodel.model' not in model_object_points:
                    model_object_points['3D/3dmodel.model'] = _cached_model(archive, '3D/3dmodel.model', _model_vertices)
                world = _compose(fit, _matrix(item)) if fit else _matrix(item)
                for comp in comps:
                    points = model_object_points['3D/3dmodel.model'].get(comp.get('objectid'), ())
                    if not len(points):
                        raise RuntimeError('empty part geometry')
                    matrix = _compose(world, _matrix(comp))
                    items.append(_transform_points(points, matrix))
            continue
        if item.get('printable', '1') != '1':
            raise RuntimeError('nonprintable build item requires explicit selection')
        obj = objects[item.get('objectid')]
        components = [node for node in obj.iter() if node.tag.split('}')[-1] == 'component']
        item_points = []
        if not components:
            # Plain core 3MF (#716): the build item names a mesh object directly.
            if '3D/3dmodel.model' not in model_object_points:
                model_object_points['3D/3dmodel.model'] = _cached_model(archive, '3D/3dmodel.model', _model_vertices)
            points = model_object_points['3D/3dmodel.model'].get(item.get('objectid'), ())
            world = _compose(fit, _matrix(item)) if fit else _matrix(item)
            if len(points):
                item_points.append(_transform_points(points, world))
        for component in components:
            path_attr = next((value for key, value in component.attrib.items() if key.split('}')[-1] == 'path'), None)
            # Same-file components (BambuStudio painted projects) carry no path.
            path = path_attr.lstrip('/') if path_attr else '3D/3dmodel.model'
            if path not in model_object_points:
                model_object_points[path] = _cached_model(archive, path, _model_vertices)
            comp_obj_id = component.get('objectid')
            points = model_object_points[path].get(comp_obj_id, ())
            if len(points):
                world = _compose(fit, _matrix(item)) if fit else _matrix(item)
                matrix = _compose(world, _matrix(component))
                item_points.append(_transform_points(points, matrix))
        if not item_points:
            raise RuntimeError('empty part geometry')
        items.append(np.concatenate(item_points) if len(item_points) > 1 else item_points[0])
    if len(items) != len(object_ids):
        raise RuntimeError('geometry and selection inventory disagree')
    return items


def _world_item_points(archive, object_ids, fit=None):
    """``_world_item_arrays`` as one list of ``(x, y, z)`` tuples per build item."""
    return [list(map(tuple, points.tolist())) for points in _world_item_arrays(archive, object_ids, fit)]


def _world_points(archive, object_ids, fit=None):
    """Every world-space mesh vertex of the selected build items, flattened."""
    return [point for item_points in _world_item_points(archive, object_ids, fit)
            for point in item_points]


def _world_hull_xy(archive, object_ids, fit=None):
    """Convex hull of the selected build items' mesh vertices in the bed plane.

    Returns [(hull, bounds)] with one entry per build item: ``hull`` is the
    item's world-space XY convex hull as [(x, y), ...] in authored orientation
    (computed with orca_adapter's monotone-chain hull, the same one the
    full-size fit check sweeps), and ``bounds`` is the item's world AABB in
    the ``_world_bounds`` shape. The hull is a superset of the item's actual
    footprint, so hull separation implies mesh separation. Shared by the fit
    check (split_fit) and the merge planner (plate_merge) so both judge the
    same footprint.
    """
    from .orca_adapter import _hull
    out = []
    for item_points in _world_item_points(archive, object_ids, fit):
        hull = _hull([(p[0], p[1]) for p in item_points])
        bounds = [(min(p[a] for p in item_points), max(p[a] for p in item_points))
                  for a in range(3)]
        out.append((hull, bounds))
    return out


def _world_bounds(archive, object_ids, fit=None):
    """World AABB of selected build items, through their component chain.

    fit (a fit_transform matrix) is applied after the item transform, so the
    bounds are those of the scaled/rotated group. Original transforms stay in
    the archive; the caller uses this to choose the derived plate placement.
    """
    return [[_axis_extremes([points], axis) for axis in range(3)]
            for points in _world_item_arrays(archive, object_ids, fit)]


@painted_geometry.decode_scoped
def export_single_color_plate(source, target, decisions, part_keys, bed=BED_MM, slot_colors=None, item_shifts=None, fit=None, fit_by_object=None, geometry=None):
    """Derive one single-slot production plate without deleting source XML.

    Orca 2.4.2 refuses to load a package whose object or mesh blocks were
    removed (return -6), and it emits the source filament index (T2) when
    objects keep extruder 3. This copy therefore keeps every object,
    component, mesh file and relationship byte for byte. Plate membership is
    expressed only through the build item printable flag: selected items stay
    printable="1", every other item becomes printable="0". Every object and
    part extruder becomes logical filament 1, so the slice uses T0 only. The
    physical slot stays in the report and in slice_model(filament_slot=...).
    Selected items keep their original transforms when the group already fits
    the bed; otherwise one rigid translation is applied to selected items
    only. Mixed slots and a group that cannot fit are refused.

    A triangle-painted source is chosen per source filament (painted
    part_slots_v1 decisions carry only 'filament:N' rows), so a part's slot
    is every filament its triangles use (_part_selections); the plate is
    refused unless they all name one slot, and only the paint attributes
    are dropped from the copied meshes since the plate has one filament.

    item_shifts ({object_id: [dx, dy, dz]}) gives each selected object its own
    absolute translation (one-bed merge of several source plates). The caller
    owns spacing; every placed box is still checked against the bed.

    fit ({'scale': s, 'rotation': [9]}) is the operator's verified resize or
    reorientation. It is composed into every selected build item about one
    common origin before bounds, placement and the crop check, so the group
    keeps its authored layout, only smaller or turned. Meshes stay untouched.

    fit may also carry 'placement_mm': [x, y], the bed coordinates the
    (possibly turned) group's placed bounds must start at. The group is then
    shifted rigidly so its minimum XY lands exactly there instead of being
    kept as authored or centered; the caller owns proving that placement
    avoids any declared bed exclusion, and the bounds are still checked
    against the bed here.

    fit_by_object ({object_id: {'rotation': [9]}}) turns individual selected
    objects instead of the whole plate (#221 R2): each named object's build
    items are composed with its own rotation (at authored scale; the
    rotation is about the world origin, and the object's item_shifts entry
    — or the group shift when no shifts are given — then places the rotated
    bounds, which is equivalent to turning about the object's own centre).
    It composes with item_shifts, unlike the whole-plate fit, but never
    with fit or a fit placement. A per-object rotation must land its own
    object flat: every build item of a turned object shares that object's
    rotated Z minimum within the same 0.05 mm tolerance the whole-plate
    fit uses, or the export refuses.
    """
    manifest = inventory(source)
    if geometry is not None:
        if not isinstance(geometry, dict):
            raise RuntimeError('printer geometry must be a resolved mapping')
        raw_volume = geometry.get('bed_mm')
        if not isinstance(raw_volume, (list, tuple)) or len(raw_volume) < 3:
            raise RuntimeError('printer geometry requires independent X/Y/Z bed dimensions')
        try:
            bed_x, bed_y, bed_z = (float(raw_volume[i]) for i in range(3))
            margin = float(geometry['single_copy_edge_mm'])
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise RuntimeError('printer geometry has invalid bed dimensions or edge clearance') from exc
        if (not all(math.isfinite(v) and v > 0 for v in (bed_x, bed_y, bed_z))
                or not math.isfinite(margin) or margin < 0):
            raise RuntimeError('printer geometry has nonpositive dimensions or invalid edge clearance')
    else:
        bed_x = bed_y = bed_z = float(bed)
        margin = _S['layout']['single_copy_edge_mm']
    world = fit_transform(fit)
    placement = None
    if fit and fit.get('placement_mm') is not None:
        raw = fit['placement_mm']
        if not isinstance(raw, (list, tuple)) or len(raw) != 2:
            raise RuntimeError('fit placement_mm must be an [x, y] pair in bed coordinates')
        try:
            placement = [float(raw[0]), float(raw[1])]
        except (TypeError, ValueError) as exc:
            raise RuntimeError('fit placement_mm must be numeric bed coordinates') from exc
        if not all(math.isfinite(v) for v in placement) or any(v < 0 for v in placement):
            raise RuntimeError('fit placement_mm must be finite and on the bed')
        if item_shifts is not None:
            raise RuntimeError('a placed plate cannot reuse merge shifts planned without the placement')
    if world is not None and item_shifts is not None:
        raise RuntimeError('a resized plate cannot reuse merge shifts planned at authored size')
    worlds = {}
    raw_fits = {}
    if fit_by_object is not None:
        if world is not None or placement is not None:
            raise RuntimeError('a per-object fit cannot be combined with a whole-plate fit or placement')
        if not isinstance(fit_by_object, dict) or not fit_by_object:
            raise RuntimeError('fit_by_object must be a mapping of object id to a per-object fit')
        for raw_id, raw_fit in fit_by_object.items():
            if not isinstance(raw_fit, dict):
                raise RuntimeError('per-object fit must be a mapping with a rotation')
            try:
                scale = float(raw_fit.get('scale') or 1.0)
            except (TypeError, ValueError) as exc:
                raise RuntimeError('per-object fit scale must be numeric') from exc
            if scale != 1.0:
                raise RuntimeError('per-object fit must keep the authored scale')
            matrix = fit_transform(raw_fit)
            if matrix is not None:
                worlds[str(raw_id)] = matrix
                raw_fits[str(raw_id)] = raw_fit
    if decisions.get('source_sha256') != manifest['source_sha256'] or decisions.get('mode') != 'per_part':
        raise RuntimeError('single-color plate requires exact-source per_part decisions')
    if decisions.get('schema') not in (None, 'part_slots_v1'):
        raise RuntimeError('unknown color decision schema')
    planner = source_colors.canonical_prompts if decisions.get('schema') == 'part_slots_v1' else source_colors.prompts
    if set(decisions['choices']) != {row['key'] for row in planner(manifest)}:
        raise RuntimeError('incomplete part/source-filament decisions')
    choices = decisions['choices']
    # Same rule as the multipart exporter: a part may not disagree with the
    # palette row it refers to, or the plate would be labeled for one slot
    # while the decisions say another. Painted part_slots_v1 decisions have
    # no part rows at all (the palette rows are the choices), so there is
    # nothing a part could contradict there. A support-designation row is
    # exempt for the same reason as in the multipart exporter (#867): it
    # names the supports' spool, and on a one-filament plate the supports
    # print in the plate's filament whatever it says.
    layer_exts = {row.get('source_extruder') for row in manifest.get('layer_changes') or []}
    designated = manifest.get('support_filaments') or {}
    support_only = {e for e in (designated.get('base'), designated.get('interface'))
                    if e and e not in layer_exts}
    for part in manifest['parts']:
        own = choices.get('part:' + part['key'])
        palette = choices.get(f"filament:{part['source_extruder']}")
        if (own is not None and palette and part['source_extruder'] not in support_only
                and palette != own):
            raise RuntimeError('part selection contradicts its source filament selection')
    wanted = list(dict.fromkeys(part_keys))
    parts = [part for part in manifest['parts'] if part['key'] in wanted]
    if len(parts) != len(wanted) or len(wanted) != len(part_keys):
        raise RuntimeError('single-color plate part keys do not match the source inventory')
    slots = {row['slot'] for part in parts for row in _part_selections(source, manifest, choices, part)}
    if len(slots) != 1:
        raise RuntimeError('single-color plate mixes physical slots')
    slot = slots.pop()
    selected = {part['object_id'] for part in parts}
    # PrusaSlicer volumes (#1260): this copy keeps every mesh byte for byte,
    # and the slice-time adoption turns the PrusaSlicer model config into
    # model settings, which can type a component volume but not a triangle
    # range of one mesh. A selected object whose modifier, negative or
    # support volume lives inside its mesh would print that volume as solid
    # plastic, so it is refused by name.
    with zipfile.ZipFile(source) as archive:
        prusa_layout = source_colors.prusa_volume_layout(archive, strict=True)
    for part in parts:
        ancestry = part.get('ancestry') or []
        wrapper = str(ancestry[0][1] if len(ancestry) > 1 else part.get('object_id'))
        entry = prusa_layout.get(wrapper)
        if entry is not None and entry['mode'] == 'mesh':
            volumes = ', '.join(f"{v['name']!r} ({v['type']})" for v in entry['volumes']
                                if v['type'] != 'ModelPart')
            raise RuntimeError(f"PrusaSlicer object {wrapper} ({part['name']!r}) carries {volumes} "
                               'inside its mesh, which the single-color plate copy cannot carry '
                               '(it would print as solid plastic); refusing this plate')
    # A build object that carries a selected part must not also carry a part
    # of another slot: the printable flag selects whole build objects.
    for part in manifest['parts']:
        if part['object_id'] in selected and part['key'] not in wanted:
            raise RuntimeError('selected build object also contains an unselected part')
    # Core assemblies select per component (#716); geometry and the derived
    # package come from a copy with one build item per component.
    original_source = source
    source = _flatten_core_assemblies(source)
    with zipfile.ZipFile(source) as archive:
        names = archive.namelist()
        if '3D/3dmodel.model' not in names:
            raise RuntimeError('single-color plate requires production model settings')
        core_source = 'Metadata/model_settings.config' not in names
        own_boxes = {}
        if worlds:
            unknown_fits = sorted(set(worlds) - {str(oid) for oid in selected})
            if unknown_fits:
                raise RuntimeError('per-object fit names object(s) that are not selected: '
                                   + ','.join(unknown_fits))
            for oid in selected:
                own_boxes[oid] = _world_bounds(archive, {oid}, worlds.get(str(oid)))
            boxes = [box for oid in sorted(own_boxes, key=str) for box in own_boxes[oid]]
        else:
            boxes = _world_bounds(archive, selected, world)
        payload = {name: archive.read(name) for name in names}
    minimum = [min(box[axis][0] for box in boxes) for axis in range(3)]
    maximum = [max(box[axis][1] for box in boxes) for axis in range(3)]
    # A per-object turn must land its own object flat, whichever placement
    # branch runs: every build item of a turned object shares that object's
    # rotated Z minimum (a bed-plane yaw satisfies this by construction).
    for oid, item_boxes in own_boxes.items():
        if str(oid) in worlds:
            floor = min(box[2][0] for box in item_boxes)
            if any(box[2][0] - floor > 0.05 for box in item_boxes):
                raise RuntimeError('per-object fit lifts a part off the bed')
    if item_shifts is not None:
        if {str(k) for k in item_shifts} != set(selected):
            raise RuntimeError('item shifts must name exactly the selected objects')
        shift = {str(k): [float(v) for v in vals] for k, vals in item_shifts.items()}
        with zipfile.ZipFile(source) as archive:
            if worlds:
                single = {oid: [(min(box[a][0] for box in own), max(box[a][1] for box in own))
                                 for a in range(3)]
                          for oid, own in ((oid, _world_bounds(archive, {oid}, worlds.get(str(oid))))
                                           for oid in selected)}
            else:
                single = {oid: _world_bounds(archive, {oid})[0] for oid in selected}
        moved = [[(box[a][0] + shift[oid][a], box[a][1] + shift[oid][a]) for a in range(3)]
                 for oid, box in single.items()]
        if any(b[0][0] < 0 or b[0][1] > bed_x - margin or b[1][0] < 0 or b[1][1] > bed_y - margin
               for b in moved) or any(b[2][0] < -1e-3 for b in moved):
            raise RuntimeError('merged placement does not fit the target printer bed')
        if any(b[2][1] > bed_z for b in moved):
            raise RuntimeError('part group exceeds the target printer height')
        exclusions = [tuple(float(v) for v in rect) for rect in (geometry or {}).get('exclusions_mm') or ()]
        if exclusions:
            from . import orca_adapter
            from .printer_geometry import check_exclusions_for_hulls
            with zipfile.ZipFile(source) as archive:
                hulls_by_oid = {}
                for oid in selected:
                    pts = _world_points(archive, {oid}, worlds.get(str(oid)))
                    shifted_xy = [(p[0] + shift[oid][0], p[1] + shift[oid][1]) for p in pts]
                    hulls_by_oid[str(oid)] = orca_adapter._hull(shifted_xy)
            check_exclusions_for_hulls(hulls_by_oid, exclusions)
        placed = [(min(b[a][0] for b in moved), max(b[a][1] for b in moved)) for a in range(2)]
    else:
        if maximum[2] - minimum[2] > bed_z:
            raise RuntimeError('part group exceeds the target printer height')
        if world is not None and any(box[2][0] - minimum[2] > 0.05 for box in boxes):
            # Turning a laid-out group tips separate parts into the air.
            raise RuntimeError('resized layout lifts a part off the bed')
        if placement is not None:
            # Land the group's minimum XY exactly on the recorded placement
            # (e.g. one that avoids a declared bed exclusion, #221); Z keeps
            # the usual drop to the bed.
            shift = [placement[0] - minimum[0], placement[1] - minimum[1], -minimum[2]]
        elif all(minimum[axis] >= margin and maximum[axis] <= (bed_x, bed_y)[axis] - margin for axis in range(2)) and abs(minimum[2]) < 1e-3:
            shift = [0.0, 0.0, 0.0]
        else:
            # Center independently on the target printer's X and Y axes.
            shift = [bed_x / 2 - (minimum[0] + maximum[0]) / 2,
                     bed_y / 2 - (minimum[1] + maximum[1]) / 2, -minimum[2]]
        placed = [(minimum[axis] + shift[axis], maximum[axis] + shift[axis]) for axis in range(2)]
        if any(high > (bed_x, bed_y)[axis] - margin or low < 0
               for axis, (low, high) in enumerate(placed)):
            raise RuntimeError('part group does not fit the target printer bed without cropping')
        if placement is not None and any(abs(placed[axis][0] - placement[axis]) > 1e-6 for axis in range(2)):
            raise RuntimeError('placed plate does not start at the recorded placement')
        exclusions = [tuple(float(v) for v in rect) for rect in (geometry or {}).get('exclusions_mm') or ()]
        if exclusions:
            from . import orca_adapter
            from .printer_geometry import check_exclusions_for_hulls
            with zipfile.ZipFile(source) as archive:
                hulls_by_oid = {}
                for oid in selected:
                    pts = _world_points(archive, {oid}, world)
                    shifted_xy = [(p[0] + shift[0], p[1] + shift[1]) for p in pts]
                    hulls_by_oid[str(oid)] = orca_adapter._hull(shifted_xy)
            check_exclusions_for_hulls(hulls_by_oid, exclusions)
    model_bytes = payload['3D/3dmodel.model']
    # A plain core 3MF (#716) has no slicer metadata: every object already
    # prints with logical filament 1. Synthesize the minimal settings the
    # checks below need; the derived package stays a core 3MF.
    settings_bytes = (_core_model_settings(model_bytes) if core_source
                      else payload['Metadata/model_settings.config'])
    # Orca 2.4.2 rejects a plate (-52, "partly inside") when a printable=0 item
    # still overlaps the bed volume. Park those items in +X beyond the bed.
    park = {}
    with zipfile.ZipFile(source) as archive:
        for oid in sorted(_build_ids(model_bytes) - selected):
            low, high = _world_bounds(archive, {oid})[0][0]
            if low < bed_x + 50:
                park[oid] = float(bed_x + 50 - low)
    model_out, kept = _select_build_items(model_bytes, selected, shift, park, world,
                                          fit_by_object=worlds or None)
    if sorted(kept) != sorted(selected):
        raise RuntimeError('derived plate dropped or duplicated a selected object')
    settings_out = _single_logical_filament(settings_bytes)
    settings_out = _collapse_to_one_plate(settings_out, selected)
    _validate_derived_plate(model_bytes, model_out, settings_out, selected)
    payload['3D/3dmodel.model'] = model_out
    if manifest['painted']:
        # Every painted region of the selected parts was proved above to map
        # to this one slot, and the plate declares one logical filament.
        # Paint codes would still name source filaments 2..N that the plate
        # no longer has, so drop them: the whole plate prints as filament 1.
        for name in list(payload):
            if name.lower().endswith('.model'):
                payload[name] = _PAINT_ATTR_RE.sub(b'', payload[name])
    if not core_source:
        payload['Metadata/model_settings.config'] = settings_out
    # The one filament this plate actually uses (Phase C, #1110 C3): when every
    # selected part prints with one source extruder, the collapsed project
    # keeps that filament's own per-filament entries, not entry 1's — and the
    # slot recolor below therefore targets that index, so the surviving entry
    # carries both the used filament's profile and the slot's verified color.
    used_extruders = {part['source_extruder'] for part in parts if part.get('source_extruder')}
    if manifest['painted']:
        from . import painted_geometry as _painted
        for part in parts:
            row = _painted.leaf_states(source, part)
            used_extruders |= {state or part['source_extruder'] for state in row['states']}
            if row['unpainted'] or not row['states']:
                used_extruders.add(part['source_extruder'])
    used_extruders.discard(None)
    keep_index = next(iter(used_extruders)) if len(used_extruders) == 1 else 1
    color = None
    if slot_colors:
        row = slot_colors.get(str(slot)) or slot_colors.get(slot) or {}
        if isinstance(row, dict) and row.get('physical_color_verified') is not True:
            from .slice_refusal import unconfirmed_slot_color
            raise unconfirmed_slot_color(slot, row, 'derived plate slot color is not physically verified')
        from .filament_color import slot_hex
        color = slot_hex(slot, row)
        if 'Metadata/project_settings.config' in payload:
            payload['Metadata/project_settings.config'] = _recolor_filament_indexes(
                payload['Metadata/project_settings.config'], {keep_index}, color)
        elif not core_source:
            raise RuntimeError('derived plate slot color requires project settings')
        # A core 3MF has no project settings; the slice gets the verified slot
        # color from slice_model(filament_slot=...) and the report (#716).
    # Feature filament references (#1155) follow the parts' mapping: every
    # source filament this plate prints, and every palette row picked for the
    # plate's own slot, is filament 1 of the plate. Nothing else is mapped, so
    # a feature naming another filament is unknown usage, named in the report.
    value_map = {ext: 1 for ext in used_extruders or {keep_index}}
    for key, row in choices.items():
        match = re.fullmatch(r'filament:(\d+)', key)
        if match and isinstance(row, dict) and row.get('slot') == slot:
            value_map[int(match.group(1))] = 1
    for part in manifest['parts']:
        row = choices.get('part:' + part['key'])
        if part.get('source_extruder') and isinstance(row, dict) and row.get('slot') == slot:
            value_map[part['source_extruder']] = 1
    feature_notes = []
    palette_count = None
    if 'Metadata/project_settings.config' in payload:
        try:
            palette = json.loads(payload['Metadata/project_settings.config']).get('filament_colour')
            palette_count = len(palette) if isinstance(palette, list) and palette else None
        except (ValueError, AttributeError):
            palette_count = None
        payload['Metadata/project_settings.config'] = _declare_one_filament(
            payload['Metadata/project_settings.config'], keep_index=keep_index,
            value_map=value_map, notes=feature_notes)
    if not core_source:
        from .package_remap import remap_filament_metadata
        payload['Metadata/model_settings.config'], metadata_notes = remap_filament_metadata(
            payload['Metadata/model_settings.config'], value_map, [keep_index], palette_count,
            member='Metadata/model_settings.config')
        feature_notes += metadata_notes
    # No stale filament reference rides along (Phase C, #1110 C8): every other
    # member that can name a filament is remapped to the plate's one filament,
    # dropped with the drop named in the report, or named as preserved. This
    # copy never renumbers object ids, so height ranges keep their object keys
    # and only their extruder values move.
    from . import layer_gcode as _layer_gcode
    dropped_entries, preserved_unremapped, single_layer_report = [], [], None
    if _layer_gcode.MEMBER in payload:
        entries = _layer_gcode.parse(payload[_layer_gcode.MEMBER])
        tool_map = {ext: 1 for ext in _layer_gcode.tool_change_extruders(entries)}
        if tool_map:
            payload[_layer_gcode.MEMBER], single_layer_report = _layer_gcode.remap(
                payload[_layer_gcode.MEMBER], tool_map)
        else:
            # Only pauses/custom entries: they are the job's to re-derive, and
            # the member naming source heights for another plate shape drops.
            del payload[_layer_gcode.MEMBER]
            dropped_entries.append(_layer_gcode.MEMBER)
    if 'Metadata/layer_config_ranges.xml' in payload:
        payload['Metadata/layer_config_ranges.xml'] = re.sub(
            rb'(<option opt_key="extruder">)\d+(</option>)', rb'\g<1>1\g<2>',
            payload['Metadata/layer_config_ranges.xml'])
    for name in list(payload):
        if (name == 'Metadata/slice_info.config'
                or re.fullmatch(r'Metadata/plate_\d+\.gcode', name)):
            # Sliced usage and embedded G-code name the removed numbering and
            # cannot be rewritten honestly (usage is re-derived by slicing;
            # bare G-code is never rewritten).
            del payload[name]
            dropped_entries.append(name)
    if 'Metadata/Slic3r_PE.config' in payload:
        # The derived plate stays the author's package for a Prusa source
        # (the slice-time adoption translates and removes this member from
        # its own copy, #867), so it is translated to the one-filament
        # numbering instead of dropped: palette lists collapse to the kept
        # filament's entry and the support extruders follow it.
        prusa_lines = []
        for line in payload['Metadata/Slic3r_PE.config'].decode('utf-8', 'replace').splitlines():
            stripped = line.strip()
            if stripped.startswith(';') and '=' in stripped:
                key, _, value = stripped[1:].partition('=')
                key, value = key.strip(), value.strip()
                if key in ('extruder_colour', 'filament_colour', 'filament_type'):
                    items = [item.strip() for item in value.split(';')] if value else []
                    if 1 <= keep_index <= len(items):
                        line = f'; {key} = {items[keep_index - 1]}'
                elif key in ('support_material_extruder', 'support_material_interface_extruder'):
                    try:
                        designation = int(value)
                    except ValueError:
                        designation = None
                    if designation is not None and designation >= 1:
                        line = f'; {key} = {"1" if designation == keep_index else "0"}'
            prusa_lines.append(line)
        payload['Metadata/Slic3r_PE.config'] = ('\n'.join(prusa_lines) + '\n').encode()
    if 'Metadata/Slic3r_PE_model.config' in payload:
        payload['Metadata/Slic3r_PE_model.config'] = re.sub(
            rb'(<metadata[^>]*key="extruder" value=")\d+(")', rb'\g<1>1\g<2>',
            payload['Metadata/Slic3r_PE_model.config'])
    if 'Metadata/filament_sequence.json' in payload:
        # Preserved byte-for-byte on purpose: the only reader of this member
        # reads its embedded print preset as provenance evidence about the
        # *source* (Phase A's conversion provenance compares against it), and
        # no sequence semantics beyond that record are established (Phase C
        # reconciliation of audit row R26 with Phase A). Named, not silent.
        preserved_unremapped.append('Metadata/filament_sequence.json')
    from .package_remap import write_package_atomically
    write_package_atomically(target, payload)
    with zipfile.ZipFile(source) as archive:
        changed = sorted(name for name in payload if payload[name] != archive.read(name))
    return {'source_sha256': digest(original_source), 'converted_sha256': digest(target),
            'part_keys': [part['key'] for part in parts], 'object_ids': sorted(selected),
            'nonprintable_object_ids': sorted(_build_ids(model_out) - selected),
            'slot': slot, 'logical_filament': 1, 'translation_mm': shift,
            **({'fit': {'scale': float(fit.get('scale') or 1.0), 'rotation': fit.get('rotation'), 'item_transform': world,
                        **({'placement_mm': placement} if placement is not None else {})}} if world or placement is not None else {}),
            **({'fit_by_object': {oid: {'rotation': raw_fits[oid].get('rotation'),
                                          'item_transform': matrix}
                                   for oid, matrix in worlds.items()}} if worlds else {}),
            **({'placement_mm': placement} if placement is not None else {}), 'merged_placement': item_shifts is not None, 'bounds_mm': boxes,
            'placed_bounds_mm': placed, 'bed_mm': bed, 'changed_entries': changed,
            'dropped_entries': sorted(dropped_entries),
            'preserved_unremapped_entries': preserved_unremapped,
            'feature_filaments': feature_notes,
            **({'layer_changes': single_layer_report} if single_layer_report is not None else {}),
            'governing_rules': ['per-filament-array-permutation', 'support-designation-remap',
                                'height-range-extruder-remap', 'remap-member-classification'],
            'policy': 'production package copy; every object, mesh and relationship kept; unselected build items printable=0; all extruders logical 1; selected transforms kept unless the group must shift to fit',
            **({'filament_colour': color} if color is not None else {})}


_PAINT_ATTR_RE = re.compile(rb'\s+(?:[\w.-]+:)?(?:paint_color|mmu_segmentation)="[^"]*"')


def _part_selections(source, manifest, choices, part):
    """Every decision row whose slot one source part prints with.

    A part row ('part:<key>') is the part's own choice. A triangle-painted
    source is chosen per source filament instead (part_slots_v1 has only
    'filament:N' rows), and one part prints every filament its triangles
    are painted with plus its own extruder for unpainted triangles — the
    same states the multicolor exporter maps. PrusaSlicer mmu_segmentation
    paint is decoded per state by painted_geometry (Phase C), so such a
    part counts exactly the filaments its triangles name, like paint_color.
    A part with no row that names it is refused, never guessed.
    """
    rows = []
    if 'part:' + part['key'] in choices:
        rows.append(choices['part:' + part['key']])
    if manifest['painted']:
        states = painted_geometry.leaf_states(source, part)
        used = {state or part['source_extruder'] for state in states['states']}
        if states['unpainted'] or not used:
            used.add(part['source_extruder'])
        missing = sorted(n for n in used if f'filament:{n}' not in choices)
        if missing:
            raise RuntimeError(f'painted source filament(s) {missing} have no slot choice')
        rows += [choices[f'filament:{n}'] for n in sorted(used)]
    if not rows:
        raise RuntimeError(f"part {part['key']} has no slot choice")
    return rows


def _flatten_core_assemblies(source):
    """Plain core 3MF assembly (#716): one build item whose same-file components
    carry different colors. The plate exporter selects whole build items, so
    give every component its own build item (item transform composed onto the
    component transform). Meshes and resources stay byte for byte. Production
    packages (with model settings) are returned unchanged.
    """
    with zipfile.ZipFile(source) as archive:
        names = archive.namelist()
        if 'Metadata/model_settings.config' in names or '3D/3dmodel.model' not in names:
            return source
        model = archive.read('3D/3dmodel.model')
        payload = {name: archive.read(name) for name in names}
    objects, items = _model_index(ET.fromstring(model))
    rows = []
    flattened = False
    for item in items:
        comps = [node for node in objects[item.get('objectid')].iter() if node.tag.split('}')[-1] == 'component']
        if comps and not any(key.split('}')[-1] == 'path' for comp in comps for key in comp.attrib):
            flattened = True
            for comp in comps:
                matrix = _compose(_matrix(item), _matrix(comp))
                rows.append((comp.get('objectid'), matrix, item.get('printable')))
        else:
            rows.append((item.get('objectid'), _matrix(item), item.get('printable')))
    if not flattened:
        return source
    def rebuild(match):
        # Emit items under the build element's own prefix: in a prefixed core
        # 3MF (<ns0:build>) a bare <item> is in no namespace and the reader
        # finds no build item (#814).
        prefix = match.group(2).decode()
        build = ''.join(
            f'<{prefix}item objectid="{oid}" transform="{" ".join(repr(v) for v in matrix)}"'
            + (f' printable="{printable}"' if printable is not None else '') + '/>'
            for oid, matrix, printable in rows)
        return match.group(1) + build.encode() + match.group(3)

    payload['3D/3dmodel.model'] = re.sub(br'(<((?:\w+:)?)build\b[^>]*>).*?(</(?:\w+:)?build>)',
                                         rebuild, model, count=1, flags=re.S)
    # In memory, not a temp file: nothing to clean up on any exit path.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        for name, data in payload.items():
            out.writestr(name, data)
    return buffer


def _core_model_settings(model_bytes):
    """Minimal model settings for a plain core 3MF: logical filament 1 per build object (#716)."""
    rows = ''.join(f'<object id="{oid}"><metadata key="extruder" value="1"/></object>'
                   for oid in sorted(_build_ids(model_bytes), key=int))
    return f'<config>{rows}</config>'.encode()


def _build_ids(model_bytes):
    return {match.decode() for match in re.findall(br'<(?:\w+:)?item\b[^>]*\bobjectid="(\d+)"', model_bytes)}


def _select_build_items(model_bytes, selected, shift, park=None, fit=None, fit_by_object=None):
    """Flip printable on build items only. Resource XML and meshes stay byte for byte.

    fit is composed into selected item transforms (item first, then fit), then
    the placement shift is added to the translation. fit_by_object maps an
    object id to its own fit matrix, composed the same way for that object's
    items only (#221 R2); an object named there ignores the whole-plate fit.
    """
    kept = []

    def with_transform(line, values):
        """Write the 12 transform values into an item line, inserting the
        attribute when the item carries none: a direct-mesh core build item
        may omit it, and an omitted transform is the identity (P2-282)."""
        rendered = b' '.join(repr(v).encode() for v in values)
        transform = re.search(br'transform="([^"]+)"', line)
        if transform is not None:
            return line[:transform.start(1)] + rendered + line[transform.end(1):]
        return re.sub(br'\s*/?>$', lambda end: b' transform="' + rendered + b'"' + end.group(0), line, count=1)

    def current_values(line):
        transform = re.search(br'transform="([^"]+)"', line)
        if transform is None:
            return [float(v) for v in IDENTITY]
        values = list(map(float, transform.group(1).split()))
        if len(values) != 12:
            raise RuntimeError('invalid 3MF transform')
        return values

    def edit(match):
        line = match.group(0)
        object_id = re.search(br'\bobjectid="(\d+)"', line).group(1).decode()
        flag = b'1' if object_id in selected else b'0'
        if re.search(br'\bprintable="[^"]*"', line):
            line = re.sub(br'\bprintable="[^"]*"', b'printable="' + flag + b'"', line, count=1)
        else:
            line = re.sub(br'\s*/?>$', lambda end: b' printable="' + flag + b'"' + end.group(0), line, count=1)
        if object_id not in selected:
            move = (park or {}).get(object_id)
            if move:
                values = current_values(line)
                values[9] += move
                line = with_transform(line, values)
            return line
        kept.append(object_id)
        item_shift = shift.get(object_id, [0.0, 0.0, 0.0]) if isinstance(shift, dict) else shift
        item_fit = fit
        if fit_by_object and object_id in fit_by_object:
            item_fit = fit_by_object[object_id]
        if any(item_shift) or item_fit:
            values = current_values(line)
            if item_fit:
                values = _compose(item_fit, values)
            for axis in range(3):
                values[9 + axis] += item_shift[axis]
            line = with_transform(line, values)
        return line

    out = re.sub(br'<(?:\w+:)?item\b[^>]*>', edit, model_bytes)
    return out, kept


def _single_logical_filament(settings_bytes):
    """Point every object and part at logical filament 1. Nothing else changes."""
    return re.sub(br'(<metadata key="extruder" value=")\d+(")', br'\g<1>1\g<2>', settings_bytes)


def _collapse_to_one_plate(settings_bytes, selected):
    """Put every selected object on the first plate and drop the other plates.

    Orca decides plate membership from model_settings.config, not from build
    item positions. A merged layout that leaves an object listed on plate 2
    makes Orca see an empty plate 2 and exit with -50 (real Orca 2.4.2).
    """
    plates = list(re.finditer(br'<plate>.*?</plate>', settings_bytes, re.S))
    if len(plates) < 2:
        return settings_bytes
    instances = []
    for plate in plates:
        for inst in re.finditer(br'[ \t]*<model_instance>.*?</model_instance>\s*', plate.group(0), re.S):
            match = re.search(br'<metadata key="object_id" value="(\d+)"', inst.group(0))
            if match and match.group(1).decode() in selected:
                instances.append(inst.group(0))
    found = {re.search(br'value="(\d+)"', i).group(1).decode() for i in instances}
    if found != set(selected):
        raise RuntimeError('merged plate collapse lost or duplicated a selected object')
    first = plates[0].group(0)
    head = re.split(br'[ \t]*<model_instance>', first, maxsplit=1)[0]
    rebuilt = head + b''.join(instances) + b'  </plate>'
    out = settings_bytes[:plates[0].start()] + rebuilt
    tail = settings_bytes[plates[-1].end():]
    return out + tail


def _validate_derived_plate(model_before, model_after, settings_after, selected):
    """Fail closed before Orca sees a package whose references disagree."""
    strip = lambda data: re.sub(br'<(?:\w+:)?item\b[^>]*>', b'', data)
    if strip(model_before) != strip(model_after):
        raise RuntimeError('derived plate changed resource XML outside build items')
    root = ET.fromstring(model_after)
    items = [node for node in root.iter() if node.tag.split('}')[-1] == 'item']
    printable = {item.get('objectid') for item in items if item.get('printable', '1') == '1'}
    if printable != set(selected):
        raise RuntimeError('derived plate printable build items disagree with the selected parts')
    resources = {node.get('id') for node in root.iter() if node.tag.split('}')[-1] == 'object'}
    if not {item.get('objectid') for item in items} <= resources:
        raise RuntimeError('derived plate build item names a missing object')
    values = set(re.findall(br'<metadata key="extruder" value="(\d+)"', settings_after))
    if values != {b'1'}:
        raise RuntimeError('derived plate still names more than one logical filament')
    settings = ET.fromstring(settings_after)
    configured = {node.get('id') for node in settings.iter() if node.tag == 'object'}
    if not set(selected) <= configured:
        raise RuntimeError('derived plate lost a selected object configuration')


def _recolor_filament_indexes(project, indexes, color):
    """Rewrite filament_colour entries this plate still uses. Other bytes stay."""
    colours = json.loads(project)['filament_colour']
    lines = project.split(b'\n')
    start = next(i for i, line in enumerate(lines) if line.strip().startswith(b'"filament_colour"'))
    end = next(i for i in range(start + 1, len(lines)) if b']' in lines[i])
    entries = [i for i in range(start + 1, end) if lines[i].strip().startswith(b'"#')]
    if len(entries) != len(colours):
        raise RuntimeError('filament colour list does not match the project JSON')
    for index in indexes:
        if not 1 <= index <= len(colours):
            raise RuntimeError('plate filament index is outside the project filament list')
        target_line = entries[index - 1]
        old = ('"' + colours[index - 1] + '"').encode()
        if old not in lines[target_line]:
            raise RuntimeError('filament colour entry was not found verbatim')
        lines[target_line] = lines[target_line].replace(old, b'"' + color.encode() + b'"', 1)
    return b'\n'.join(lines)


# Project keys Orca keeps once per filament that do not carry the filament_ prefix.
_PER_FILAMENT_KEYS = re.compile(
    r'(?:filament_.*|default_filament_colour|(?:cool|eng|hot|textured|textured_cool|supertack)_plate_temp(?:_initial_layer)?'
    r'|nozzle_temperature(?:_initial_layer|_range_low|_range_high)?|chamber_temperature|idle_temperature'
    r'|fan_(?:min|max)_speed|fan_cooling_layer_time|full_fan_speed_layer|close_fan_the_first_x_layers'
    r'|overhang_fan_(?:speed|threshold)|reduce_fan_stop_start_freq|slow_down_(?:layer_time|min_speed)'
    r'|enable_pressure_advance|pressure_advance|adaptive_pressure_advance(?:_model|_overhangs|_bridges)?'
    r'|additional_cooling_fan_speed|activate_air_filtration|during_print_exhaust_fan_speed'
    r'|complete_print_exhaust_fan_speed|required_nozzle_HRC|temperature_vitrification|dont_slow_down_outer_wall'
    r'|support_material_interface_fan_speed|bed_temperature_difference|enable_overhang_bridge_fan'
    r'|overhang_threshold_participating_cooling|volumetric_speed_coefficients)')


def _declare_one_filament(project, keep_index=1, value_map=None, notes=None):
    """Cut every per-filament array of the project settings to the one filament a derived plate runs.

    A derived plate points every object at logical filament 1 (T0), but it keeps
    the source project settings, whose per-filament arrays still list every
    filament of the source. OrcaSlicer 2.5.0-beta rejects that (exit -5,
    "filament_is_support's count 1 not equal to filament_colour's size 2") once
    the loaded filament profile contributes one entry; 2.4.2 never checked.

    The surviving entries are the *used* source filament's (keep_index, the
    source extruder the plate's parts print with — Phase C, #1110 C3): keeping
    entry 1 unconditionally would leave a plate that uses filament 2 carrying
    filament 1's temperatures, density and profile id. The flush matrix
    collapses to the kept filament's diagonal entry (0 by construction), the
    flush vector to the kept filament's own pair (the established layout is
    two entries per filament), and a support designation that named the kept
    filament now names filament 1 while one that named a removed filament
    falls back to 0, the object's own filament (registry rule
    support-designation-remap). Scalar and machine-level keys stay as
    authored. Sources that already declare one filament keep their entries;
    their designations are still normalized when keep_index is 1.

    The per-feature filament keys (wall, sparse and solid infill, wipe tower;
    #1155) are filament references too and follow the parts' own mapping:
    value_map ({source filament: 1}, default {keep_index: 1}) names every
    source filament this plate prints, and a key naming one of them becomes
    filament 1. Any other value is unknown usage, never a used filament and
    never a refusal (package_remap.remap_feature_filaments), and is appended
    to notes when a list is given. A palette-length array no per-filament
    rule knows is kept as authored and named in notes as an unknown
    passthrough rather than cut by guesswork.
    """
    settings = json.loads(project)
    colours = settings.get('filament_colour')
    if not isinstance(colours, list) or not colours:
        return project
    count = len(colours)
    if not 1 <= keep_index <= count:
        raise RuntimeError(f'derived plate keeps source filament {keep_index}, outside the '
                           f'{count}-filament palette')
    keep = keep_index - 1
    if count >= 2:
        for key, value in settings.items():
            if not isinstance(value, list) or not value:
                continue
            if key == 'flush_volumes_vector':
                settings[key] = value[2 * keep:2 * keep + 2] if len(value) == 2 * count else value[:2]
            elif key == 'different_settings_to_system' and len(value) == count + 2:
                settings[key] = [value[0], value[1], value[-1]]
            elif _PER_FILAMENT_KEYS.fullmatch(key):
                if len(value) == count:
                    settings[key] = [value[keep]]
                elif len(value) > 1:
                    # Never refuse on filament data (owner ruling, #1190): use the
                    # entry at the declared filament's own index when the array has
                    # one, else the first entry, and log which and why.
                    index = keep if keep < len(value) else 0
                    _LOG.warning(
                        'per-filament project array %s has %d entries for a %d-filament palette; '
                        'kept entry %d (%s)', key, len(value), count, index + 1,
                        "the declared filament's own index" if index == keep
                        else 'the first entry, as the array has none at that index')
                    settings[key] = [value[index]]
                else:
                    settings[key] = value[:1]
        matrix = settings.get('flush_volumes_matrix')
        if isinstance(matrix, list) and len(matrix) == count * count:
            settings['flush_volumes_matrix'] = [matrix[keep * count + keep]]
        elif isinstance(matrix, list) and matrix:
            settings['flush_volumes_matrix'] = matrix[:1]
    designation_changed = False
    for key in ('support_filament', 'support_interface_filament'):
        if key not in settings:
            continue
        try:
            designation = int(str(settings[key]).strip())
        except (TypeError, ValueError):
            continue
        if designation == keep_index:
            new = '1'
        elif designation >= 1:
            new = '0'
        else:
            continue
        if str(settings[key]) != new:
            settings[key] = new
            designation_changed = True
    from .package_remap import remap_feature_filaments, unknown_palette_arrays
    before = {key: settings.get(key) for key in settings}
    settings, feature_notes = remap_feature_filaments(
        settings, value_map or {keep_index: 1}, count)
    if settings != before:
        designation_changed = True
    if notes is not None:
        notes.extend(feature_notes)
        notes.extend({'key': key, 'where': 'project', 'status': 'unknown_passthrough',
                      'reason': f'{key} has one entry per palette filament but is not a known '
                                'per-filament array; kept as authored'}
                     for key in unknown_palette_arrays(settings, count))
    if count < 2 and not designation_changed:
        return project  # already one filament, nothing to cut: bytes stay as authored
    return json.dumps(settings, indent=4).encode()


def _translate_selected_items(model_bytes, selected, shift):
    """Translate selected build items and drop unselected resource objects.

    Mesh bytes are not rewritten. An unselected object is removed so its
    component cannot keep pointing at a mesh the plate no longer carries.
    """
    lines = model_bytes.split(b'\n')
    kept = []
    out = []
    for line in lines:
        match = re.search(br'<(?:\w+:)?item\b[^>]*\bobjectid="(\d+)"[^>]*>', line)
        if match is None:
            out.append(line)
            continue
        if match.group(1).decode() not in selected:
            continue
        transform = re.search(br'transform="([^"]+)"', line)
        if transform is None:
            raise RuntimeError('selected build item has no transform')
        values = list(map(float, transform.group(1).split()))
        if len(values) != 12:
            raise RuntimeError('invalid 3MF transform')
        for axis in range(3):
            values[9 + axis] += shift[axis]
        replacement = b' '.join(repr(value).encode() for value in values)
        line = line[:transform.start(1)] + replacement + line[transform.end(1):]
        kept.append(match.group(1).decode())
        out.append(line)
    chosen = {str(object_id) for object_id in selected}

    def drop_resource(match):
        return b'' if match.group(1).decode() not in chosen else match.group(0)

    # Match one object open through its own close, including the multiline
    # component block. A greedy DOTALL match swallows every following object
    # and keeps an empty shell, which Orca then refuses to load.
    model_out = re.sub(br'<(?:\w+:)?object\b[^>]*\bid="(\d+)"[^>]*>.*?</(?:\w+:)?object>\n?', drop_resource, b'\n'.join(out), flags=re.S)
    return model_out, kept


def _drop_unselected_settings(settings_bytes, selected):
    """Remove unselected object and instance blocks without reformatting the rest."""
    text = settings_bytes.decode()
    def drop_object(match):
        return '' if match.group(1) not in selected else match.group(0)
    text = re.sub(r'<object id="(\d+)">.*?</object>\n?', drop_object, text, flags=re.S)
    def drop_instance(match):
        identity = dict(re.findall(r'<metadata key="([^"]+)" value="([^"]*)"', match.group(0)))
        return '' if identity.get('object_id') not in selected else match.group(0)
    text = re.sub(r'<model_instance>.*?</model_instance>\n?', drop_instance, text, flags=re.S)
    return text.encode()


def _drop_unused_relationships(rels_bytes, unused_models):
    """Delete relationship lines whose target mesh was removed. Other lines stay."""
    unused = {name.lstrip('/') for name in unused_models}
    kept = []
    for line in rels_bytes.split(b'\n'):
        match = re.search(br'Target="([^"]+)"', line)
        target = match.group(1).decode().lstrip('/') if match else ''
        if target not in unused:
            kept.append(line)
    return b'\n'.join(kept)


def _tower_friendly_delta(bounds, centered, bed=BED_MM, tower=None, exclusions=()):
    """Centered placement unless the prime tower cannot fit beside it; then
    slide the whole layout (rigidly) toward a bed edge to free a tower lane."""
    if tower is not None and float(tower) <= 0:
        return centered  # towerless (#832): nothing needs a lane
    w, h = bounds[0][1] - bounds[0][0], bounds[1][1] - bounds[1][0]
    from .printer_geometry import bed_xy
    bed_x, bed_y = bed_xy(bed)
    lo = TOWER_EDGE_MM
    hi_x, hi_y = bed_x - lo, bed_y - lo
    cx, cy = (bed_x - w) / 2, (bed_y - h) / 2
    candidates = [(cx, cy), (cx, lo), (cx, hi_y - h), (lo, cy), (hi_x - w, cy),
                  (lo, lo), (hi_x - w, lo), (lo, hi_y - h), (hi_x - w, hi_y - h)]
    for x0, y0 in candidates:
        if x0 < lo - 1e-6 or y0 < lo - 1e-6 or x0 + w > hi_x + 1e-6 or y0 + h > hi_y + 1e-6:
            continue
        box = [(x0, x0 + w), (y0, y0 + h), (0, 0)]
        if any(x0 < ex[2] and x0 + w > ex[0] and y0 < ex[3] and y0 + h > ex[1]
               for ex in exclusions):
            continue
        try:
            prime_tower_xy([box], bed=(bed_x, bed_y), tower=tower, exclusions=exclusions)
        except RuntimeError:
            continue
        return [x0 - bounds[0][0], y0 - bounds[1][0], centered[2]]
    return centered


def prime_tower_candidates(part_bounds, bed=None, tower=None, margin=None,
                           limit=4, spread=20, exclusions=()):
    """Tower origins that clear every part by margin, best first.

    bed, tower and margin default to the configured values at call time
    (``printer.bed_mm``, ``prime_tower.size_mm``, ``prime_tower.part_clearance_mm``).

    Mesh bounds are not the whole story: Orca's tree supports flare past the
    part footprint, so the best-scoring spot can still fail Orca's G-code
    conflict check. Callers retry the next candidate; candidates are kept at
    least `spread` mm apart so a retry actually moves the tower.
    """
    from .printer_geometry import bed_xy
    bed_x, bed_y = bed_xy(BED_MM if bed is None else bed)
    if tower is not None and float(tower) <= 0:
        # A towerless plan (#832: the printer purges into its chute) has no tower to place, so
        # there is no clearance to prove and nothing to search.
        return []
    tower = TOWER_MM if tower is None else tower
    margin = TOWER_MARGIN_MM if margin is None else margin

    def overlaps(x, y):
        for ex0, ey0, ex1, ey1 in exclusions:
            if x < ex1 + margin and x + tower > ex0 - margin and y < ey1 + margin and y + tower > ey0 - margin:
                return True
        for (x0, x1), (y0, y1), _z in part_bounds:
            if x < x1 + margin and x + tower > x0 - margin and y < y1 + margin and y + tower > y0 - margin:
                return True
        return False

    def clearance(x, y):
        cx, cy = x + tower / 2, y + tower / 2
        gaps = []
        for (x0, x1), (y0, y1), _z in part_bounds:
            dx = 0 if x0 <= cx <= x1 else min(abs(cx - x0), abs(cx - x1))
            dy = 0 if y0 <= cy <= y1 else min(abs(cy - y0), abs(cy - y1))
            gaps.append((dx * dx + dy * dy) ** 0.5)
        return min(gaps) if gaps else max(bed_x, bed_y)

    step = 5
    # Orca grows the tower past its nominal width (brim plus purge depth); a
    # tower flush with the bed edge slices to G-code in the unprintable area.
    edge = math.ceil(TOWER_EDGE_MM)
    top_x = bed_x - tower - edge
    top_y = bed_y - tower - edge
    scored = sorted(((clearance(x, y), x, y)
                     for y in range(edge, int(top_y) + 1, step)
                     for x in range(edge, int(top_x) + 1, step) if not overlaps(x, y)),
                    key=lambda c: (-c[0], c[2], c[1]))
    if not scored:
        raise RuntimeError(f'no prime tower position clears every part on the {bed_x:g} x {bed_y:g} mm bed')
    picked = []
    for _score, x, y in scored:
        if all(abs(x - px) >= spread or abs(y - py) >= spread for px, py in picked):
            picked.append((x, y))
            if len(picked) == limit:
                break
    return picked


def prime_tower_xy(part_bounds, bed=None, tower=None, margin=None, exclusions=()):
    """Best axis-aligned tower origin (the old fixed (15, 150) landed inside a stencil); None when towerless."""
    candidates = prime_tower_candidates(part_bounds, bed=bed, tower=tower, margin=margin, limit=1,
                                        exclusions=exclusions)
    return candidates[0] if candidates else None


def _identity_for_key(source, key):
    from .source_colors import component_parts
    with zipfile.ZipFile(source) as archive:
        leaf = next(p for p in component_parts(archive) if p['key'] == key)
    return leaf['model_path'], leaf['object_id']
