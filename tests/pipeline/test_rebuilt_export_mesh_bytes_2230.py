"""The rebuilt color export rewrites plain mesh bodies as bytes (#2230).

``export_color_geometry`` parsed every vertex and triangle of the source into ElementTree elements, only to
write the same triangles back with new coordinates and paint codes. ``mesh_text`` now does that on the
source bytes for the plain form slicers write, and answers None for anything else. The ElementTree path is
the oracle here: the same source is exported with ``mesh_text`` turned off and every member, the mapping,
the report and any refusal must be equal. The work is counted too: no element per vertex or triangle.
"""
import random
import re
import xml.etree.ElementTree as ET
import zipfile

import numpy as np
import pytest

from print_handy.core import color_geometry as cg
from print_handy.core import mesh_fast, mesh_text, painted_geometry
from tests.corpus.large_painted import make_model

from .test_color_export_direct_2152 import _decisions, _members, _old_rewrite, _outcome, _sources, _without_converted_sha, _write_3mf

CORE = cg.CORE
TABLE = {1: 2, 2: 3, 3: 1, 4: 4}
VERTICES = [('0', '0', '0'), ('10', '0', '0'), ('0', '10', '0'), ('0', '0', '1e1')]
FACES = ['v1="0" v2="2" v3="1"', 'v1="0" v2="1" v3="3"', 'v1="1" v2="2" v3="3"', 'v1="0" v2="3" v3="2"']


def _body(sep='\n     ', close='/>', extras=('', '', '', ''), vertices=VERTICES, faces=FACES):
    points = sep.join(f'<vertex x="{x}" y="{y}" z="{z}"{close}' for x, y, z in vertices)
    triangles = sep.join(f'<triangle {face}{extra}{close}' for face, extra in zip(faces, extras, strict=True))
    return f'{sep}<vertices>{sep}{points}{sep}</vertices>{sep}<triangles>{sep}{triangles}{sep}</triangles>{sep}'


def _model(*bodies, transform='1 0 0 0 1 0 0 0 1 50 60 0', newline='\n', head='', spacing=40):
    objects = ''.join(f'  <object id="{i}" name="part {i}" type="model">\n   <mesh>{body}</mesh>\n  </object>\n'
                      for i, body in enumerate(bodies, 1))
    items = ''.join(f'  <item objectid="{i}" transform="{transform[:transform.rfind(" ", 0, transform.rfind(" ", 0, transform.rfind(" ")))]}'
                    f' {50 + spacing * i} 60 0" printable="1"/>\n' for i in range(1, len(bodies) + 1))
    text = (f'<?xml version="1.0" encoding="UTF-8"?>\n{head}<model unit="millimeter" xmlns="{CORE}" '
            f'xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06">\n <resources>\n{objects} </resources>\n'
            f' <build>\n{items} </build>\n</model>\n')
    return text.replace('\n', newline).encode()


def _bodies_off(monkeypatch):
    monkeypatch.setattr(mesh_text, 'mesh_bodies', lambda *args: None)


def _export(src, out, decisions, **kw):
    mapping, report = cg.export_color_geometry(src, out, decisions, **kw)
    return mapping, repr(_without_converted_sha(report)), _members(out)


def _same_as_elementtree(tmp_path, monkeypatch, src, **kw):
    """Export ``src`` both ways, require equal results, return whether every mesh went the byte way."""
    decisions = _decisions(src)
    real, taken = mesh_text.mesh_bodies, []

    def spy(*args):
        taken.append(real(*args) is not None)
        return real(*args)

    with monkeypatch.context() as patch:
        patch.setattr(mesh_text, 'mesh_bodies', spy)
        new = _outcome(lambda: _export(src, tmp_path / 'new.3mf', decisions, **kw))
    with monkeypatch.context() as patch:
        _bodies_off(patch)
        old = _outcome(lambda: _export(src, tmp_path / 'old.3mf', decisions, **kw))
    assert new == old
    return bool(taken) and all(taken), new


@pytest.mark.parametrize('kind,as_bytes', [('painted', True), ('mmu', False), ('unpainted', True), ('cutter', True)])
@pytest.mark.parametrize('identity_tools', [False, True])
def test_every_source_kind_exports_the_same_package(tmp_path, monkeypatch, kind, as_bytes, identity_tools):
    src = _sources(tmp_path)[kind]
    taken, result = _same_as_elementtree(tmp_path, monkeypatch, src, identity_tools=identity_tools)
    assert result[0] != 'raised'
    assert taken is as_bytes


def test_the_same_package_scaled_turned_and_measured(tmp_path, monkeypatch):
    src = _sources(tmp_path)['painted']
    for kw in ({'scale': 0.5}, {'rotation': [0, -1, 0, 1, 0, 0, 0, 0, 1]}):
        assert _same_as_elementtree(tmp_path, monkeypatch, src, **kw)[0]
    decisions = _decisions(src)
    new = cg.export_color_geometry(src, None, decisions, scale=0.5)
    _bodies_off(monkeypatch)
    assert repr(new) == repr(cg.export_color_geometry(src, None, decisions, scale=0.5))


