"""A chat edit that measures the model does it off the event loop, with the same answers.

Rotate, lay flat, a design edit and an AI fix each read the whole mesh. On the loop that froze
the chat for seconds, near a minute on a large curved model. What is pinned: which thread reads and measures, how often the edited
file is read, the words of each refusal, that Stop waits for the thread and changes nothing, and
that lay flat never sorts whole rows or walks compact storage under the interpreter lock.
"""
import asyncio
import json
import struct
import threading
from pathlib import Path

import numpy as np
import pytest

from print_handy.core import ai_fix, design, edit_plan, geometry_layout, orca_adapter, support_clearance
from print_handy.core.compact_geometry import CompactTriangles, IndexedTriangles
from tests.handler_namespace import plugin
from tests.test_ai_fix_chat_978 import fix_env  # noqa: F401
from tests.test_edit_dispatch import GEOMETRY, _box_stl, _event, edit_env, geometry_env  # noqa: F401
from .test_ai_fix_intake_978 import _ai_on, _coverage_sequence, _run_v12_ai_fallback, _v12
from .test_intake_support_precheck import env  # noqa: F401

CHANGE = 'strengthen the infill pattern'  # the faked AI lane routes it to a design edit


@pytest.fixture
def work(monkeypatch):
    """(function, file, thread) of every mesh read or whole-mesh measurement."""
    seen = []

    def watch(module, name):
        real = getattr(module, name)

        def call(first, *args, **kwargs):
            seen.append((name, Path(first).name if isinstance(first, (str, Path)) else None,
                         threading.get_ident()))
            return real(first, *args, **kwargs)
        monkeypatch.setattr(module, name, call)
    for module, name in ((orca_adapter, 'source_triangles'), (orca_adapter, 'read_stl_triangles'),
                         (geometry_layout, 'describe_triangles'), (edit_plan, 'finite_triangles'),
                         (edit_plan, 'mesh_envelope'), (edit_plan, 'lay_flat_rotation')):
        watch(module, name)
    orca_adapter._TRIANGLE_CACHE.clear()
    return seen


def _names_off_loop(work):
    """The recorded functions, none of them on this thread (asyncio.run uses the test's own)."""
    on_loop = [entry[:2] for entry in work if entry[2] == threading.get_ident()]
    assert not on_loop, f'on the event loop: {on_loop}'
    return {entry[0] for entry in work}


def _box_source(chat):
    return _box_stl(Path(json.loads(chat.job_path.read_text())['downloaded_file']))


@pytest.mark.parametrize('text,measure,question', [
    ('rotate it 30 degrees around z', 'mesh_envelope', 'rotate 30° around the Z axis'),
    ('lay it flat', 'lay_flat_rotation', 'lay the model flat on its largest face'),
])
def test_a_rotation_or_lay_flat_measures_the_model_off_the_loop(edit_env, work, text, measure, question):  # noqa: F811
    source = _box_source(edit_env)
    asyncio.run(plugin.edit_dispatch(_event(text), edit_env.gateway))
    assert {'source_triangles', measure} <= _names_off_loop(work)
    assert question in edit_env.confirms[0][0]
    direct = edit_plan.enrich_plan(edit_plan.resolve_request(text)[1], {
        'audit': {'size_x': 40, 'size_y': 20, 'size_z': 10}, 'orientation': {}, 'scale': 1.0}, source)
    assert edit_env.probes[0][1] == direct


def test_a_design_edit_measures_both_models_off_the_loop_and_reads_the_result_once(geometry_env, work):  # noqa: F811
    geometry_env.answers = ['Cancel']
    # The faked design turn measures its own result on the loop; only this route's work counts here.
    turn = design.DesignEngine.run_turn

    async def quiet_turn(self, session, instruction):
        before = len(work)
        result = await turn(self, session, instruction)
        del work[before:]
        return result
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(design.DesignEngine, 'run_turn', quiet_turn)
        asyncio.run(plugin.edit_dispatch(_event(CHANGE), geometry_env.gateway))
    assert {'source_triangles', 'describe_triangles', 'finite_triangles'} <= _names_off_loop(work)
    assert [name for name, file, _thread in work if file == 'turn-1.stl'] == ['read_stl_triangles']
    note = next(text for text in geometry_env.adapter.sent if 'Geometry check' in (text or ''))
    assert 'size 40 x 20 x 10 mm → 40 x 20 x 15 mm, volume 8,000 → 12,000 mm³.' in note


