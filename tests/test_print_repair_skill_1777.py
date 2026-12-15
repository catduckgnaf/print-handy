"""The bundled print repair skill (#1777): files, tool schemas and the confined tool runner."""
import json
import logging
import re

import numpy as np
import pytest

from print_handy.core import layer_scan, support_clearance
from print_handy.skills import print_repair
from print_handy.skills.print_repair import tools

from tests.core.test_layer_scan import box

DIAGNOSIS = {'island_scan', 'overhang_scan', 'bodies', 'watertight', 'nonmanifold_edges',
             'underside_profile', 'clearance_report'}
# Slices through the slicer the caller gives the session; tested on its own below.
PROBE = {'slice_probe'}
REPAIR = {'trim_below_plane', 'gusset_45', 'fill_under_lip', 'straight_base',
          'extend_underside', 'sink', 'reorient', 'repair_mesh'}


@pytest.fixture
def workspace(tmp_path):
    (tmp_path / 'source').mkdir()
    support_clearance._write_binary_stl(
        tmp_path / 'source' / 'part.stl',
        np.concatenate((box(0, 0, 0, 10, 10, 20), box(20, 0, 5, 30, 8, 7))))
    return tmp_path


def test_the_skill_loads_from_the_package():
    skill = print_repair.load()
    assert skill.name == 'print_repair'
    assert skill.instructions.startswith('# Print repair')
    assert set(skill.references) == {'bridges', 'defects-vs-design', 'orientation', 'printer-facts',
                                     'support-limits', 'worked-example-couch-organizer'}
    prompt = skill.system_prompt()
    for name, text in skill.references.items():
        assert f'## Reference: {name}' in prompt and text.strip() in prompt


def test_every_tool_named_in_the_instructions_is_registered():
    named = set(re.findall(r'`([a-z_]+)`', print_repair.load().instructions))
    assert named <= set(tools.TOOLS), named - set(tools.TOOLS)


@pytest.mark.parametrize('name', sorted(print_repair.load().references) + ['SKILL'])
def test_texts_are_short_and_carry_no_config_syntax(name):
    """References are under two pages and never hand end users config syntax."""
    skill = print_repair.load()
    text = skill.instructions if name == 'SKILL' else skill.references[name]
    assert len(text) < 6000 and len(text.splitlines()) < 110
    assert not re.search(r'^\s*\[[\w.\-]+\]\s*$', text, re.M), 'TOML table header'
    assert not re.search(r'^\s*[\w.]+\s*=\s*\S', text, re.M), 'key = value line'
    assert not re.search(r'PRINT_HANDY_|\.env\b|\.toml\b|\.ya?ml\b', text)
    assert '```' not in text


def test_schemas_are_openai_function_tools():
    schemas = tools.openai_tools()
    assert print_repair.load().tools == schemas
    names = [s['function']['name'] for s in schemas]
    assert set(names) == DIAGNOSIS | PROBE | (REPAIR - tools.UNAVAILABLE_REPAIRS)
    assert len(names) == len(set(names))
    assert set(tools.TOOLS) == DIAGNOSIS | PROBE | REPAIR
    assert tools.UNAVAILABLE_REPAIRS.isdisjoint(names)
    for schema in schemas:
        assert schema['type'] == 'function'
        function = schema['function']
        assert function['description']
        params = function['parameters']
        assert params['type'] == 'object' and params['additionalProperties'] is False
        assert 'mesh' in params['required']
        assert set(params['required']) <= set(params['properties'])
        for prop in params['properties'].values():
            assert prop['type'] in ('string', 'number', 'array') and prop['description']
    json.dumps(schemas)


