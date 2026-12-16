"""A merged multi-tool slice writes a TIMING.jsonl row for every step after inventory (#2147).

A live multi-plate job showed ``inventory_done`` as its last row for over three minutes: the
merge plan, the geometry, the slicer and the offline verify wrote nothing, so a slow step
could not be told from a hung one. This drives the real ``slice_job`` -> ``slice_multi_plate``
-> ``_slice_merged_multi_tool`` route offline (setup as in test_multi_tool_intake's
toolhead-merge test): Orca is a stub that writes a small G-code, verify is stubbed, and no
printer or network is contacted.
"""
import json
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.core import model_job as mj
from print_handy.core import orca_adapter, plate_merge, source_colors
from print_handy.gcode import verify as gcode_verify
from print_handy.jobs import slice as jobs_slice

from tests.bound_names import setattr_bound
from tests.pipeline.test_multi_tool_intake import (
    _recording_slice_model, _verify_gcode_none, _verify_gcode_offline_ok, creator_config, tool_state)
from tests.pipeline.test_plate_merge import _source as box_source

EXPECTED = ['inventory_done', 'plan_done', 'geometry_done', 'orca_begin', 'orca_finalize_done',
            'verify_begin', 'verify_done', 'slice_done']


@pytest.fixture
def creator(monkeypatch):
    cfg = creator_config('flashforge.creator5')
    monkeypatch.setattr(settings, 'current', lambda: cfg)
    return 'flashforge.creator5'


def _two_plate_job(tmp_path, creator):
    src = tmp_path / 'two-plates.3mf'
    box_source(src, {'1': (20, 20, 10), '2': (20, 20, 10)}, [['1'], ['2']])
    manifest = source_colors.inventory(src)
    state = tool_state()
    choices = {}
    for part, slot in zip(manifest['parts'], [2, 4], strict=True):
        record = state['filament_slots'][str(slot)]
        choices['part:' + part['key']] = {'slot': slot, 'color': record['color'], 'material': 'PLA',
                                          'spoolman_id': record['spoolman_id']}
    job = {'model_id': '1', 'downloaded_file': str(src), 'printer_model': creator,
           'color_schema': 'part_slots_v1', 'audit': {'plates': 2},
           'color_decisions': {'source_sha256': manifest['source_sha256'], 'mode': 'per_part',
                               'schema': 'part_slots_v1', 'choices': choices}}
    jp = tmp_path / 'JOB.json'
    jp.write_text(json.dumps(job))
    return jp, state


def _slice(tmp_path, monkeypatch, creator, timing_s=None):
    monkeypatch.setattr(plate_merge, 'FILAMENT_SLOTS', 1)
    jp, state = _two_plate_job(tmp_path, creator)
    monkeypatch.setattr(mj.printer_state, 'load', lambda *a, **k: state)
    fake = _recording_slice_model({'1': 2, '3': 4})
    if timing_s is not None:
        def timed(*args, **kwargs):
            out, provenance, configs = fake(*args, **kwargs)
            return out, {**provenance, 'timing_s': timing_s}, configs
        monkeypatch.setattr(orca_adapter, 'slice_model', timed)
    else:
        monkeypatch.setattr(orca_adapter, 'slice_model', fake)
    setattr_bound(monkeypatch, gcode_verify, 'verify_gcode_offline', _verify_gcode_offline_ok)
    setattr_bound(monkeypatch, gcode_verify, 'verify_gcode', _verify_gcode_none)
    out = jobs_slice.slice_job(jp)
    rows = [json.loads(line) for line in (tmp_path / 'TIMING.jsonl').read_text().splitlines()]
    return out, rows, json.loads(jp.read_text())


def test_merged_multi_tool_slice_writes_every_stage_in_order(creator, tmp_path, monkeypatch):
    out, rows, saved = _slice(tmp_path, monkeypatch, creator)
    assert Path(out).exists() and saved['plate_merge']['mode'] == 'merge'  # the merged route ran
    stages = [row['stage'] for row in rows]
    start = stages.index('inventory_done')
    seen = [stage for stage in stages[start:] if stage in EXPECTED]
    assert seen == EXPECTED
    assert stages.count('slice_done') == 1  # one per slice, not one per wrapper
    assert stages[-1] == 'slice_done'
    times = [row['t'] for row in rows[start:]]
    assert times == sorted(times)
    assert next(r for r in rows if r['stage'] == 'plan_done')['mode'] == 'merge'


def test_merged_slice_carries_the_slicer_python_split_when_slice_model_records_it(
        creator, tmp_path, monkeypatch):
    split = {'slicer_s': 12.5, 'python_s': 3.25, 'python_subphases_s': {'geometry_s': 1.5}}
    _, rows, _ = _slice(tmp_path, monkeypatch, creator, timing_s=split)
    finalize = next(r for r in rows if r['stage'] == 'orca_finalize_done')
    assert (finalize['slicer_s'], finalize['python_s']) == (12.5, 3.25)
    overhead = next(r for r in rows if r['stage'] == 'python_overhead')
    assert overhead['subphases_s'] == {'geometry_s': 1.5}


def test_an_unwritable_timing_file_never_fails_the_slice(creator, tmp_path, monkeypatch):
    (tmp_path / 'TIMING.jsonl').mkdir()  # every append raises IsADirectoryError
    monkeypatch.setattr(plate_merge, 'FILAMENT_SLOTS', 1)
    jp, state = _two_plate_job(tmp_path, creator)
    monkeypatch.setattr(mj.printer_state, 'load', lambda *a, **k: state)
    monkeypatch.setattr(orca_adapter, 'slice_model', _recording_slice_model({'1': 2, '3': 4}))
    setattr_bound(monkeypatch, gcode_verify, 'verify_gcode_offline', _verify_gcode_offline_ok)
    setattr_bound(monkeypatch, gcode_verify, 'verify_gcode', _verify_gcode_none)
    assert Path(jobs_slice.slice_job(jp)).exists()