NO_VOLUME = 'the rendered file has no solid volume (empty or non-watertight mesh), so there is nothing to print'


@pytest.mark.parametrize('spoil,words', [
    ('flat', NO_VOLUME), ('infinite', NO_VOLUME),
    ('not finite', 'the edited mesh has non-finite coordinates, so there is nothing safe to print'),
])
def test_an_unusable_edited_mesh_is_refused_in_the_same_words(geometry_env, monkeypatch, spoil, words):  # noqa: F811
    turn = design.DesignEngine.run_turn

    async def spoiled_turn(self, session, instruction):
        result = await turn(self, session, instruction)
        stl = _box_stl(result['stl_path'], 0.0 if spoil == 'flat' else 10.0)
        if spoil == 'infinite':  # the first corner's x, after the 84-byte header and the facet normal
            data = bytearray(stl.read_bytes())
            data[96:100] = struct.pack('<f', float('inf'))
            stl.write_bytes(data)
        return result
    monkeypatch.setattr(design.DesignEngine, 'run_turn', spoiled_turn)
    if spoil == 'not finite':  # the volume check answers first for such a file, so this one is faked
        monkeypatch.setattr(edit_plan, 'finite_triangles', lambda triangles: False)
    result = asyncio.run(plugin.edit_dispatch(_event(CHANGE), geometry_env.gateway))
    assert result == {'action': 'skip', 'reason': 'geometry edit failed'}
    assert words in geometry_env.adapter.sent[-1]
    assert not geometry_env.confirms and not plugin._DESIGN_BUSY


def test_a_model_without_faces_is_refused_in_the_same_words(edit_env):  # noqa: F811
    _box_source(edit_env).write_bytes(b'\0' * 84)
    result = asyncio.run(plugin.edit_dispatch(_event('lay it flat'), edit_env.gateway))
    assert result == {'action': 'skip', 'reason': 'edit refused'}
    assert edit_env.adapter.sent == [
        'I cannot make that edit: the model has no faces to lay flat Nothing was changed.']


def test_a_chat_fix_with_a_lay_flat_measures_off_the_loop(fix_env, work, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ai_fix, 'mesh_report', lambda path: {})
    monkeypatch.setattr(ai_fix, 'propose_fix', lambda *args, **kwargs: ai_fix.FixProposal(
        plans=[{'kind': 'lay_flat'}], summary='lay it flat'))
    fix_env.answers = ['Cancel']
    asyncio.run(plugin.edit_dispatch(_event('fix this'), fix_env.gateway))
    assert {'source_triangles', 'lay_flat_rotation'} <= _names_off_loop(work)
    assert 'lay the model flat on its largest face' in fix_env.confirms[0][0]


def test_an_intake_fix_with_a_lay_flat_measures_off_the_loop(env, work, monkeypatch):  # noqa: F811
    _v12(monkeypatch)
    _coverage_sequence(monkeypatch)
    monkeypatch.setattr(support_clearance, 'rotated_report', lambda source, matrix, **_kw: {
        'version': 1, 'risky': False, 'findings': [], 'objects': [], 'limitations': [], 'regions': []})
    _ai_on(monkeypatch, ai_fix.FixProposal(plans=[{'kind': 'lay_flat'}], summary='lay it flat'))
    work.clear()
    _adapter, _result, receipt = _run_v12_ai_fallback(env, monkeypatch, ai_fix.FIX_LABEL, ai_fix.APPLY_LABEL)
    turns = [thread for name, _file, thread in work if name == 'lay_flat_rotation']
    assert turns and threading.get_ident() not in turns
    assert receipt['status'] == 'STARTED'


