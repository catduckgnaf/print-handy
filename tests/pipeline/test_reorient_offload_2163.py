"""Reorient pipeline branch awaits lay_flat_for_source off the event loop (#2163)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from print_handy.core import edit_plan, prepared_intake, support_clearance
from print_handy.jobs import sources as jobs_sources
from tests.pipeline.test_intake_support_precheck import V12_FIXTURE, _copy, env, run_flow  # noqa: F401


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