_PLAIN = {
    'indented': _body(),
    'one_line': _body(sep=''),
    'spaced_close': _body(close=' />'),
    'mixed_triangle_close': _body().replace('v3="3"/>', 'v3="3" />', 1),
    'support_and_seam_paint': _body(extras=(' paint_supports="4"', ' paint_seam="8" paint_fuzzy_skin="4"', '', '')),
    'exponents_and_signs': _body(vertices=[('-0', '0.0', '0'), ('1e1', '0', '-0.0'), ('0', '+10', '0'), ('0', '0', '1.0E+1')]),
    'leading_zero_index': _body(faces=['v1="00" v2="2" v3="1"', *FACES[1:]]),
}
_ELEMENTS = {
    'material_ids': _body(extras=(' pid="3" p1="0"', '', '', '')),
    'prusa_paint': _body(extras=(' slic3rpe:mmu_segmentation="4"', '', '', '')),
    'namespaced_seam': _body(extras=(' slic3rpe:custom_seam="4"', '', '', '')),
    'escaped_value': _body(extras=(' note="a&amp;b"', '', '', '')),
    'equals_in_value': _body(extras=(' note="a=b"', '', '', '')),
    'close_marker_in_value': _body(extras=(' note="x/>y"', '', '', '')),
    'spaced_close_marker_in_value': _body(extras=(' note="x />y"', '', '', '')),
    'non_ascii_value': _body(extras=(' note="é"', '', '', '')),
    'two_spaces': _body().replace('<triangle v1', '<triangle  v1', 1),
    'reordered_indices': _body(faces=['v3="1" v1="0" v2="2"', *FACES[1:]]),
    'reordered_axes': _body().replace('x="0" y="0" z="0"', 'y="0" x="0" z="0"', 1),
    'uneven_vertex_indent': _body().replace('/>\n     <vertex x="0" y="10"', '/>\n<vertex x="0" y="10"', 1),
    'open_close_vertex': _body().replace('z="0"/>', 'z="0"></vertex>', 1),
    'comment_inside': _body().replace('<triangles>', '<triangles><!-- note -->', 1),
}


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
@pytest.mark.parametrize('case', [*_PLAIN, *_ELEMENTS])
def test_crafted_bodies_export_the_same_package(tmp_path, monkeypatch, case, newline):
    body = {**_PLAIN, **_ELEMENTS}[case]
    src = _write_3mf(tmp_path / 'src.3mf', _model(body, _body(), newline=newline))
    taken, _result = _same_as_elementtree(tmp_path, monkeypatch, src)
    # One mesh outside the plain form sends the whole part through ElementTree.
    assert taken is (case in _PLAIN)