def test_straight_base_replaces_a_leaning_foot_and_keeps_the_source(workspace):
    """#1777: straight_base writes a new file, reports the volume it adds, and
    leaves the uploaded mesh untouched."""
    from print_handy.core import mesh_repair
    from tests.core.test_layer_scan import leaning
    src = workspace / 'source' / 'part.stl'
    support_clearance._write_binary_stl(src, leaning(4, height=10, width=10, depth=20))
    before = src.read_bytes()
    reply = print_repair.Session(workspace).run(
        'straight_base', {'mesh': 'source/part.stl', 'height': 5})
    assert reply['ok'], reply
    result = reply['result']
    assert result['ok'] is True
    assert result['volume_added_mm3'] > 1
    made = workspace / result['new_mesh']
    assert made.is_file() and made.resolve() != src.resolve()
    assert src.read_bytes() == before
    tris = mesh_repair.load_triangles(made)
    assert float(np.min(tris[:, :, 2])) == pytest.approx(0, abs=0.05)
    # The new base is the section at the cut, so its bottom span matches
    # the mesh at z=5 rather than the old narrow foot.
    at_cut = tris[np.abs(tris[:, :, 2] - 5) < 0.2]
    bottom = tris[tris[:, :, 2] < 0.2]
    assert float(np.ptp(bottom[:, 0])) == pytest.approx(float(np.ptp(at_cut[:, 0])), abs=0.2)
    assert 'straight_base' in {item['function']['name'] for item in tools.openai_tools()}


def test_straight_base_refuses_when_a_separate_body_sits_below_the_cut(workspace):
    """#1777: a disconnected body wholly below height must not be silently dropped."""
    from tests.core.test_layer_scan import leaning
    src = workspace / 'source' / 'part.stl'
    combined = np.concatenate((
        leaning(4, height=10, width=10, depth=20),
        box(30, 0, 0, 36, 6, 3),
    ))
    support_clearance._write_binary_stl(src, combined)
    before = src.read_bytes()
    before_files = sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob('*'))
    reply = print_repair.Session(workspace).run(
        'straight_base', {'mesh': 'source/part.stl', 'height': 5})
    assert reply['ok'] is False
    result = reply['result']
    assert result['ok'] is False
    assert 'below' in result['error']
    assert src.read_bytes() == before
    assert sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob('*')) == before_files


def test_straight_base_refuses_an_open_mesh_without_writing(workspace):
    """#1777 (duckcatgnaf suggestion on #1998): a cut that cannot give a closed
    mesh refuses, leaves the source alone and writes no output file."""
    from tests.core.test_layer_scan import leaning
    src = workspace / 'source' / 'part.stl'
    solid = leaning(4, height=10, width=10, depth=20)
    open_top = solid[~np.all(np.abs(solid[:, :, 2] - 10) < 1e-9, axis=1)]
    assert len(open_top) < len(solid)
    support_clearance._write_binary_stl(src, open_top)
    before = src.read_bytes()
    before_files = sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob('*'))
    reply = print_repair.Session(workspace).run(
        'straight_base', {'mesh': 'source/part.stl', 'height': 5})
    assert reply['ok'] is False
    assert reply['result']['ok'] is False
    assert 'nothing was changed' in reply['result']['error'].lower()
    assert src.read_bytes() == before
    assert sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob('*')) == before_files


def test_island_scan_through_the_session(workspace):
    reply = print_repair.Session(workspace).run('island_scan', {'mesh': 'source/part.stl'})
    assert reply['ok'], reply
    result = reply['result']
    assert result['island_count'] == 1
    assert result['islands'][0]['z'] == pytest.approx(5.0)
    json.dumps(reply)


def test_every_tool_runs_through_the_session(workspace):
    session = print_repair.Session(workspace)
    extra = {'underside_profile': {'region': [20, 0, 30, 8]}}
    for name in sorted(DIAGNOSIS):
        reply = session.run(name, {'mesh': 'source/part.stl', **extra.get(name, {})})
        assert reply['ok'], (name, reply)
        json.dumps(reply)
    assert session.run('bodies', {'mesh': 'source/part.stl'})['result']['count'] == 2


def test_arguments_may_arrive_as_json_text(workspace):
    reply = print_repair.Session(workspace).run('bodies', '{"mesh": "source/part.stl"}')
    assert reply['ok'] and reply['result']['count'] == 2


