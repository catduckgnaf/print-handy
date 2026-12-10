"""#2035: a stale or foreign split approval is refused before any export, slice or publication.

Runs the production ``slice_job`` boundary on a synthetic seven-part source; Orca and the exporter
are replaced by recorders so a refusal is proven to happen before either runs. No transport is used.
"""
import json
from types import SimpleNamespace

import pytest

from print_handy.core import color_geometry, model_job, orca_adapter, printer_geometry, source_colors, split_fit
from print_handy.core.slice_refusal import SliceRefusal
from print_handy.jobs import filament as jobs_filament
from print_handy.jobs import slice as jobs_slice
from tests.pipeline.test_coffee_clip_u1_split_journey import _bind_test_plan
from tests.pipeline.test_generic_runtime import use_model
from tests.pipeline.test_plate_merge import STATE, _source

GEOMETRY = {'printer_id': 'snapmaker-u1', 'model': 'snapmaker.u1', 'bed_mm': [270.0, 270.0, 270.0],
            'single_copy_edge_mm': 1.0, 'merge_edge_margin_mm': 1.0, 'exclusions_mm': []}
ADAPTER = SimpleNamespace(key='snapmaker.u1')


def _bound():
    plan = {'plates': [['1:1'], ['2:1']], 'scale': 1.0, 'yaw_by_object': {}}
    decisions = {'mode': 'single_color', 'source_sha256': 's', 'selection': {'slot': 2}}
    plan['binding'] = printer_geometry.build_split_plan_binding(plan, GEOMETRY, 's', ['1:1', '2:1'], decisions)
    return plan, plan['binding']['color_decisions_sha256']


def _verify(plan, decision_sha, approval):
    printer_geometry.verify_split_plan_binding(
        plan, printer_id='snapmaker-u1', adapter=ADAPTER, geometry=GEOMETRY, source_sha256='s',
        expected_parts={'1:1', '2:1'}, slot=2, decision_sha=decision_sha, slice_approval=approval)


@pytest.mark.parametrize('approval', [
    {'printer_id': 'other-u1'},
    {'plates': [['1:1', '2:1']]},
    {'plates': [['2:1'], ['1:1']]},
    {'scale': 0.8},
])
def test_a_stale_approval_for_another_layout_is_refused(approval):
    plan, sha = _bound()
    with pytest.raises(SliceRefusal):
        _verify(plan, sha, approval)


def test_a_matching_approval_and_an_absent_approval_both_still_need_the_binding():
    plan, sha = _bound()
    _verify(plan, sha, {'printer_id': 'snapmaker-u1', 'plates': plan['plates'], 'scale': 1.0})
    _verify(plan, sha, None)
    # An approval alone never stands in for the binding: a plan without one is refused.
    unbound = {k: v for k, v in plan.items() if k != 'binding'}
    for approval in (None, {'printer_id': 'snapmaker-u1', 'plates': plan['plates'], 'scale': 1.0}, {}):
        with pytest.raises(SliceRefusal, match='binding'):
            _verify(unbound, sha, approval)


def test_an_edited_plan_is_refused_even_with_a_matching_approval():
    plan, sha = _bound()
    plan['yaw_by_object'] = {'1': 45.0}
    with pytest.raises(SliceRefusal, match='digest'):
        _verify(plan, sha, {'printer_id': 'snapmaker-u1', 'plates': plan['plates'], 'scale': 1.0})


@pytest.mark.parametrize('approval', [{'printer_id': 'other-u1'}, {'plates': [['1', '2', '3', '4', '5', '6', '7']]}, {'scale': 0.7}])
def test_slice_job_refuses_a_stale_approval_before_export_slice_or_publication(tmp_path, monkeypatch, approval):
    from print_handy import settings

    source = tmp_path / 'parts.3mf'
    _source(source, {str(i): (100, 100, 12) for i in range(1, 8)}, [[str(i) for i in range(1, 8)]])
    manifest = source_colors.inventory(source)
    plan = split_fit.split_plan_100(source, bed=(270, 270, 270))
    state = json.loads(STATE.read_text())
    selection = jobs_filament.resolve_filament_selection(state, dict(state['filament_slots']['3'], slot=3))
    decisions = {'schema': 'part_slots_v1', 'mode': 'single_color',
                 'source_sha256': manifest['source_sha256'], 'selection': selection}
    use_model(monkeypatch, 'snapmaker.u1')
    config = tmp_path / 'roster.yaml'
    config.write_text('printers:\n  - id: snapmaker-u1\n    model: snapmaker.u1\n    moonraker_url: http://second.test:7125\n')
    monkeypatch.setattr(settings, '_override', settings.load(local=config, user=False, environ={}))
    _bind_test_plan(plan, manifest, decisions, {'printer_id': 'snapmaker-u1'})
    job_path = tmp_path / 'JOB.json'
    job_path.write_text(json.dumps({'printer_id': 'snapmaker-u1', 'printer_model': 'snapmaker.u1',
        'downloaded_file': str(source), 'audit': {'plates': 1}, 'color_decisions': decisions,
        'full_size_split_plan': plan, 'slice_approval': {'stage': 'slice', **approval}}))
    monkeypatch.setattr(model_job.printer_state, 'load', lambda *a, **k: state)
    monkeypatch.setattr(model_job.printer_state, 'check',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError('contacted the printer')))
    calls = []
    monkeypatch.setattr(color_geometry, 'export_single_color_plate', lambda *a, **k: calls.append('export'))
    monkeypatch.setattr(orca_adapter, 'slice_model', lambda *a, **k: calls.append('slice'))
    with pytest.raises(SliceRefusal):
        jobs_slice.slice_job(job_path)
    assert not calls
    saved = json.loads(job_path.read_text())
    assert not saved.get('derived_plates') and not saved.get('gcode') and not saved.get('gcode_verified')
    assert not list(tmp_path.glob('**/*.gcode'))