@pytest.mark.parametrize('old,new,as_bytes', [
    (b' paint_color="8"', b' paint_supports="4" paint_color="8" paint_seam="8"', True),
    (b' paint_color="0C"', b' paint_color=""', True),
    (b' />', b'/>', True),
    (b' paint_color="1C"', b' slic3rpe:mmu_segmentation="1C"', False),
    (b' paint_color="4"', b' p1="0" paint_color="4"', False),
])
def test_painted_variants_export_the_same_package(tmp_path, monkeypatch, old, new, as_bytes):
    members = _members(_sources(tmp_path)['painted'])
    model = members['3D/3dmodel.model']
    assert old in model
    model = model.replace(old, new)
    if b'slic3rpe:' in new:
        model = model.replace(b'<model ', b'<model xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06" ', 1)
    src = tmp_path / 'variant.3mf'
    with zipfile.ZipFile(src, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in {**members, '3D/3dmodel.model': model}.items():
            archive.writestr(name, data)
    taken, result = _same_as_elementtree(tmp_path, monkeypatch, src, identity_tools=True)
    assert result[0] != 'raised' and taken is as_bytes


@pytest.mark.parametrize('head', ['<!-- <mesh></mesh> -->\n', ''])
def test_text_that_looks_like_a_mesh_never_shifts_a_body(tmp_path, monkeypatch, head):
    src = _write_3mf(tmp_path / 'src.3mf', _model(_body(), _body(sep=' '), head=head))
    taken, result = _same_as_elementtree(tmp_path, monkeypatch, src)
    assert result[0] != 'raised' and taken is (not head)


@pytest.mark.parametrize('extra', ['', ' paint_supports="4"'])
def test_a_mirrored_mesh_is_rewound_or_refused_as_before(tmp_path, monkeypatch, extra):
    src = _write_3mf(tmp_path / 'src.3mf', _model(_body(extras=(extra, '', '', '')), transform='-1 0 0 0 1 0 0 0 1 50 60 0'))
    _taken, result = _same_as_elementtree(tmp_path, monkeypatch, src)
    assert (result[0] == 'raised') is bool(extra)


def test_a_nonfinite_vertex_and_a_bad_paint_code_are_refused_as_before(tmp_path, monkeypatch):
    src = _write_3mf(tmp_path / 'far.3mf', _model(_body(vertices=[('1e308', '0', '0'), *VERTICES[1:]]),
                                                 transform='1e10 0 0 0 1 0 0 0 1 50 60 0'))
    assert _same_as_elementtree(tmp_path, monkeypatch, src)[1][0] == 'raised'
    data = _model(_body(extras=(' paint_color="8"', ' paint_color="3"', '', '')))
    structure, tables = _read(tmp_path, data)
    body = mesh_text.mesh_bodies(data, tables, ['1'], str)['1']
    with pytest.raises(Exception) as new:
        body.rewritten(body.vertices, lambda code: painted_geometry.remap_code(code, TABLE))
    with pytest.raises(type(new.value), match=re.escape(str(new.value))):
        painted_geometry.remap_code('3', TABLE)


def test_a_part_the_table_reader_raises_on_is_left_to_elementtree(tmp_path, monkeypatch):
    src = _sources(tmp_path)['painted']
    decisions = _decisions(src)
    new = _export(src, tmp_path / 'new.3mf', decisions)

    def broken(*args):
        raise KeyError('v1')

    monkeypatch.setattr(mesh_fast, 'archive_tables', broken)
    assert _export(src, tmp_path / 'old.3mf', decisions) == new


def _read(tmp_path, data):
    path = _write_3mf(tmp_path / 'read.3mf', data)
    with zipfile.ZipFile(path) as archive:
        return mesh_fast.archive_tables(archive, '3D/3dmodel.model')


def test_random_bodies_are_rewritten_to_the_bytes_elementtree_writes(tmp_path):
    """The rewrite alone, painted and not: whatever ``mesh_bodies`` accepts equals the ElementTree edit."""
    rng = random.Random(2230)
    codes = ['', '4', '8', '0C', '1C', 'FC4', '48C2']
    code_table = {n: 1 + n % 4 for n in range(0, 40)}
    accepted = 0
    for _round in range(150):
        count = rng.randint(3, 9)
        vertices = [tuple(rng.choice([repr(rng.uniform(-200, 200)), str(rng.randint(-9, 9)), '1e-7', '-0'])
                          for _ in range(3)) for _ in range(count)]
        faces = ['v1="%d" v2="%d" v3="%d"' % tuple(rng.sample(range(count), 3)) for _ in range(rng.randint(1, 12))]
        extras = [rng.choice(['', f' paint_color="{rng.choice(codes)}"', ' paint_supports="4"',
                              f' face_property="a b" paint_color="{rng.choice(codes)}" paint_seam="8"']) for _ in faces]
        body = _body(sep=rng.choice(['', '\n', '\n    ', '\t', ' \n']), close=rng.choice(['/>', ' />']),
                     extras=extras, vertices=vertices, faces=faces)
        data = _model(body, newline=rng.choice(['\n', '\r\n']))
        _structure, tables = _read(tmp_path, data)
        bodies = mesh_text.mesh_bodies(data, tables, ['1'], str) if tables else None
        if bodies is None:
            continue
        accepted += 1
        mesh = next(ET.fromstring(data).iter('{' + CORE + '}mesh'))
        placed = np.asarray([[rng.choice([-0.0, 1e16, 1e-9, rng.uniform(-300, 300)]) for _ in range(3)] for _ in range(count)])
        for mode in ('painted', 'plain'):
            remap = (lambda code: painted_geometry.remap_code(code, code_table)) if mode == 'painted' else None
            new = _outcome(bodies['1'].rewritten, placed, remap)
            old = _outcome(_old_rewrite, mesh, placed.tolist(), mode, code_table)
            if old[0] == 'raised':
                assert new == old
            else:
                assert new == re.search(rb'<mesh>(.*)</mesh>', old[0], re.S).group(1)
    assert accepted >= 100


def test_the_export_builds_no_element_per_vertex_or_triangle(tmp_path, monkeypatch):
    """Counts the work, not the time: 2 elements per vertex and triangle is what made this slow."""
    src = tmp_path / 'gate-small.3mf'
    make_model.build(src, size='small')
    decisions = _decisions(src)
    built = []
    real = ET.fromstring

    def fromstring(text, *args, **kwargs):
        root = real(text, *args, **kwargs)
        built.append(sum(1 for node in root.iter() if node.tag.split('}')[-1] in ('vertex', 'triangle')))
        return root

    monkeypatch.setattr(ET, 'fromstring', fromstring)
    cg.export_color_geometry(src, tmp_path / 'out.3mf', decisions, identity_tools=True)
    assert built and sum(built) == 0
    _bodies_off(monkeypatch)
    cg.export_color_geometry(src, tmp_path / 'out.3mf', decisions, identity_tools=True)
    assert sum(built) > make_model.triangle_count('small')  # the count sees the ElementTree path
