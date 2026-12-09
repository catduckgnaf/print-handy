"""Offline journey checkpoint for a Printables split on the Snapmaker U1.

The seven-part source is synthetic and generated in tmp_path. This carries an
approved 100% split into the production slice_job boundary; only Orca itself
and post-slice hardware checks are stubbed. No printer transport is used.
"""
import json
from pathlib import Path

import pytest

from print_handy.core import model_job, source_colors, split_fit
from print_handy.core import orca_adapter
from print_handy.jobs import filament as jobs_filament
from print_handy.jobs import slice as jobs_slice
from tests.pipeline.test_generic_runtime import use_model
from tests.pipeline.test_plate_merge import STATE, _source


def _bind_test_plan(plan, manifest, decisions, job):
    from print_handy.core.printer_geometry import build_split_plan_binding, resolve_printer_geometry
    printer_id = jobs_slice._job_printer_id(job)
    adapter = jobs_slice._job_adapter(job)
    geometry = resolve_printer_geometry(printer_id, adapter)
    plan['binding'] = build_split_plan_binding(
        plan, geometry, manifest['source_sha256'], [p['key'] for p in manifest['parts']], decisions)


@pytest.mark.parametrize('mutation', ['removed', 'changed_geometry', 'changed_transform'])
def test_split_binding_mismatch_refuses_before_export(tmp_path, monkeypatch, mutation):
    from print_handy import settings
    from print_handy.core import color_geometry
    from print_handy.core.slice_refusal import SliceRefusal

    source = tmp_path / 'parts.3mf'
    _source(source, {str(i): (100, 100, 12) for i in range(1, 8)},
            [[str(i) for i in range(1, 8)]])
    manifest = source_colors.inventory(source)
    plan = split_fit.split_plan_100(source, bed=(270, 270, 270))
    state = json.loads(STATE.read_text())
    selection = jobs_filament.resolve_filament_selection(
        state, dict(state['filament_slots']['3'], slot=3))
    decisions = {'schema': 'part_slots_v1', 'mode': 'single_color',
                 'source_sha256': manifest['source_sha256'], 'selection': selection}
    use_model(monkeypatch, 'snapmaker.u1')
    config = tmp_path / 'roster.yaml'
    config.write_text('printers:\n  - id: snapmaker-u1\n    model: snapmaker.u1\n    moonraker_url: http://second.test:7125\n')
    monkeypatch.setattr(settings, '_override', settings.load(local=config, user=False, environ={}))
    _bind_test_plan(plan, manifest, decisions, {'printer_id': 'snapmaker-u1'})
    if mutation == 'removed':
        plan.pop('binding')
    elif mutation == 'changed_geometry':
        plan['binding']['geometry']['bed_mm'][0] -= 1
    else:
        plan['yaw_by_object'] = {'1': 45}
    job_path = tmp_path / 'JOB.json'
    job_path.write_text(json.dumps({'printer_id': 'snapmaker-u1', 'printer_model': 'snapmaker.u1',
        'downloaded_file': str(source), 'audit': {'plates': 1},
        'color_decisions': decisions, 'full_size_split_plan': plan}))
    monkeypatch.setattr(model_job.printer_state, 'load', lambda *a, **k: state)
    calls = []
    monkeypatch.setattr(color_geometry, 'export_single_color_plate', lambda *a, **k: calls.append('export'))
    monkeypatch.setattr(orca_adapter, 'slice_model', lambda *a, **k: calls.append('slice'))
    with pytest.raises(SliceRefusal):
        jobs_slice.slice_job(job_path)
    assert not calls
    saved = json.loads(job_path.read_text())
    assert not saved.get('derived_plates') and not saved.get('gcode_verified')