def _stopped_while(monkeypatch, module, name, flow):
    """Cancel ``flow`` while ``module.name`` runs; returns after the flow ended."""
    entered, release = threading.Event(), threading.Event()
    real = getattr(module, name)

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(30)
        return real(*args, **kwargs)
    monkeypatch.setattr(module, name, held)

    async def scenario():
        task = asyncio.ensure_future(flow())
        try:
            assert await asyncio.to_thread(entered.wait, 30)
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            assert not task.done(), 'Stop did not wait for the measurement'
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())


def test_a_stop_while_a_rotation_is_measured_changes_nothing(edit_env, monkeypatch):  # noqa: F811
    _box_source(edit_env)
    before = edit_env.job_path.read_bytes()
    _stopped_while(monkeypatch, edit_plan, 'mesh_envelope',
                   lambda: plugin.edit_dispatch(_event('rotate it 30 degrees around z'), edit_env.gateway))
    assert edit_env.job_path.read_bytes() == before
    assert not edit_env.confirms and not edit_env.adapter.sent and not edit_env.reentered


@pytest.mark.parametrize('module,name', [(orca_adapter, 'source_triangles'), (edit_plan, 'finite_triangles')],
                         ids=['before-the-turn', 'after-the-turn'])
def test_a_stop_during_a_design_measurement_releases_the_claim(geometry_env, monkeypatch, module, name):  # noqa: F811
    before = geometry_env.job_path.read_bytes()
    _stopped_while(monkeypatch, module, name,
                   lambda: plugin.edit_dispatch(_event(CHANGE), geometry_env.gateway))
    assert not plugin._DESIGN_BUSY and not geometry_env.confirms and not geometry_env.reentered
    assert geometry_env.job_path.read_bytes() == before


def _tilted_boxes():
    """Two welded boxes, tilted, with a repeated and a zero-area face and negative zeros."""
    turn = edit_plan.mat_mul(edit_plan.rotation_matrix('z', 23), edit_plan.rotation_matrix('x', 37))
    rows = []
    for size, shift in (((20, 10, 40), 0.0), ((6, 6, 6), 50.0)):
        v = [(x + shift, y, z) for x in (0, size[0]) for y in (0, size[1]) for z in (0, size[2])]
        rows += [[edit_plan.apply_matrix(turn, v[i]) for i in face] for face in (
            (0, 2, 3), (0, 3, 1), (4, 5, 7), (4, 7, 6), (0, 1, 5), (0, 5, 4),
            (2, 6, 7), (2, 7, 3), (0, 4, 6), (0, 6, 2), (1, 3, 7), (1, 7, 5))]
    rows += [rows[0], [rows[1][0]] * 3]
    return [[tuple(-0.0 if c == 0 else c for c in point) for point in row] for row in rows]


@pytest.mark.parametrize('storage', [CompactTriangles, IndexedTriangles.from_triangles],
                         ids=['stl', '3mf'])
def test_lay_flat_reads_compact_storage_whole_and_never_sorts_rows_under_the_lock(monkeypatch, storage):
    rows = _tilted_boxes()
    mesh = storage(rows)
    expected = edit_plan._lay_flat_rotation_reference(rows)
    real = np.unique

    def unique(values, *args, **kwargs):
        assert kwargs.get('axis') is None, 'np.unique over rows holds the interpreter lock for its whole sort'
        return real(values, *args, **kwargs)

    def one_by_one(self, *args):
        raise AssertionError('the mesh was walked one Python triangle at a time')
    monkeypatch.setattr(np, 'unique', unique)
    for name in ('__iter__', '__getitem__'):
        monkeypatch.setattr(type(mesh), name, one_by_one, raising=False)
    assert edit_plan.lay_flat_rotation(mesh) == expected