@pytest.mark.parametrize('mesh,message', [
    ('../outside.stl', 'inside the job folder'),
    ('source/../../outside.stl', 'inside the job folder'),
    ('source/missing.stl', 'does not exist'),
    ('source/notes.txt', 'STL or 3MF'),
    ('', 'file path'),
])
def test_paths_stay_in_the_workspace(workspace, mesh, message):
    (workspace.parent / 'outside.stl').write_bytes((workspace / 'source' / 'part.stl').read_bytes())
    (workspace / 'source' / 'notes.txt').write_text('x')
    reply = print_repair.Session(workspace).run('bodies', {'mesh': mesh})
    assert reply == {'ok': False, 'error': reply['error']} and message in reply['error']


def test_absolute_paths_are_refused(workspace):
    absolute = str((workspace / 'source' / 'part.stl').resolve())
    reply = print_repair.Session(workspace).run('bodies', {'mesh': absolute})
    assert not reply['ok'] and 'relative' in reply['error']


@pytest.mark.parametrize('name,arguments,message', [
    ('rm_rf', {}, 'unknown tool'),
    ('bodies', {}, 'missing argument'),
    ('bodies', {'mesh': 'source/part.stl', 'force': True}, 'unknown argument'),
    ('island_scan', {'mesh': 'source/part.stl', 'layer_mm': 'thick'}, 'must be a number'),
    ('island_scan', {'mesh': 'source/part.stl', 'layer_mm': True}, 'must be a number'),
    ('island_scan', {'mesh': 'source/part.stl', 'layer_mm': 0}, 'must be above'),
    ('island_scan', {'mesh': 'source/part.stl', 'layer_mm': 5}, 'at most'),
    ('overhang_scan', {'mesh': 'source/part.stl', 'angle_deg': 90}, 'below'),
    ('underside_profile', {'mesh': 'source/part.stl', 'region': [0, 0, 1]}, 'wrong number'),
    ('underside_profile', {'mesh': 'source/part.stl', 'region': [0, 0, 'x', 1]}, 'must be a number'),
    ('bodies', '{not json', 'not valid JSON'),
    ('bodies', ['source/part.stl'], 'must be an object'),
])
def test_bad_calls_come_back_as_readable_errors(workspace, name, arguments, message):
    reply = print_repair.Session(workspace).run(name, arguments)
    assert not reply['ok'] and message in reply['error'], reply


def test_an_unexpected_failure_is_logged_and_reported(workspace, monkeypatch, caplog):
    def explode(path):
        raise RuntimeError('kernel on fire')
    monkeypatch.setattr(layer_scan, 'load', explode)
    with caplog.at_level(logging.ERROR, logger=tools.logger.name):
        reply = print_repair.Session(workspace).run('bodies', {'mesh': 'source/part.stl'})
    assert reply == {'ok': False, 'error': 'bodies failed: RuntimeError: kernel on fire'}
    assert 'print repair tool bodies failed' in caplog.text


def test_a_mesh_is_loaded_once_per_session(workspace, monkeypatch):
    calls = []
    real = layer_scan.load
    monkeypatch.setattr(layer_scan, 'load', lambda path: calls.append(path) or real(path))
    session = print_repair.Session(workspace)
    for name in ('bodies', 'island_scan', 'overhang_scan', 'watertight'):
        assert session.run(name, {'mesh': 'source/part.stl'})['ok']
    assert len(calls) == 1


def test_an_oversized_mesh_is_refused_before_loading(workspace, monkeypatch):
    calls = []
    monkeypatch.setattr(layer_scan, 'load', lambda path: calls.append(path))
    monkeypatch.setattr(tools, 'MAX_MESH_BYTES', 10)
    reply = print_repair.Session(workspace).run('bodies', {'mesh': 'source/part.stl'})
    assert not reply['ok'] and 'is larger than' in reply['error'], reply
    assert calls == []