def test_secondary_u1_filament_validation_uses_u1_not_default_ifs(tmp_path, monkeypatch):
    from print_handy import settings
    from print_handy.core.slice_refusal import SliceRefusal

    source = tmp_path / 'parts.3mf'
    _source(source, {str(i): (100, 100, 12) for i in range(1, 8)},
            [[str(i) for i in range(1, 8)]])
    manifest = source_colors.inventory(source)
    plan = split_fit.split_plan_100(source, bed=(270, 270, 270))
    state = {'filament_slots': {'4': {'color': 'white', 'material': 'PLA'}}}
    decisions = {'schema': 'part_slots_v1', 'mode': 'single_color',
                 'source_sha256': manifest['source_sha256'],
                 'selection': {'slot': 4, 'color': 'white', 'material': 'PLA', 'spoolman_id': None}}
    config = tmp_path / 'roster.yaml'
    config.write_text('printers:\n  - id: flashforge-ad5x\n    model: flashforge.ad5x\n    moonraker_url: http://first.test:7125\n  - id: snapmaker-u1\n    model: snapmaker.u1\n    moonraker_url: http://second.test:7125\n')
    monkeypatch.setattr(settings, '_override', settings.load(local=config, user=False, environ={}))
    use_model(monkeypatch, 'flashforge.ad5x')
    _bind_test_plan(plan, manifest, decisions, {'printer_id': 'snapmaker-u1'})
    job_path = tmp_path / 'JOB.json'
    job_path.write_text(json.dumps({'printer_id': 'snapmaker-u1', 'printer_model': 'snapmaker.u1',
        'downloaded_file': str(source), 'audit': {'plates': 1},
        'color_decisions': decisions, 'full_size_split_plan': plan}))
    monkeypatch.setattr(model_job.printer_state, 'load', lambda *a, **k: state)
    with pytest.raises(SliceRefusal, match='missing nozzle diameter and active spool'):
        jobs_slice.slice_job(job_path)
    saved = json.loads(job_path.read_text())
    assert not saved.get('derived_plates') and not saved.get('gcode_verified')


@pytest.mark.parametrize('nozzle', [None, {'diameter_mm': 0.4}], ids=['no-nozzle-or-spool', 'no-spool'])
def test_u1_split_refuses_missing_scoped_hardware_before_export(tmp_path, monkeypatch, nozzle):
    from print_handy import settings
    from print_handy.core import color_geometry
    from print_handy.core.slice_refusal import SliceRefusal

    source = tmp_path / 'parts.3mf'
    _source(source, {str(i): (100, 100, 12) for i in range(1, 8)},
            [[str(i) for i in range(1, 8)]])
    manifest = source_colors.inventory(source)
    plan = split_fit.split_plan_100(source, bed=(270, 270, 270))
    full_state = json.loads(STATE.read_text())
    slot = 3
    selection = jobs_filament.resolve_filament_selection(
        full_state, dict(full_state['filament_slots'][str(slot)], slot=slot))
    decisions = {'schema': 'part_slots_v1', 'mode': 'single_color',
                 'source_sha256': manifest['source_sha256'], 'selection': selection}
    use_model(monkeypatch, 'snapmaker.u1')
    config = tmp_path / 'roster.yaml'
    config.write_text('printers:\n  - id: snapmaker-u1\n    model: snapmaker.u1\n    moonraker_url: http://second.test:7125\n')
    monkeypatch.setattr(settings, '_override', settings.load(local=config, user=False, environ={}))
    state = {'filament_slots': full_state['filament_slots']}
    if nozzle is not None:
        state['nozzle'] = nozzle
    _bind_test_plan(plan, manifest, decisions, {'printer_id': 'snapmaker-u1'})
    job_path = tmp_path / 'JOB.json'
    job_path.write_text(json.dumps({'printer_id': 'snapmaker-u1', 'printer_model': 'snapmaker.u1',
        'downloaded_file': str(source), 'audit': {'plates': 1},
        'color_decisions': decisions, 'full_size_split_plan': plan}))
    monkeypatch.setattr(model_job.printer_state, 'load', lambda *a, **k: state)
    calls = []
    monkeypatch.setattr(color_geometry, 'export_single_color_plate', lambda *a, **k: calls.append('export'))
    monkeypatch.setattr(orca_adapter, 'slice_model', lambda *a, **k: calls.append('slice'))
    with pytest.raises(SliceRefusal, match='hardware') as refused:
        jobs_slice.slice_job(job_path)
    assert 'spool' in str(refused.value).lower()
    if nozzle is None:
        assert 'nozzle' in str(refused.value).lower()
    assert not calls
    saved = json.loads(job_path.read_text())
    assert not saved.get('derived_plates') and not saved.get('gcode_verified')


