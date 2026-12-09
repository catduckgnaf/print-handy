"""Per-job printer geometry contract for U1 full-size splits (issue #2035).

The Coffee Clip incident exposed a geometry authority problem: a full-size split
that had only physical (filament-only) state resolved its bed from the process
default printer instead of its own roster entry, so a secondary U1 was planned
against the AD5X bed. This locks the contract that repaired it:

  1. Geometry is derived from each job's OWN roster build volume
     (``adapter.build_volume()``) -- independent X/Y/Z, the validated single-copy
     edge, the model. Two jobs never inherit each other's dimensions/margins, a
     secondary U1 with filament-only state cannot fall back to the default printer,
     and an unknown or malformed configuration fails by name before any Orca call.

  2. Physical state supplies filament evidence only; it is merged over, never over,
     the resolved geometry.

Synthetic source + fake Orca only: no printer transport, no private data."""
import json
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.core import model_job, source_colors, split_fit
from print_handy.core import orca_adapter
from print_handy.jobs import filament as jobs_filament
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs.slice import _resolved_printer_geometry
from print_handy.printers.base import BuildVolume
from tests.pipeline.test_generic_runtime import use_model
from tests.pipeline.test_plate_merge import STATE, _source

# Two snapshots of the SAME model (snapmaker.u1) with DIFFERENT build volumes, plus
# a distinct printer (flashforge-ad5x). Distinct bed_mm / height per id proves a
# job resolves its own geometry rather than borrowing across printers.
CONFIG_YAML = """
printers:
  - id: flashforge-ad5x
    model: flashforge.ad5x
    bed_mm: [220, 220]
    max_print_height_mm: 260
  - id: u1a
    model: snapmaker.u1
    bed_mm: [270, 270]
    max_print_height_mm: 270
  - id: u1b
    model: snapmaker.u1
    bed_mm: [260, 260]
    max_print_height_mm: 240
"""

EXPECTED_BED = {'flashforge-ad5x': 220.0, 'u1a': 270.0, 'u1b': 260.0}
EXPECTED_HEIGHT = {'flashforge-ad5x': 260.0, 'u1a': 270.0, 'u1b': 240.0}
EXPECTED_ADAPTER = {'flashforge-ad5x': 'flashforge.ad5x', 'u1a': 'snapmaker.u1', 'u1b': 'snapmaker.u1'}


def _volume(bed=(270, 270), height=270.0, edge=1.0, multi=3.0):
    """A complete BuildVolume; two U1 snapshots differ only in bed/height."""
    return BuildVolume((bed[0], bed[1]), height, edge, multi)


class _FakeAdapter:
    """Minimal adapter: _resolved_printer_geometry only calls build_volume()."""
    key = 'snapmaker.u1'

    def __init__(self, volume, raise_on_build=False):
        self._volume = volume
        self._raise = raise_on_build

    def build_volume(self):
        if self._raise:
            raise KeyError('max_print_height_mm')
        return self._volume


# --------------------------------------------------------------------------- #
# Unit: _resolved_printer_geometry resolves one build volume per job.
# --------------------------------------------------------------------------- #
def test_resolved_geometry_valid():
    volume = _volume()
    geom = _resolved_printer_geometry(_FakeAdapter(volume), 'u1')
    assert geom['bed_mm'] == [270.0, 270.0, 270.0]
    assert geom['single_copy_edge_mm'] == 1.0
    assert geom['model'] == 'snapmaker.u1'
    assert geom['printer_id'] == 'u1'


def test_resolved_geometry_missing_height_fails_by_name():
    adapter = _FakeAdapter(_volume(), raise_on_build=True)
    with pytest.raises(RuntimeError, match='no valid configured build volume'):
        _resolved_printer_geometry(adapter, 'u1')


def test_resolved_geometry_nonpositive_bed_fails():
    with pytest.raises(RuntimeError, match='invalid configured X/Y build volume'):
        _resolved_printer_geometry(_FakeAdapter(_volume(bed=(0, 270))), 'u1')


@pytest.mark.parametrize('height', [0, -1, float('inf'), float('nan')])
def test_resolved_geometry_invalid_height_fails(height):
    with pytest.raises(RuntimeError, match='invalid configured X/Y build volume or height'):
        _resolved_printer_geometry(_FakeAdapter(_volume(height=height)), 'u1')


def test_resolved_geometry_negative_edge_fails():
    with pytest.raises(RuntimeError, match='invalid single-copy edge clearance'):
        _resolved_printer_geometry(_FakeAdapter(_volume(edge=-0.5)), 'u1')


# --------------------------------------------------------------------------- #
# Integration: each printer resolves its own geometry through a full slice.
# --------------------------------------------------------------------------- #
def _load_roster(tmp_path, monkeypatch):
    (tmp_path / 'roster.yaml').write_text(CONFIG_YAML)
    cfg = settings.load(local=tmp_path / 'roster.yaml', user=False, environ={})
    monkeypatch.setattr(settings, '_override', cfg)
    return cfg