def test_long_lists_are_clipped_and_the_rest_counted(workspace, monkeypatch):
    support_clearance._write_binary_stl(
        workspace / 'source' / 'three.stl',
        np.concatenate((box(0, 0, 0, 10, 10, 10), box(20, 0, 0, 25, 5, 5), box(40, 0, 0, 42, 2, 2))))
    monkeypatch.setattr(tools, 'MAX_ITEMS', 1)
    result = print_repair.Session(workspace).run('bodies', {'mesh': 'source/three.stl'})['result']
    assert result['count'] == 3
    assert len(result['bodies']) == 1 and result['bodies_not_listed'] == 2
    assert result['bodies'][0]['volume_mm3'] == pytest.approx(1000.0)


def test_a_short_list_carries_no_not_listed_count(workspace):
    result = print_repair.Session(workspace).run('bodies', {'mesh': 'source/part.stl'})['result']
    assert 'bodies_not_listed' not in result


def test_clearance_report_shape(workspace):
    reply = print_repair.Session(workspace).run('clearance_report',
                                                {'mesh': 'source/part.stl', 'first_layer_mm': 0.2})
    assert reply['ok'], reply
    result = reply['result']
    assert set(result) >= {'risky', 'codes', 'first_layer_mm', 'findings', 'regions'}
    assert isinstance(result['risky'], bool) and isinstance(result['codes'], list)
    assert result['first_layer_mm'] == 0.2
    for item in result['findings'] + result['regions']:
        assert not {'footprint', 'fixes', 'material'} & set(item)


def test_the_workspace_must_exist(tmp_path):
    with pytest.raises(tools.ToolError):
        print_repair.Session(tmp_path / 'missing')


def test_tools_never_write(workspace):
    before = {p: p.stat().st_mtime_ns for p in workspace.rglob('*')}
    session = print_repair.Session(workspace)
    for name in sorted(DIAGNOSIS):
        extra = {'region': [20, 0, 30, 8]} if name == 'underside_profile' else {}
        session.run(name, {'mesh': 'source/part.stl', **extra})
    assert {p: p.stat().st_mtime_ns for p in workspace.rglob('*')} == before


def test_the_image_build_context_keeps_the_skill():
    """The image runs the /app copy of the build context, so .dockerignore must not drop the skill."""
    import fnmatch
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    patterns = [line.strip() for line in (root / '.dockerignore').read_text().splitlines()
                if line.strip() and not line.startswith('#') and not line.startswith('!')]
    files = [p.relative_to(root).as_posix() for p in (root / 'print_handy' / 'skills').rglob('*')
             if p.is_file() and '__pycache__' not in p.parts]
    assert any(name.endswith('SKILL.md') for name in files)
    for name in files:
        parts = name.split('/')
        prefixes = ['/'.join(parts[:i]) for i in range(1, len(parts) + 1)]
        for pattern in patterns:
            bare = pattern[3:] if pattern.startswith('**/') else pattern
            hit = [p for p in prefixes if fnmatch.fnmatchcase(p, pattern)
                   or (pattern.startswith('**/') and fnmatch.fnmatchcase(p.rsplit('/', 1)[-1], bare))]
            assert not hit, (name, pattern)


def _cantilever_mesh(*, negative_x=False, z_bottom=20.0, z_top=24.0):
    """L-shaped bracket with a 10 mm horizontal shelf cantilever."""
    if not negative_x:
        wall = box(0, 0, 0, 10, 20, 30)
        shelf_csg = box(9.85, 0, z_bottom, 20, 20, z_top)
    else:
        wall = box(10, 0, 0, 20, 20, 30)
        shelf_csg = box(0, 0, z_bottom, 10.15, 20, z_top)
    return wall, shelf_csg


def test_gusset_45_and_fill_under_lip_refuse_without_writing_when_openscad_missing(workspace, monkeypatch):
    import shutil
    monkeypatch.setattr(shutil, 'which', lambda _name: None)
    src = workspace / 'source' / 'floating.stl'
    support_clearance._write_binary_stl(
        src, np.concatenate((box(0, 0, 0, 10, 10, 10), box(20, 0, 5, 28, 10, 9))))
    before = src.read_bytes()
    before_files = sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob('*'))
    session = print_repair.Session(workspace)

    g = session.run('gusset_45', {
        'mesh': 'source/floating.stl', 'overhang_region': [20, 0, 28, 10], 'wall_x': 20})
    assert g['ok'] is False and 'openscad' in g['error'] and 'nothing was changed' in g['error']

    f = session.run('fill_under_lip', {
        'mesh': 'source/floating.stl', 'region': [20, 0, 28, 10]})
    assert f['ok'] is False and 'openscad' in f['error'] and 'nothing was changed' in f['error']
    assert src.read_bytes() == before
    assert sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob('*')) == before_files