@pytest.mark.parametrize('production_record', [False, True], ids=['legacy-record', 'secondary-u1-filament-only'])
@pytest.mark.parametrize('slicer_result', [
    'valid', 'wrong_mapping_first', 'wrong_mapping_second',
    'wrong_gcode_tool_first', 'wrong_gcode_tool_second',
])
def test_printables_coffee_clip_u1_approved_split_reaches_slice_production(tmp_path, monkeypatch, slicer_result, production_record):
    source = tmp_path / "synthetic-coffee-clip.3mf"
    _source(source, {str(i): (100, 100, 12) for i in range(1, 8)},
            [[str(i) for i in range(1, 8)]])
    manifest = source_colors.inventory(source)
    assert len(manifest["parts"]) == 7

    plan = split_fit.split_plan_100(source, bed=(270, 270, 270))
    assert plan is not None and plan.get("scale", 1.0) == 1.0 and len(plan["plates"]) == 2

    state = json.loads(STATE.read_text())
    state["bed_mm"] = [270, 270]
    state["max_print_height_mm"] = 270
    adapter = use_model(monkeypatch, "snapmaker.u1")
    slot = 3
    selection = jobs_filament.resolve_filament_selection(
        state, dict(state["filament_slots"][str(slot)], slot=slot))
    decisions = {
        "schema": "part_slots_v1", "mode": "single_color",
        "source_sha256": manifest["source_sha256"], "selection": selection,
    }
    if production_record:
        from print_handy import settings
        config = tmp_path / 'roster.yaml'
        config.write_text('printers:\n  - id: flashforge-ad5x\n    model: flashforge.ad5x\n    moonraker_url: http://first.test:7125\n  - id: snapmaker-u1\n    model: snapmaker.u1\n    moonraker_url: http://second.test:7125\n')
        cfg = settings.load(local=config, user=False, environ={})
        monkeypatch.setattr(settings, '_override', cfg)
        assert settings.view_for('snapmaker-u1')['printer']['bed_mm'][:2] == [270, 270]
        # Synthetic complete physical evidence, but no geometry in the record.
        state = {'filament_slots': state['filament_slots'],
                 'nozzle': state['nozzle'], 'spool': state['spool']}
    _bind_test_plan(plan, manifest, decisions, {'printer_id': 'snapmaker-u1'} if production_record else {})
    job_path = tmp_path / "JOB.json"
    job_path.write_text(json.dumps({
        **({'printer_id': 'snapmaker-u1'} if production_record else {}),
        "source_url": "https://www.printables.com/model/synthetic-coffee-clip",
        "title": "Coffee Clip", "downloaded_file": str(source),
        "printer_model": "snapmaker.u1", "audit": {"plates": 1},
        "color_decisions": decisions, "full_size_split_plan": plan,
        "slice_approval": {"approved": True, "scale": 1.0, "plates": plan["plates"]},
    }))
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: state)
    monkeypatch.setattr(jobs_slice, "finalize_multicolor", lambda *a, **k: None)
    monkeypatch.setattr(jobs_slice, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(jobs_slice, "_recipe_changed", lambda *a, **k: False)

    slicer_calls = []

    def fake_orca(source_arg, folder, state_arg, brim=None, **kwargs):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        output = folder / "plate_1.gcode"
        bad_plate = ((slicer_result.endswith('_first') and not slicer_calls)
                     or (slicer_result.endswith('_second') and len(slicer_calls) == 1))
        tool = 0 if bad_plate and slicer_result.startswith('wrong_gcode_tool') else slot - 1
        output.write_text(f"; estimated printing time (normal mode) = 1h 0m 0s\n"
                          f"T{tool}\nG1 X1 Y1 Z0.2\n")
        slicer_calls.append({"source": Path(source_arg), "kwargs": kwargs})
        mapping = {'0': 1} if bad_plate and slicer_result.startswith('wrong_mapping') else {str(slot - 1): slot}
        return output, {"tool_mapping": mapping}, []

    monkeypatch.setattr(orca_adapter, "slice_model", fake_orca)
    if slicer_result != 'valid':
        message = 'tool mapping' if slicer_result.startswith('wrong_mapping') else 'G-code uses tool'
        with pytest.raises(RuntimeError, match=message):
            jobs_slice.slice_job(job_path)
        assert len(slicer_calls) == (1 if slicer_result.endswith('_first') else 2)
        saved = json.loads(job_path.read_text())
        assert not saved.get('derived_plates') and not saved.get('gcode_verified')
        return
    outputs = jobs_slice.slice_job(job_path)

    assert len(slicer_calls) == 2
    object_by_key = {part['key']: str(part['object_id']) for part in manifest['parts']}
    for call, keys in zip(slicer_calls, plan['plates'], strict=True):
        assert call['kwargs']['object_ids'] == {object_by_key[key] for key in keys}
        assert call['kwargs']['adapter'].key == adapter.key
        assert call['kwargs']['color_decisions']['selection']['slot'] == slot
        assert call['kwargs']['towerless'] is True
    assert len(outputs) == 2 and all(Path(path).is_file() for path in outputs)
    saved = json.loads(job_path.read_text())
    assert [Path(row['gcode']) for row in saved['derived_plates']] == list(map(Path, outputs))
    assert all(row['slot'] == slot and row['tool_mapping'] == {'2': 3}
               for row in saved['derived_plates'])
    assert saved["plate_merge"]["mode"] == "split"
    assert len(saved["derived_plates"]) == 2
    assert saved["gcode_verified"] is True
    assert adapter.multi_tool is True
