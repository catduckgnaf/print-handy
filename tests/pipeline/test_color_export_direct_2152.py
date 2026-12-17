"""export_color_geometry writes its meshes directly (#2152).

The written multicolor export used to deep copy every leaf mesh, edit the
copy (core namespace, no material ids, ``paint_color`` remapped or
translated from PrusaSlicer ``mmu_segmentation``, vertices placed) and
serialize it through ElementTree, and it kept world points as per-vertex
Python tuples. It now reads the points into float64 arrays with the scalar
arithmetic and writes each mesh's text straight from the parsed element.
The old rewrite is the oracle: these tests rebuild it here (deep copy, edit,
``ET.tostring``) and require the same bytes, on every mesh of a painted, a
PrusaSlicer-painted, an unpainted multi-part and a cutter source, on crafted
meshes built to hit the corners, and end to end against the export with the
direct writer turned off. A mesh the direct writer cannot reproduce takes
the old path and still exports the same bytes.
"""
import copy
import json
import math
import random
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import numpy as np
import pytest

from print_handy.core import color_geometry as cg
from print_handy.core import painted_geometry, source_colors
from print_handy.jobs import filament as jobs_filament
from tests.corpus.large_painted import make_model

from .test_color_geometry import _cutter_source

CORE = cg.CORE
STATE = Path(__file__).parent / 'fixtures' / 'printer_hardware.json'
CASES = Path(__file__).parents[1] / 'corpus' / 'cases'
PRUSA_MMU = CASES / 'prusa-mmu-project' / 'model.3mf'
COUPON = CASES / 'assembly-3c-tight' / 'model.3mf'
TABLE = {1: 2, 2: 3, 3: 1, 4: 4}


def _tag(name):
    return '{' + CORE + '}' + name


def _decisions(src):
    """part_slots_v1 decisions: every prompt row gets a loaded slot."""
    state = json.loads(STATE.read_text())
    manifest = source_colors.inventory(src)
    slots = sorted(state['filament_slots'], key=int)

    def selection(n):
        slot = slots[(n - 1) % len(slots)]
        return jobs_filament.resolve_filament_selection(state, dict(state['filament_slots'][slot], slot=int(slot)))

    choices = {}
    for row in source_colors.canonical_prompts(manifest):
        match = re.fullmatch(r'filament:(\d+)', row['key'])
        choices[row['key']] = selection(int(match.group(1)) if match else 1)
    return {'schema': 'part_slots_v1', 'mode': 'per_part', 'source_sha256': manifest['source_sha256'],
            'choices': choices}