def test_gusset_45_and_fill_under_lip_refuse_bad_inputs(workspace):
    session = print_repair.Session(workspace)
    before_files = sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob('*'))

    bad_wall = session.run('gusset_45', {
        'mesh': 'source/part.stl', 'overhang_region': [0, 0, 10, 10], 'wall_x': 5})
    assert bad_wall['ok'] is False and 'nothing was changed' in bad_wall['error']

    no_lip = session.run('fill_under_lip', {
        'mesh': 'source/part.stl', 'region': [50, 50, 60, 60]})
    assert no_lip['ok'] is False and 'nothing was changed' in no_lip['error']

    open_src = workspace / 'source' / 'open.stl'
    solid = box(0, 0, 0, 10, 10, 10)
    support_clearance._write_binary_stl(open_src, solid[:-1])
    bad_open = session.run('gusset_45', {
        'mesh': 'source/open.stl', 'overhang_region': [10, 0, 20, 10], 'wall_x': 10})
    assert bad_open['ok'] is False and 'nothing was changed' in bad_open['error']
    assert sorted(p.relative_to(workspace).as_posix() for p in workspace.rglob('*') if p != open_src) == before_files


def _needs_openscad():
    import shutil
    return pytest.mark.skipif(not shutil.which('openscad'), reason='openscad not installed')


@_needs_openscad()
def test_gusset_45_eliminates_cantilever_overhang_and_keeps_source(workspace):
    wall, shelf_csg = _cantilever_mesh()
    src = workspace / 'source' / 'bracket.stl'
    tris, err = tools._union_added_solid(wall, shelf_csg)
    assert err is None and tris is not None
    support_clearance._write_binary_stl(src, tris)
    before = src.read_bytes()
    session = print_repair.Session(workspace)
    before_ov = session.run('overhang_scan', {'mesh': 'source/bracket.stl', 'layer_mm': 0.2})
    assert before_ov['ok'] and before_ov['result']['overhang_count'] >= 1

    reply = session.run('gusset_45', {
        'mesh': 'source/bracket.stl',
        'overhang_region': [10, 0, 20, 20],
        'wall_x': 10,
    })
    assert reply['ok'], reply
    result = reply['result']
    assert result['ok'] is True
    assert result['volume_added_mm3'] > 400
    made = workspace / result['new_mesh']
    assert made.is_file() and made.resolve() != src.resolve()
    assert src.read_bytes() == before

    assert session.run('watertight', {'mesh': result['new_mesh']})['result']['watertight'] is True
    assert session.run('bodies', {'mesh': result['new_mesh']})['result']['count'] == 1
    assert session.run('overhang_scan', {'mesh': result['new_mesh'], 'layer_mm': 0.2})['result']['overhang_count'] == 0
    assert tools.UNAVAILABLE_REPAIRS == frozenset()
    assert 'gusset_45' in {item['function']['name'] for item in tools.openai_tools()}


@_needs_openscad()
def test_gusset_45_low_cantilever_and_negative_x(workspace):
    wall, shelf_csg = _cantilever_mesh(negative_x=True, z_bottom=4.0, z_top=8.0)
    src = workspace / 'source' / 'neg_bracket.stl'
    tris, err = tools._union_added_solid(wall, shelf_csg)
    assert err is None and tris is not None
    support_clearance._write_binary_stl(src, tris)
    session = print_repair.Session(workspace)
    reply = session.run('gusset_45', {
        'mesh': 'source/neg_bracket.stl',
        'overhang_region': [0, 0, 10, 20],
        'wall_x': 10,
    })
    assert reply['ok'], reply
    out = workspace / reply['result']['new_mesh']
    out_tris = support_clearance._stl_tris(out)
    assert float(out_tris[:, :, 2].min()) == pytest.approx(0.0, abs=1e-4)
    assert session.run('bodies', {'mesh': reply['result']['new_mesh']})['result']['count'] == 1
    assert session.run('overhang_scan', {'mesh': reply['result']['new_mesh'], 'layer_mm': 0.2})['result']['overhang_count'] == 0


