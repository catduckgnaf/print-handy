"""Per-job build geometry must reach multi-plate merge and export."""
import json
from types import SimpleNamespace

from print_handy.core import plate_merge, source_colors
from print_handy.jobs import slice as jobs_slice
from tests.core.test_slice_refusal_sites import _base_state, _single_color_job
from tests.pipeline.test_selected_plates_slice import _build_two_plate_fixture


def test_multi_plate_uses_bound_printer_geometry_when_state_has_none(tmp_path, monkeypatch):
    adapter = SimpleNamespace(tool_based=False)
    job = {'printer_id': 'target', 'plate_mode': 'merge'}
    state = {'filament_slots': {'1': {'material': 'PLA'}}}
    manifest = {'parts': [{'key': '1:2', 'object_id': '1'}]}
    calls = {}
    monkeypatch.setattr(jobs_slice, '_job_adapter', lambda job: adapter)
    monkeypatch.setattr(jobs_slice, '_job_printer_id', lambda job: 'target')
    monkeypatch.setattr(jobs_slice, '_resolved_printer_geometry', lambda adapter, printer_id: {
        'bed_mm': [180.0, 220.0, 240.0],
    })
    monkeypatch.setattr(jobs_slice, 'plate_manifest', lambda src: {'plates': [{'id': 1, 'object_ids': [1]}]})
    monkeypatch.setattr(jobs_slice, '_per_part_view', lambda *args: {})
    monkeypatch.setattr(jobs_slice, '_part_slots', lambda *args: {'1:2': 1})
    monkeypatch.setattr(jobs_slice, '_job_fit', lambda *args: (None, None, None))
    monkeypatch.setattr(jobs_slice, '_merge_edge', lambda brim, geometry=None: 2)
    monkeypatch.setattr(jobs_slice, 'position_limit', lambda adapter: 4)

    def plan(src, manifest, plates, slots, st, **kwargs):
        calls['plan'] = st
        assert st['bed_mm'] == [180.0, 220.0]
        assert st['max_print_height_mm'] == 240.0
        return {'mode': 'merge'}

    def export(job, path, src, manifest, decisions, view, verdict, st, brim, work):
        calls['export'] = st
        return 'slice.gcode'

    monkeypatch.setattr(plate_merge, 'plan', plan)
    monkeypatch.setattr(jobs_slice, '_slice_merged', export)
    result = jobs_slice.slice_multi_plate(job, tmp_path / 'JOB.json', tmp_path / 'model.3mf',
                                         manifest, {'mode': 'per_part'}, state, None)
    assert result == 'slice.gcode'
    assert calls['plan'] is calls['export']
    assert 'bed_mm' not in state  # don't mutate the printer-state snapshot


def test_real_merge_planner_accepts_state_without_geometry(tmp_path, monkeypatch):
    src = tmp_path / 'two_plate.3mf'
    _build_two_plate_fixture(src)
    state = _base_state()
    state.pop('bed_mm', None)
    state.pop('max_print_height_mm', None)
    manifest = source_colors.inventory(src)
    jp = _single_color_job(tmp_path, src, state)
    job = json.loads(jp.read_text())
    job['audit'] = {'plates': 2}
    job['selected_plates'] = ['1']
    decisions = {'schema': 'part_slots_v1', 'mode': 'per_part',
                 'source_sha256': manifest['source_sha256'], 'choices': {
                     'part:1:2': {'slot': 1, 'color': 'white', 'material': 'PLA', 'spoolman_id': 10},
                     'part:3:4': {'slot': 3, 'color': 'black', 'material': 'PLA', 'spoolman_id': 13}}}
    monkeypatch.setattr(jobs_slice, '_slice_merged', lambda *args: 'planned.gcode')
    assert jobs_slice.slice_multi_plate(job, jp, src, manifest, decisions, state, None) == 'planned.gcode'
