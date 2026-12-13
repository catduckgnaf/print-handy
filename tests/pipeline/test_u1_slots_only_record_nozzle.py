"""A U1 hardware record with no nozzle section is refused by name, never a KeyError.

Incident (Dec 12 2026, merged-plate slice on a Snapmaker U1): the printer's record held only
``filament_slots`` (the stub a spool reconcile writes when a configured printer had no record),
and ``slice_model`` died on ``state['nozzle']['diameter_mm']`` with ``KeyError: 'nozzle'``. The
diameter is a physical fact: it is read from the record only, never taken from the model's stock
size or the configuration, and a record without one is a typed refusal the chat can explain.

Synthetic source and state only; the slicer is never reached and no printer is contacted.
"""
import json
import math
from pathlib import Path

import pytest

from print_handy.core import model_job, orca_adapter
from print_handy.core.slice_refusal import SliceRefusal
from print_handy.jobs import slice as jobs_slice
from tests.pipeline.test_generic_runtime import use_model
from tests.pipeline.test_plate_merge import STATE, _job, _source
from tests.printers.test_adapters import adapter_for


def _slots_only_state():
    """The record the incident printer had: filament slots and nothing else."""
    return {'filament_slots': json.loads(STATE.read_text())['filament_slots']}


@pytest.mark.parametrize('state', [
    None,
    {},
    {'filament_slots': {}},
    {'nozzle': None},
    {'nozzle': {}},
    {'nozzle': {'type': 'hardened_steel'}},
    {'nozzle': {'diameter_mm': None}},
    {'nozzle': {'diameter_mm': 0}},
    {'nozzle': {'diameter_mm': -0.4}},
    {'nozzle': {'diameter_mm': True}},
    {'nozzle': {'diameter_mm': 'wide'}},
    {'nozzle': {'diameter_mm': 10**1000}},
    {'nozzle': {'diameter_mm': float('nan')}},
    {'nozzle': {'diameter_mm': math.inf}},
    {'nozzle': 0.4},
])
def test_recorded_nozzle_diameter_is_none_without_a_valid_recorded_value(state):
    from print_handy.core.printer_state import recorded_nozzle_diameter
    assert recorded_nozzle_diameter(state) is None


@pytest.mark.parametrize('value,expected', [(0.4, 0.4), (0.6, 0.6), ('0.4', 0.4), (1, 1.0)])
def test_recorded_nozzle_diameter_reads_the_recorded_value_only(value, expected):
    from print_handy.core.printer_state import recorded_nozzle_diameter
    assert recorded_nozzle_diameter({'nozzle': {'diameter_mm': value}}) == expected


def test_slice_model_refuses_a_record_with_no_nozzle_instead_of_a_key_error(tmp_path):
    source = tmp_path / 'part.stl'
    source.write_text('solid x\nfacet normal 0 0 0\nouter loop\nvertex 0 0 0\n'
                      'vertex 1 0 0\nvertex 0 1 0\nendloop\nendfacet\nendsolid x\n')
    with pytest.raises(SliceRefusal) as caught:
        orca_adapter.slice_model(source, tmp_path / 'out', _slots_only_state(),
                                 adapter=adapter_for('snapmaker.u1'))
    assert 'no valid nozzle diameter' in str(caught.value)
    assert 'refusing to assume one' in str(caught.value)
    assert 'no recorded nozzle diameter' in caught.value.plain
    assert not (tmp_path / 'out' / 'plate_1.gcode').exists()


def test_merged_u1_plate_with_a_slots_only_record_is_refused_before_orca(tmp_path, monkeypatch):
    """The incident path: slice_multi_plate -> _slice_merged_multi_tool -> slice_model."""
    use_model(monkeypatch, 'snapmaker.u1')
    source = tmp_path / 's.3mf'
    _source(source, {'1': (60, 40, 10), '2': (50, 50, 8), '3': (30, 30, 5)}, [['1', '2'], ['3']])
    job_path = _job(tmp_path, source)
    state = _slots_only_state()
    monkeypatch.setattr(model_job.printer_state, 'load', lambda *a, **k: state)
    monkeypatch.setattr(jobs_slice.printer_state, 'load', lambda *a, **k: state)
    reached_slicer = []
    real_run = orca_adapter.subprocess.run
    monkeypatch.setattr(orca_adapter.subprocess, 'run',
                        lambda *a, **k: reached_slicer.append(a) or real_run(*a, **k))
    with pytest.raises(SliceRefusal) as caught:
        jobs_slice.slice_job(job_path)
    assert 'no valid nozzle diameter' in str(caught.value)
    assert reached_slicer == []
    saved = json.loads(Path(job_path).read_text())
    assert not saved.get('gcode'), 'a refused slice must not publish an artifact'