@_needs_openscad()
def test_fill_under_lip_attached_and_floating(workspace):
    wall = box(0, 0, 0, 10, 20, 12)
    lip_csg = box(9.85, 0, 5, 22, 20, 9)
    tris, err = tools._union_added_solid(wall, lip_csg)
    assert err is None and tris is not None
    src = workspace / 'source' / 'lip.stl'
    support_clearance._write_binary_stl(src, tris)
    before = src.read_bytes()
    session = print_repair.Session(workspace)
    reply = session.run('fill_under_lip', {'mesh': 'source/lip.stl', 'region': [10, 0, 22, 20]})
    assert reply['ok'], reply
    result = reply['result']
    assert result['volume_added_mm3'] > 500
    assert src.read_bytes() == before
    assert session.run('watertight', {'mesh': result['new_mesh']})['result']['watertight'] is True
    assert session.run('bodies', {'mesh': result['new_mesh']})['result']['count'] == 1
    assert session.run('overhang_scan', {'mesh': result['new_mesh'], 'layer_mm': 0.2})['result']['overhang_count'] == 0
    assert 'fill_under_lip' in {item['function']['name'] for item in tools.openai_tools()}

    floating = workspace / 'source' / 'floating_lip.stl'
    support_clearance._write_binary_stl(floating, np.concatenate((box(0, 0, 0, 8, 8, 8), box(20, 0, 5, 28, 8, 9))))
    f_reply = session.run('fill_under_lip', {'mesh': 'source/floating_lip.stl', 'region': [20, 0, 28, 8]})
    assert f_reply['ok'], f_reply
    assert session.run('island_scan', {'mesh': f_reply['result']['new_mesh'], 'layer_mm': 0.2})['result']['island_count'] == 0
    assert session.run('overhang_scan', {'mesh': f_reply['result']['new_mesh'], 'layer_mm': 0.2})['result']['overhang_count'] == 0


def test_union_refuses_a_repair_solid_that_does_not_join_the_part(monkeypatch, tmp_path):
    # Watertight is not enough (#2019 review): a repair solid that misses the
    # part unions into a separate body. The union must not add a body, so a
    # disconnected result is refused and an attached one is accepted, also
    # when the source already has a separate solid of its own.
    import shutil
    import subprocess
    part = box(0, 0, 0, 10, 10, 10)
    other = box(40, 0, 0, 50, 10, 10)
    attached = box(0, 0, 0, 20, 10, 10)  # the part grown by the repair: one body
    floating = box(20, 0, 5, 28, 10, 9)  # a repair that never touches the part
    outputs = []

    def fake_openscad(cmd, **kwargs):
        out = cmd[cmd.index('-o') + 1]
        support_clearance._write_binary_stl(out, outputs.pop(0))
        return subprocess.CompletedProcess(cmd, 0, '', '')

    monkeypatch.setattr(shutil, 'which', lambda _name: '/usr/bin/openscad')
    monkeypatch.setattr(subprocess, 'run', fake_openscad)

    outputs.append(np.concatenate((part, floating)))
    merged, err = tools._union_added_solid(part, floating)
    assert merged is None and 'did not connect' in err and 'nothing was changed' in err

    outputs.append(attached)
    merged, err = tools._union_added_solid(part, box(10, 0, 0, 20, 10, 10))
    assert err is None and tools._body_count(merged) == 1

    outputs.append(np.concatenate((attached, other)))  # two bodies in, two out
    merged, err = tools._union_added_solid(np.concatenate((part, other)), box(10, 0, 0, 20, 10, 10))
    assert err is None and tools._body_count(merged) == 2

    outputs.append(np.concatenate((part, other, floating)))  # two in, three out
    merged, err = tools._union_added_solid(np.concatenate((part, other)), floating)
    assert merged is None and 'did not connect' in err