def _write_3mf(path, model, settings=None):
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('[Content_Types].xml', '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>')
        z.writestr('_rels/.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
        z.writestr('3D/3dmodel.model', model)
        if settings is not None:
            z.writestr('Metadata/model_settings.config', settings)
    return path


def _gate_small(tmp_path):
    path = tmp_path / 'gate-small.3mf'
    make_model.build(path, size='small')
    return path


def _sources(tmp_path):
    """The four source kinds the export distinguishes."""
    return {'painted': _gate_small(tmp_path), 'mmu': PRUSA_MMU, 'unpainted': COUPON,
            'cutter': _cutter_source(tmp_path / 'cutter.3mf')}


# --- the old rewrite, rebuilt here as the oracle ------------------------------

def _old_rewrite(mesh, placed, mode, table=TABLE):
    """The per-mesh rewrite export_color_geometry ran before #2152, serialized alone."""
    new_mesh = copy.deepcopy(mesh)
    for node in new_mesh.iter():
        node.tag = _tag(node.tag.split('}')[-1])
        if mode == 'cutter':
            node.attrib.pop('paint_color', None)
    for tri in new_mesh.find(_tag('triangles')):
        for attr in ('pid', 'p1', 'p2', 'p3'):
            tri.attrib.pop(attr, None)
        if mode == 'cutter':
            for key in [k for k in tri.attrib if k.split('}')[-1] == 'mmu_segmentation']:
                del tri.attrib[key]
            continue
        mmu_key = next((k for k in tri.attrib if k.split('}')[-1] == 'mmu_segmentation'), None)
        if mode == 'painted':
            code = tri.get('paint_color')
            if code:
                tri.set('paint_color', painted_geometry.remap_code(code, table))
            elif mmu_key is not None:
                tri.set('paint_color', painted_geometry.remap_code(tri.get(mmu_key), table))
        else:
            tri.attrib.pop('paint_color', None)
        if mmu_key is not None:
            del tri.attrib[mmu_key]
    for vertex, xyz in zip(new_mesh.find(_tag('vertices')), placed, strict=False):
        for a, axis in enumerate(('x', 'y', 'z')):
            vertex.set(axis, repr(xyz[a]))
    ET.register_namespace('', CORE)
    model = ET.Element(_tag('model'))
    ET.SubElement(model, _tag('object')).append(new_mesh)
    return ET.tostring(model, encoding='utf-8', xml_declaration=True), len(new_mesh.find(_tag('triangles')))


def _direct_rewrite(mesh, placed, mode, table=TABLE):
    """The same one-mesh model with the mesh written by the direct writer, or None."""
    memo = {}

    def remap(code):
        if code not in memo:
            memo[code] = painted_geometry.remap_code(code, table)
        return memo[code]

    out = cg._color_mesh_xml(mesh, np.asarray(placed, dtype=np.float64).reshape((-1, 3)), mode, remap)
    if out is None:
        return None
    ET.register_namespace('', CORE)
    model = ET.Element(_tag('model'))
    placeholder = ET.SubElement(ET.SubElement(model, _tag('object')), _tag('mesh'))
    placeholder.text = '\x00MESH0\x00'
    placeholder.tail = mesh.tail
    return cg._splice_mesh_text(ET.tostring(model, encoding='utf-8', xml_declaration=True), {0: out[0]}), out[1]


def _outcome(fn, *args):
    try:
        return fn(*args)
    except Exception as exc:  # the same refusal is part of equivalence
        return ('raised', type(exc).__name__, str(exc))


def _meshes(src):
    with zipfile.ZipFile(src) as z:
        for name in z.namelist():
            if name.endswith('.model'):
                yield from ET.fromstring(z.read(name)).iter(_tag('mesh'))


def _placements(mesh):
    """Placed rows for a mesh: shifted source coordinates, and a variant with signed zeros and wide exponents."""
    verts = next(n for n in mesh if n.tag.split('}')[-1] == 'vertices')
    base = [[float(v.get(k)) for k in ('x', 'y', 'z')] for v in verts]
    shifted = [[x * 1.000001 + 0.1, y - 7.25, z + 1e-9] for x, y, z in base]
    rng = random.Random(len(base))
    odd = [[-0.0, rng.choice([1e-7, 1e16, -123.456789012345, 0.0]), z * 3.3] for _x, _y, z in base]
    return shifted, odd


@pytest.mark.parametrize('kind', ['painted', 'mmu', 'unpainted', 'cutter'])
def test_every_source_mesh_writes_the_old_rewrite_bytes(tmp_path, kind):
    src = _sources(tmp_path)[kind]
    checked = 0
    for mesh in _meshes(src):
        for placed in _placements(mesh):
            for mode in ('painted', 'plain', 'cutter'):
                direct = _outcome(_direct_rewrite, mesh, placed, mode)
                assert direct is not None, f'{kind} mesh took the fallback in {mode} mode'
                assert direct == _outcome(_old_rewrite, mesh, placed, mode)
                checked += 1
    assert checked >= 6


_CRAFTED = {
    # attribute orders, material ids, empty paint, PrusaSlicer paint, CRLF/tab indentation
    'orders': ('\r\n<vertices>\t<vertex x="0" y="0" z="0" />\n <vertex x="1" y="0" z="0"/> <vertex x="0" y="1" z="0"/>'
               '</vertices>\r\n<triangles>\n'
               '<triangle pid="3" p1="0" v1="0" v2="1" v3="2" paint_color="8"/>\n'
               '<triangle paint_color="0C" v3="2" v2="1" v1="0" p2="1"/>\t'
               '<triangle v1="0" v2="1" v3="2" paint_color=""/>'
               '<triangle v1="0" v2="1" v3="2" slic3rpe:mmu_segmentation="4" p3="2"/>'
               '<triangle v1="0" v2="1" v3="2" mmu_segmentation="1C"/>'
               '<triangle v1="0" v2="1" v3="2" custom_supports="4" other="x y"/>'
               '</triangles>\n'),
}
ALL_MODES = ('painted', 'plain', 'cutter')
# triangle -> the modes whose rewrite the direct writer declines (the others must match it)
_FALLBACK = {
    # both paint spellings: the painted rewrite depends on the paint_color value
    'both_paints': ('<triangle v1="0" v2="1" v3="2" paint_color="8" slic3rpe:mmu_segmentation="4"/>', ('painted',)),
    # only the first mmu_segmentation is dropped; the other is kept as written
    'two_mmu': ('<triangle v1="0" v2="1" v3="2" mmu_segmentation="4" slic3rpe:mmu_segmentation="8"/>',
                ('painted', 'plain')),
    'two_mmu_kept_bare': ('<triangle v1="0" v2="1" v3="2" slic3rpe:mmu_segmentation="4" mmu_segmentation="8"/>', ()),
    'namespaced': ('<triangle v1="0" v2="1" v3="2" slic3rpe:custom_seam="4"/>', ALL_MODES),
    'escaped_value': ('<triangle v1="0" v2="1" v3="2" note="a&amp;b"/>', ALL_MODES),
    'newline_value': ('<triangle v1="0" v2="1" v3="2" note="a&#10;b"/>', ALL_MODES),
    'quote_value': ('<triangle v1="0" v2="1" v3=\'2"\'/>', ALL_MODES),
    'child': ('<triangle v1="0" v2="1" v3="2"><x/></triangle>', ALL_MODES),
    'text': ('<triangle v1="0" v2="1" v3="2">t</triangle>', ALL_MODES),
    'tail': ('<triangle v1="0" v2="1" v3="2"/>tail', ALL_MODES),
}


def _crafted_mesh(inner):
    xml = ('<model xmlns="' + CORE + '" xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06"><mesh>'
           + inner + '</mesh></model>')
    return ET.fromstring(xml)[0]


def test_crafted_attribute_orders_and_paint_spellings_match_the_old_rewrite():
    mesh = _crafted_mesh(_CRAFTED['orders'])
    for placed in _placements(mesh):
        for mode in ('painted', 'plain', 'cutter'):
            direct = _outcome(_direct_rewrite, mesh, placed, mode)
            assert direct is not None and direct == _outcome(_old_rewrite, mesh, placed, mode), mode


def test_a_bad_paint_code_raises_the_same_error_from_the_same_triangle():
    inner = ('<vertices><vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/></vertices>'
             '<triangles><triangle v1="0" v2="1" v3="2" paint_color="8"/>'
             '<triangle v1="0" v2="1" v3="2" slic3rpe:mmu_segmentation=""/>'
             '<triangle v1="0" v2="1" v3="2" paint_color="3"/></triangles>')
    mesh = _crafted_mesh(inner)
    placed = [[0.0, 0.0, 0.0]] * 3
    old = _outcome(_old_rewrite, mesh, placed, 'painted')
    assert old[0] == 'raised'
    assert _outcome(_direct_rewrite, mesh, placed, 'painted') == old


@pytest.mark.parametrize('case', sorted(_FALLBACK))
def test_triangles_the_direct_writer_cannot_reproduce_take_the_old_path(case):
    triangle, declined = _FALLBACK[case]
    inner = ('<vertices><vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/></vertices>'
             '<triangles><triangle v1="0" v2="1" v3="2"/>' + triangle + '</triangles>')
    mesh = _crafted_mesh(inner)
    placed = [[1.5, 2.5, 3.5]] * 3
    for mode in ALL_MODES:
        direct = _outcome(_direct_rewrite, mesh, placed, mode)
        if mode in declined:
            assert direct is None, mode
        else:
            assert direct is not None and direct == _outcome(_old_rewrite, mesh, placed, mode), mode


@pytest.mark.parametrize('inner', [
    '<vertices><vertex x="0" y="0" z="0" w="1"/></vertices><triangles><triangle v1="0" v2="0" v3="0"/></triangles>',
    '<vertices><vertex y="0" x="0" z="0"/></vertices><triangles><triangle v1="0" v2="0" v3="0"/></triangles>',
    '<vertices><vertex x="0" y="0" z="0"/></vertices><triangles/>',
    '<vertices><vertex x="0" y="0" z="0"/></vertices><triangles><triangle v1="0" v2="0" v3="0"/></triangles><extra/>',
    '<vertices a="1"><vertex x="0" y="0" z="0"/></vertices><triangles><triangle v1="0" v2="0" v3="0"/></triangles>',
    '<vertices><vertex x="0" y="0" z="0"/><thing x="0" y="0" z="0"/></vertices><triangles><triangle v1="0" v2="0" v3="0"/></triangles>',
    'text<vertices><vertex x="0" y="0" z="0"/></vertices><triangles><triangle v1="0" v2="0" v3="0"/></triangles>',
])
def test_unusual_mesh_structure_takes_the_old_path(inner):
    mesh = _crafted_mesh(inner)
    placed = np.zeros((sum(1 for _ in mesh[0]), 3))
    assert cg._color_mesh_xml(mesh, placed, 'plain') is None


# --- end to end ----------------------------------------------------------------

def _members(path):
    with zipfile.ZipFile(path) as z:
        return {name: z.read(name) for name in z.namelist()}


def _without_converted_sha(report):
    return {k: v for k, v in report.items() if k != 'converted_sha256'}


@pytest.mark.parametrize('kind', ['painted', 'mmu', 'unpainted', 'cutter'])
def test_export_matches_the_export_with_the_direct_writer_off(tmp_path, monkeypatch, kind):
    src = _sources(tmp_path)[kind]
    decisions = _decisions(src)
    calls = []
    real = cg._color_mesh_xml

    def spy(*args, **kwargs):
        out = real(*args, **kwargs)
        calls.append(out is not None)
        return out

    monkeypatch.setattr(cg, '_color_mesh_xml', spy)
    new = cg.export_color_geometry(src, tmp_path / 'new.3mf', decisions)
    assert calls and all(calls), 'every mesh of these sources is written directly'
    monkeypatch.setattr(cg, '_color_mesh_xml', lambda *args, **kwargs: None)
    old = cg.export_color_geometry(src, tmp_path / 'old.3mf', decisions)
    assert new[0] == old[0]
    assert repr(_without_converted_sha(new[1])) == repr(_without_converted_sha(old[1]))
    assert _members(tmp_path / 'new.3mf') == _members(tmp_path / 'old.3mf')


def test_painted_gate_model_never_copies_or_serializes_a_mesh_element(tmp_path, monkeypatch):
    src = _gate_small(tmp_path)
    decisions = _decisions(src)
    mesh_tags = {'mesh', 'vertices', 'triangles', 'vertex', 'triangle'}
    copied, serialized = [], []
    real_deepcopy = copy.deepcopy

    def deepcopy(obj, *args, **kwargs):
        if isinstance(obj, ET.Element) and obj.tag.split('}')[-1] in mesh_tags:
            copied.append(obj.tag)
        return real_deepcopy(obj, *args, **kwargs)

    real_serialize = ET._serialize_xml

    def serialize(write, elem, *args, **kwargs):
        if isinstance(elem.tag, str) and elem.tag.split('}')[-1] in ('vertex', 'triangle'):
            serialized.append(elem.tag)
        return real_serialize(write, elem, *args, **kwargs)

    monkeypatch.setattr(copy, 'deepcopy', deepcopy)
    monkeypatch.setattr(ET, '_serialize_xml', serialize)
    monkeypatch.setitem(ET._serialize, 'xml', serialize)
    _mapping, report = cg.export_color_geometry(src, tmp_path / 'out.3mf', decisions, identity_tools=True)
    assert copied == [] and serialized == []
    # The check would have seen them: the reference rewrite copies and serializes.
    mesh = next(_meshes(src))
    _old_rewrite(mesh, [[0.0, 0.0, 0.0]] * sum(1 for _ in mesh[0]), 'painted')
    assert copied and serialized
    assert report['parts'][0]['triangles'] == make_model.triangle_count('small')
    with zipfile.ZipFile(tmp_path / 'out.3mf') as z:
        model = z.read('3D/3dmodel.model')
    assert model.count(b'<triangle ') == make_model.triangle_count('small')
    assert b'\x00' not in model


def _scalar_points(mesh, chain):
    """The old per-vertex world points (Python sum() per coordinate), with its refusal."""
    points = []
    for vertex in next(n for n in mesh if n.tag.split('}')[-1] == 'vertices'):
        point = tuple(float(vertex.get(k)) for k in ('x', 'y', 'z'))
        for m in chain:
            point = tuple(sum(point[j] * m[j * 3 + i] for j in range(3)) + m[9 + i] for i in range(3))
        if not all(math.isfinite(v) for v in point):
            raise RuntimeError('nonfinite 3MF vertex')
        points.append(point)
    return points


def _single_mesh_reference(src, report, chain, mode):
    """The whole exported <mesh>...</mesh> of a one-mesh source, from the old rewrite."""
    mesh = next(_meshes(src))
    move = report['translation_mm']
    placed = [tuple(p[a] + move[a] for a in range(3)) for p in _scalar_points(mesh, chain)]
    data, _count = _old_rewrite(mesh, placed, mode, table={})
    return re.search(rb'<mesh>.*</mesh>', data, re.S).group(0)


def _exported_mesh(path):
    with zipfile.ZipFile(path) as z:
        return re.search(rb'<mesh>.*</mesh>', z.read('3D/3dmodel.model'), re.S).group(0)


_ODD_VERTICES = ('<vertices><vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/>'
                 '<vertex x="0" y="0" z="10"/></vertices>')
_ODD_TRIANGLES = ('<triangles><triangle v1="0" v2="2" v3="1"{extra}/><triangle v1="0" v2="1" v3="3"/>'
                  '<triangle v1="1" v2="2" v3="3"/><triangle v1="0" v2="3" v3="2"/></triangles>')


@pytest.mark.parametrize('case', ['extra_child', 'escaped_value'])
def test_an_unpainted_mesh_the_direct_writer_declines_exports_through_the_old_path(tmp_path, monkeypatch, case):
    inner = _ODD_VERTICES + _ODD_TRIANGLES.format(extra=' note="a&amp;b"' if case == 'escaped_value' else '')
    if case == 'extra_child':
        inner += '<metadatagroup/>'
    model = ('<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xmlns="' + CORE + '">\n <resources>\n'
             '  <object id="1" name="body" type="model">\n   <mesh>' + inner + '</mesh>\n  </object>\n </resources>\n'
             ' <build>\n  <item objectid="1" transform="0 1 0 -1 0 0 0 0 1 10 20 0" printable="1"/>\n </build>\n</model>\n')
    src = _write_3mf(tmp_path / f'{case}.3mf', model)
    calls = []
    real = cg._color_mesh_xml
    monkeypatch.setattr(cg, '_color_mesh_xml', lambda *a, **k: calls.append(real(*a, **k)) or calls[-1])
    _mapping, report = cg.export_color_geometry(src, tmp_path / 'out.3mf', _decisions(src))
    assert calls == [None]
    chain = [[0.0, 1.0, 0.0, -1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 10.0, 20.0, 0.0]]
    assert _exported_mesh(tmp_path / 'out.3mf') == _single_mesh_reference(src, report, chain, 'plain')


def test_a_painted_mesh_the_direct_writer_declines_exports_through_the_old_path(tmp_path, monkeypatch):
    gate = _gate_small(tmp_path)
    with zipfile.ZipFile(gate) as z:
        members = {name: z.read(name) for name in z.namelist()}
    members['3D/3dmodel.model'] = members['3D/3dmodel.model'].replace(
        b'<triangle v1="0" ', b'<triangle note="a&amp;b" v1="0" ', 1)
    src = tmp_path / 'painted-odd.3mf'
    with zipfile.ZipFile(src, 'w', zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    decisions = _decisions(src)
    calls, tables = [], []
    real = cg._color_mesh_xml
    real_remap = painted_geometry.remap_code
    monkeypatch.setattr(cg, '_color_mesh_xml', lambda *a, **k: calls.append(real(*a, **k)) or calls[-1])
    monkeypatch.setattr(painted_geometry, 'remap_code', lambda code, table: tables.append(dict(table))
                        or real_remap(code, table))
    _mapping, report = cg.export_color_geometry(src, tmp_path / 'out.3mf', decisions, identity_tools=True)
    assert calls == [None]
    exported = _exported_mesh(tmp_path / 'out.3mf')
    assert b'note="a&amp;b"' in exported and b'paint_color=' in exported
    # Each distinct code is remapped once per export, through one table.
    assert tables and all(t == tables[0] for t in tables)
    monkeypatch.setattr(painted_geometry, 'remap_code', real_remap)
    mesh = next(_meshes(src))
    item = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 128.0, 128.0, 18.0]
    component = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
    move = report['translation_mm']
    placed = [tuple(p[a] + move[a] for a in range(3)) for p in _scalar_points(mesh, [component, item])]
    data, _count = _old_rewrite(mesh, placed, 'painted', table=tables[0])
    assert exported == re.search(rb'<mesh>.*</mesh>', data, re.S).group(0)


def test_a_decode_scope_shares_read_only_points_between_measures_and_writes(tmp_path):
    src = _gate_small(tmp_path)
    decisions = _decisions(src)
    alone = cg.export_color_geometry(src, tmp_path / 'alone.3mf', decisions, scale=0.9)
    with painted_geometry.decode_scope():
        first = cg.export_color_geometry(src, None, decisions, scale=0.9)
        turned = cg.export_color_geometry(src, None, decisions, rotation=[0, -1, 0, 1, 0, 0, 0, 0, 1])
        scoped = cg.export_color_geometry(src, tmp_path / 'scoped.3mf', decisions, scale=0.9)
        again = cg.export_color_geometry(src, None, decisions, scale=0.9)
    assert first[1]['parts'] == scoped[1]['parts'] == again[1]['parts'] == alone[1]['parts']
    assert turned[1]['parts'] != first[1]['parts']
    assert _members(tmp_path / 'alone.3mf') == _members(tmp_path / 'scoped.3mf')
    for row in alone[1]['parts']:
        assert all(type(v) is float for pair in row['bounds_mm'] for v in pair)
    assert all(type(v) is float for pair in alone[1]['build_bounds_mm'] for v in pair)


# --- numbers -------------------------------------------------------------------

def _bits(values):
    return [struct.pack('<d', v) for v in values]


def _random_matrix(rng):
    if rng.random() < 0.3:
        return [rng.choice([0.0, 1.0, -1.0]) for _ in range(9)] + [rng.uniform(-200, 200) for _ in range(3)]
    return [rng.uniform(-2, 2) * 10 ** rng.randint(-3, 3) for _ in range(12)]


def test_vectorized_transforms_are_bit_identical_to_the_scalar_loop():
    """Python 3.12+ sum() is compensated, so a plain a + b + c would not do."""
    rng = random.Random(2152)
    points = [(rng.uniform(-1, 1) * 10 ** rng.randint(-6, 6), rng.choice([0.0, -0.0, rng.uniform(-300, 300)]),
               rng.uniform(-300, 300)) for _ in range(3000)]
    for _ in range(20):
        chain = [_random_matrix(rng) for _ in range(rng.randint(1, 3))]
        expected = []
        for point in points:
            for m in chain:
                point = tuple(sum(point[j] * m[j * 3 + i] for j in range(3)) + m[9 + i] for i in range(3))
            expected.append(point)
        got = np.asarray(points, dtype=np.float64)
        for m in chain:
            got = cg._transform_points(got, m)
        assert _bits(v for p in expected for v in p) == _bits(got.ravel().tolist())
    from print_handy.core.orca_adapter import _rotate
    turn = [0.0, -1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0]
    c, s = math.cos(0.7), math.sin(0.7)
    for m in (turn, [c, -s, 0.0, s, c, 0.0, 0.0, 0.0, 1.0]):
        expected = [_rotate(p, m) for p in points]
        got = cg._rotate_points(np.asarray(points, dtype=np.float64), m)
        assert _bits(v for p in expected for v in p) == _bits(got.ravel().tolist())


def test_leaf_points_refuse_the_same_vertex_as_the_scalar_loop():
    def vertices(rows):
        root = ET.fromstring('<vertices>' + ''.join(
            '<vertex ' + ' '.join(f'{k}="{v}"' for k, v in row.items()) + '/>' for row in rows) + '</vertices>')
        return list(root)

    ident = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
    big = [1e300, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
    cases = [
        ([{'x': '1', 'y': '2', 'z': '3'}, {'x': 'nan', 'y': '0', 'z': '0'}, {'x': 'bad', 'y': '0', 'z': '0'}], [ident]),
        ([{'x': '1', 'y': '2', 'z': '3'}, {'x': 'bad', 'y': '0', 'z': '0'}, {'x': 'inf', 'y': '0', 'z': '0'}], [ident]),
        ([{'x': '1', 'y': '2'}], [ident]),
        ([{'x': '1e10', 'y': '2', 'z': '3'}], [big]),
        ([{'x': ' 1_0 ', 'y': '-0', 'z': '3'}], [ident]),
    ]
    for rows, chain in cases:
        verts = vertices(rows)
        try:
            expected = ('ok', _bits(v for p in _scalar_points(_wrap(verts), chain) for v in p))
        except Exception as exc:
            expected = ('raised', type(exc).__name__, str(exc))
        try:
            got = ('ok', _bits(cg._leaf_points(verts, chain).ravel().tolist()))
        except Exception as exc:
            got = ('raised', type(exc).__name__, str(exc))
        assert got == expected, rows


def _wrap(verts):
    mesh = ET.Element('mesh')
    holder = ET.SubElement(mesh, 'vertices')
    holder.extend(verts)
    return mesh


def test_axis_extremes_keep_python_min_max_on_signed_zeros():
    rows = [np.array([[0.0, -0.0, 5.0], [-0.0, 0.0, -0.0]]), np.array([[3.0, 0.0, 0.0]])]
    for axis in range(3):
        values = [r[axis] for arr in rows for r in arr.tolist()]
        expected = (min(values), max(values))
        got = cg._axis_extremes(rows, axis)
        assert _bits(got) == _bits(expected)
    rows = [np.array([[1.5, -2.0, 7.0]]), np.array([[1.5, -3.0, 9.0], [0.5, 4.0, 9.0]])]
    assert [cg._axis_extremes(rows, a) for a in range(3)] == [(0.5, 1.5), (-3.0, 4.0), (7.0, 9.0)]