def _run_split(tmp_path, monkeypatch, printer_id):
    """Slice a filament-only Coffee Clip job bound to ``printer_id``; return st seen by Orca."""
    source = tmp_path / 'coffee-clip.3mf'
    _source(source, {str(i): (100, 100, 12) for i in range(1, 8)},
            [[str(i) for i in range(1, 8)]])
    manifest = source_colors.inventory(source)
    plan = split_fit.split_plan_100(source, bed=(270, 270, 270))
    assert plan is not None and len(plan['plates']) == 2

    adapter = use_model(monkeypatch, EXPECTED_ADAPTER[printer_id])
    slot = 3
    # Synthetic hardware has no geometry; the bound roster supplies dimensions.
    fixture = json.loads(STATE.read_text())
    state = {key: fixture[key] for key in ('filament_slots', 'nozzle', 'spool')}
    selection = jobs_filament.resolve_filament_selection(
        state, dict(state['filament_slots'][str(slot)], slot=slot))
    decisions = {
        'schema': 'part_slots_v1', 'mode': 'single_color',
        'source_sha256': manifest['source_sha256'], 'selection': selection,
    }
    from print_handy.core.printer_geometry import build_split_plan_binding, resolve_printer_geometry
    bound_adapter = jobs_slice._job_adapter({'printer_id': printer_id})
    geometry = resolve_printer_geometry(printer_id, bound_adapter)
    plan['binding'] = build_split_plan_binding(
        plan, geometry, manifest['source_sha256'], [p['key'] for p in manifest['parts']], decisions)
    job_path = tmp_path / f'JOB_{printer_id}.json'
    job_path.write_text(json.dumps({
        'printer_id': printer_id,
        'source_url': 'https://www.printables.com/model/coffee-clip',
        'title': 'Coffee Clip', 'downloaded_file': str(source),
        'printer_model': adapter.key, 'audit': {'plates': 1},
        'color_decisions': decisions, 'full_size_split_plan': plan,
        'slice_approval': {'approved': True, 'scale': 1.0, 'plates': plan['plates']},
    }))
    monkeypatch.setattr(model_job.printer_state, 'load', lambda *a, **k: state)
    monkeypatch.setattr(jobs_slice, 'finalize_multicolor', lambda *a, **k: None)
    seen = {'verify_kwargs': []}

    def verify(*args, **kwargs):
        seen['verify_kwargs'].append(kwargs)
        return {'ok': True}

    monkeypatch.setattr(jobs_slice, 'verify_gcode_offline', verify)
    monkeypatch.setattr(jobs_slice, '_recipe_changed', lambda *a, **k: False)

    def fake_orca(source_arg, folder, state_arg, brim=None, **kwargs):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        out = folder / 'plate_1.gcode'
        out.write_text('; estimated printing time (normal mode) = 1h 0m 0s\n'
                       f'T{slot - 1}\nG1 X1 Y1 Z0.2\n')
        seen['st'] = state_arg
        seen['adapter_key'] = adapter.key
        return out, {'tool_mapping': {str(slot - 1): slot},
                     'temperatures': {'nozzle': 210, 'bed': 60},
                     'layer_temperatures': {'nozzle': 215, 'bed': 65}}, []

    monkeypatch.setattr(orca_adapter, 'slice_model', fake_orca)
    jobs_slice.slice_job(job_path)
    return seen


@pytest.mark.parametrize('printer_id, bed, height, adapter',
                         [(k, EXPECTED_BED[k], EXPECTED_HEIGHT[k], EXPECTED_ADAPTER[k])
                          for k in EXPECTED_BED],
                         ids=list(EXPECTED_BED))
def test_each_printer_resolves_own_geometry(tmp_path, monkeypatch, printer_id, bed, height, adapter):
    _load_roster(tmp_path, monkeypatch)
    seen = _run_split(tmp_path, monkeypatch, printer_id)
    assert seen['adapter_key'] == adapter
    # Geometry came from the roster entry, NOT from the (empty) filament-only state.
    assert seen['st']['bed_mm'][0] == bed
    assert seen['st']['max_print_height_mm'] == height


@pytest.mark.parametrize('printer_id,expected_slot', [('u1a', None), ('flashforge-ad5x', 3)])
def test_split_verification_preserves_slot_contract_and_temperatures(
        tmp_path, monkeypatch, printer_id, expected_slot):
    _load_roster(tmp_path, monkeypatch)
    seen = _run_split(tmp_path, monkeypatch, printer_id)
    assert len(seen['verify_kwargs']) == 2
    for kwargs in seen['verify_kwargs']:
        if expected_slot is None:
            assert 'slot' not in kwargs
        else:
            assert kwargs['slot'] == expected_slot
        assert kwargs['recorded_temps'] == {
            'nozzle': 210, 'bed': 60, 'nozzle_initial_layer': 215, 'bed_initial_layer': 65,
        }


def test_secondary_u1_does_not_inherit_default_printer(tmp_path, monkeypatch):
    _load_roster(tmp_path, monkeypatch)
    u1 = _run_split(tmp_path, monkeypatch, 'u1a')
    ad5x = _run_split(tmp_path, monkeypatch, 'flashforge-ad5x')
    # The secondary U1 plans against 270, the default AD5X against 220: distinct,
    # not borrowed from a shared default.
    assert u1['st']['bed_mm'][0] == 270.0
    assert ad5x['st']['bed_mm'][0] == 220.0


def test_two_u1_instances_keep_distinct_geometry(tmp_path, monkeypatch):
    _load_roster(tmp_path, monkeypatch)
    u1a = _run_split(tmp_path, monkeypatch, 'u1a')
    u1b = _run_split(tmp_path, monkeypatch, 'u1b')
    # Same model, different ids -> different bed and height, never cross-inherited.
    assert u1a['st']['bed_mm'][:2] == [270.0, 270.0]
    assert u1b['st']['bed_mm'][:2] == [260.0, 260.0]
    assert u1a['st']['max_print_height_mm'] == 270.0
    assert u1b['st']['max_print_height_mm'] == 240.0