# ---------------------------------------------------------------- reorient (#1777)

def _tris(session, rel):
    from print_handy.core import mesh_repair
    return np.asarray(mesh_repair.load_triangles(session.path(rel)), dtype=float).reshape(-1, 3)


def _single_box(tmp_path, dims=(20, 10, 4)):
    folder = tmp_path / 'job'
    (folder / 'source').mkdir(parents=True)
    support_clearance._write_binary_stl(folder / 'source' / 'plate.stl', box(5, 5, 0, 5 + dims[0], 5 + dims[1], dims[2]))
    return folder


def test_reorient_stands_a_flat_plate_on_its_edge_and_keeps_it_on_the_bed(tmp_path):
    folder = _single_box(tmp_path)
    session = print_repair.Session(folder)
    reply = session.run('reorient', {'mesh': 'source/plate.stl', 'axis': 'x', 'degrees': 90})
    assert reply['ok'], reply
    result = reply['result']
    assert result['new_mesh'] == 'source/plate-reoriented.stl'
    assert result['volume_change_mm3'] == 0.0
    assert result['size_before_mm'] == [20.0, 10.0, 4.0]
    assert result['size_after_mm'] == [20.0, 4.0, 10.0]
    assert result['rotation'] == [1.0, 0.0, 0.0, 0.0, 0.0, -1.0, 0.0, 1.0, 0.0]
    points = _tris(session, result['new_mesh'])
    lo, hi = points.min(axis=0), points.max(axis=0)
    assert lo[2] == pytest.approx(0.0, abs=1e-4)
    assert hi[2] == pytest.approx(10.0, abs=1e-4)
    # The XY center stays where the original's was (15, 10).
    assert (lo[0] + hi[0]) / 2 == pytest.approx(15.0, abs=1e-4)
    assert (lo[1] + hi[1]) / 2 == pytest.approx(10.0, abs=1e-4)
    # Still one closed body of the same volume.
    assert session.run('watertight', {'mesh': result['new_mesh']})['result']['watertight'] is True
    assert session.run('bodies', {'mesh': result['new_mesh']})['result']['count'] == 1


def test_reorient_at_an_angle_tilts_the_model(tmp_path):
    folder = _single_box(tmp_path)
    session = print_repair.Session(folder)
    reply = session.run('reorient', {'mesh': 'source/plate.stl', 'axis': 'y', 'degrees': 45})
    assert reply['ok'], reply
    height = reply['result']['size_after_mm'][2]
    assert height == pytest.approx((20 + 4) / 2 ** 0.5, abs=1e-3)
    assert _tris(session, reply['result']['new_mesh'])[:, 2].min() == pytest.approx(0.0, abs=1e-4)


def test_reorient_never_writes_the_source(tmp_path):
    folder = _single_box(tmp_path)
    src = folder / 'source' / 'plate.stl'
    before = src.read_bytes()
    print_repair.Session(folder).run('reorient', {'mesh': 'source/plate.stl', 'axis': 'z', 'degrees': 90})
    assert src.read_bytes() == before


@pytest.mark.parametrize('z0', [6.0, -2.0])
def test_reorient_sets_a_floating_or_sunk_model_on_the_plate(tmp_path, z0):
    """The copy rests at Z 0 whatever height the source started at."""
    folder = tmp_path / 'job'
    (folder / 'source').mkdir(parents=True)
    support_clearance._write_binary_stl(folder / 'source' / 'plate.stl', box(5, 5, z0, 25, 15, z0 + 4))
    session = print_repair.Session(folder)
    reply = session.run('reorient', {'mesh': 'source/plate.stl', 'axis': 'x', 'degrees': 90})
    assert reply['ok'] is True
    points = _tris(session, reply['result']['new_mesh'])
    assert points[:, 2].min() == pytest.approx(0.0, abs=1e-6)
    assert points[:, 2].max() == pytest.approx(10.0, abs=1e-6)


