"""Lay-flat reorientation offload and vectorized search equivalence (#2163)."""
from __future__ import annotations

import asyncio
import json
import math
import subprocess
import sys
import time
from pathlib import Path

import pytest

from print_handy.core import edit_plan, heavy_worker, owned_worker, prepared_intake, support_clearance
from print_handy.intake import worker as intake_worker
from print_handy.jobs import sources as jobs_sources
from tests.corpus.large_painted import make_model
from tests.pipeline.test_intake_support_precheck import V12_FIXTURE, _copy, env, run_flow  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def _box_tris(dims=(20, 10, 40), *, inside_out=False):
    vx, vy, vz = dims
    v = [(x, y, z) for x in (0, vx) for y in (0, vy) for z in (0, vz)]
    faces = [
        (0, 2, 3), (0, 3, 1), (4, 5, 7), (4, 7, 6),
        (0, 1, 5), (0, 5, 4), (2, 6, 7), (2, 7, 3),
        (0, 4, 6), (0, 6, 2), (1, 3, 7), (1, 7, 5),
    ]
    if inside_out:
        faces = [(a, c, b) for a, b, c in faces]
    return [[v[a], v[b], v[c]] for a, b, c in faces]


def test_lay_flat_is_an_offloaded_step():
    entry = ('edit_plan', 'lay_flat_for_source')
    assert entry in heavy_worker.ALLOWED
    assert entry in intake_worker._OFFLOAD
    assert entry not in intake_worker._SLICER_STEPS
    assert intake_worker._STEP_LABELS['lay_flat_for_source'] == 'the reorientation'


def test_heavy_sends_lay_flat_to_the_worker_not_a_thread(tmp_path, monkeypatch):
    seen = {}

    async def fake_run(argv, payload, **kwargs):
        seen['request'], seen['lane'] = json.loads(payload), kwargs['lane']
        return ('\n' + json.dumps({'ok': True, 'path': False, 'result': None})).encode(), b''

    async def no_thread(*args, **kwargs):
        raise AssertionError('lay_flat_for_source must not run in a thread')

    monkeypatch.setattr(intake_worker.owned_worker, 'run', fake_run)
    monkeypatch.setattr(intake_worker.owned_worker, 'in_thread', no_thread)
    model_path = tmp_path / 'sample.3mf'
    result = asyncio.run(intake_worker._heavy(edit_plan.lay_flat_for_source, model_path))
    assert result is None
    assert seen['request']['module'] == 'edit_plan'
    assert seen['request']['func'] == 'lay_flat_for_source'
    assert seen['request']['args'] == [str(model_path)]
    assert seen['lane'] is owned_worker.GENERAL


def test_reorient_branch_awaits_lay_flat_off_the_loop(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(V12_FIXTURE, dest))
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st: 1)

    on_side = edit_plan.rotation_matrix('x', 90)
    calls = []
    orig_heavy = prepared_intake._heavy

    async def record_heavy(func, *args, **kwargs):
        if func is edit_plan.lay_flat_for_source:
            calls.append((func, args))
            tris = [tuple(map(tuple, tri)) for p in support_clearance.leaves(str(args[0])) for tri in p['tris']]
            return [list(on_side), list(edit_plan.mesh_envelope(on_side, tris))]
        return await orig_heavy(func, *args, **kwargs)

    def fail_inline(_tris):
        raise AssertionError('lay_flat_rotation must not run inline on the event loop')

    monkeypatch.setattr(prepared_intake, '_heavy', record_heavy)
    monkeypatch.setattr(edit_plan, 'lay_flat_rotation', fail_inline)
    adapter, _result, receipt = run_flow(env, [2, 0, 4, 7])
    assert any('Reoriented' in m for m in adapter.sent)
    assert len(calls) == 1
    assert calls[0][0] is edit_plan.lay_flat_for_source
    job = json.loads(Path(receipt['job_json']).read_text())
    assert (job.get('orientation') or {}).get('rotation') == pytest.approx(on_side)


def test_fast_lay_flat_matches_reference_across_meshes(tmp_path):
    small_path = tmp_path / 'small.3mf'
    make_model.build(small_path, 'small')
    small_tris = [tuple(map(tuple, tri)) for p in support_clearance.leaves(str(small_path)) for tri in p['tris']]

    rot_a = edit_plan.rotation_matrix('x', 37)
    rot_b = edit_plan.rotation_matrix('z', 23)
    combined = edit_plan.mat_mul(rot_b, rot_a)
    rotated_box = [
        [tuple(c + 0.123456789 for c in edit_plan.apply_matrix(combined, p)) for p in tri]
        for tri in _box_tris((20, 10, 40))
    ]
    # Also include a non-round rotated mesh with non-trivial angle via sin/cos.
    c, s = math.cos(0.41), math.sin(0.41)
    tilt = [1.0, 0.0, 0.0, 0.0, c, -s, 0.0, s, c]
    tilted_box = [[edit_plan.apply_matrix(tilt, p) for p in tri] for tri in _box_tris((17, 11, 29))]

    meshes = [
        small_tris,
        _box_tris((20, 10, 40)),
        _box_tris((20, 10, 40), inside_out=True),
        rotated_box,
        tilted_box,
    ]
    for tris in meshes:
        got = edit_plan.lay_flat_rotation(tris)
        expected = edit_plan._lay_flat_rotation_reference(tris)
        assert got == expected

    assert edit_plan.lay_flat_rotation([]) is None
    assert edit_plan._lay_flat_rotation_reference([]) is None


@pytest.mark.slow
def test_full_gate_model_lay_flat_finishes_within_budget(tmp_path):
    full_path = tmp_path / 'full.3mf'
    make_model.build(full_path, 'full')
    start = time.perf_counter()
    result = edit_plan.lay_flat_for_source(full_path)
    elapsed = time.perf_counter() - start
    assert result is not None
    matrix, dims = result
    assert len(matrix) == 9
    assert len(dims) == 3
    assert elapsed < 60.0


def test_worker_answers_exactly_what_in_process_lay_flat_does(tmp_path):
    small_path = tmp_path / 'small.3mf'
    make_model.build(small_path, 'small')
    expected = edit_plan.lay_flat_for_source(small_path)
    assert expected is not None
    payload = json.dumps({'module': 'edit_plan', 'func': 'lay_flat_for_source',
                          'args': [str(small_path)], 'kwargs': {}})
    done = subprocess.run(
        [sys.executable, '-m', 'print_handy.core.heavy_worker'],
        input=payload.encode(),
        capture_output=True,
        cwd=ROOT,
        timeout=120,
        check=True,
    )
    reply = json.loads(done.stdout.decode().rstrip().rsplit('\n', 1)[-1])
    assert reply['ok'] and not reply['path']
    assert reply['result'] == [expected[0], list(expected[1])]