@pytest.mark.parametrize('arguments', [
    {'mesh': 'source/plate.stl', 'axis': 'x', 'degrees': float('nan')},
    {'mesh': 'source/plate.stl', 'axis': 'x', 'degrees': float('inf')},
    '{"mesh": "source/plate.stl", "axis": "x", "degrees": NaN}',
])
def test_reorient_refuses_an_angle_that_is_not_a_finite_number(tmp_path, arguments):
    folder = _single_box(tmp_path)
    reply = print_repair.Session(folder).run('reorient', arguments)
    assert reply == {'ok': False, 'error': 'reorient: degrees must be a finite number'}
    assert sorted(p.name for p in (folder / 'source').iterdir()) == ['plate.stl']


def test_an_unbounded_number_is_refused_when_it_is_not_finite(workspace):
    reply = print_repair.Session(workspace).run('underside_profile', {
        'mesh': 'source/part.stl', 'region': [0, 0, float('nan'), 10]})
    assert reply == {'ok': False, 'error': 'underside_profile: region must be a finite number'}


def test_a_full_turn_is_no_change_and_leaves_no_copy(tmp_path):
    folder = _single_box(tmp_path)
    reply = print_repair.Session(folder).run('reorient', {'mesh': 'source/plate.stl', 'axis': 'x',
                                                          'degrees': 360})
    assert reply['ok'] is False
    assert 'did not change the mesh' in reply['error']
    assert sorted(p.name for p in (folder / 'source').iterdir()) == ['plate.stl']


@pytest.mark.parametrize('axis', ['x', 'y', 'z'])
@pytest.mark.parametrize('degrees', [0, 360, -360])
def test_a_turn_that_ends_where_it_started_off_the_plate_is_no_change(tmp_path, axis, degrees):
    """The identity turn of a floating model is refused too, not dropped to the plate as a new copy."""
    folder = tmp_path / 'job'
    (folder / 'source').mkdir(parents=True)
    support_clearance._write_binary_stl(folder / 'source' / 'plate.stl', box(5, 5, 3, 25, 15, 7))
    reply = print_repair.Session(folder).run('reorient', {'mesh': 'source/plate.stl', 'axis': axis,
                                                          'degrees': degrees})
    assert reply['ok'] is False, reply
    assert 'did not change the mesh' in reply['error']
    assert sorted(p.name for p in (folder / 'source').iterdir()) == ['plate.stl']


@pytest.mark.parametrize('arguments,message', [
    ({'axis': 'w', 'degrees': 90}, 'axis must be one of x, y, z'),
    ({'axis': 'x', 'degrees': 400}, 'degrees must be at most 360'),
    ({'axis': 'x'}, 'degrees'),
])
def test_reorient_refuses_bad_arguments(tmp_path, arguments, message):
    folder = _single_box(tmp_path)
    reply = print_repair.Session(folder).run('reorient', {'mesh': 'source/plate.stl', **arguments})
    assert reply['ok'] is False and message in reply['error']


def test_nonmanifold_edges_counts_an_edge_shared_by_three_faces(tmp_path):
    """A closed box has none; a fin on one bottom edge makes that edge non-manifold."""
    (tmp_path / 'source').mkdir()
    closed = box(0, 0, 0, 10, 10, 10)
    fin = np.array([[[0, 0, 0], [10, 0, 0], [5, -5, 5]]], dtype=float)
    support_clearance._write_binary_stl(tmp_path / 'source' / 'closed.stl', closed)
    support_clearance._write_binary_stl(tmp_path / 'source' / 'fin.stl', np.concatenate((closed, fin)))
    session = tools.Session(tmp_path)
    assert session.run('nonmanifold_edges', {'mesh': 'source/closed.stl'}) == {
        'ok': True, 'result': {'non_manifold_edges': 0, 'non_manifold_edge_midpoints': []}}
    fins = session.run('nonmanifold_edges', {'mesh': 'source/fin.stl'})
    assert fins['ok'] is True
    assert fins['result']['non_manifold_edges'] == 1
    assert fins['result']['non_manifold_edge_midpoints'] == [[5.0, 0.0, 0.0]]
