"""The job CLI binds color and filament choices to the job's own printer, not the default one.

Snapmaker U1, 2026-12-20: the default printer is a Flashforge AD5X. A job routed to
the U1 recorded a color choice of spool #17, which really is in U1 slot 2, but
``slice --approved`` loaded the default printer's hardware record and refused:
"slot 2 spool mismatch: requested #17, configured #19" (#19 is the AD5X's slot 2).
Everything here is in memory or under tmp_path; no printer is contacted.
"""
import io
import json
import sys
from unittest.mock import patch

import pytest

from print_handy import printers, settings
from print_handy.core import model_job as job
from print_handy.core import source_colors as colors
from print_handy.jobs import cli as jobs_cli
from print_handy.jobs import slice as jobs_slice
from print_handy.launch import print_now as launch_print_now
from tests.bound_names import patch_bound

from .test_source_colors import source

AD5X = "flashforge-ad5x"
U1 = "snapmaker-u1"


def _record(spoolman_id):
    return {'nozzle': {'diameter_mm': 0.4, 'type': 'hardened_steel'}, 'z_offset_mm': 0.0,
            'temps_c': {'nozzle': 220, 'bed': 60},
            'spool': {'material': 'PLA', 'spoolman_id': 10, 'name': 'white'},
            'filament_slots': {'1': {'color': 'white', 'material': 'PLA', 'spoolman_id': 10},
                               '2': {'color': 'black', 'material': 'PLA', 'spoolman_id': spoolman_id}}}


# Slot 2 holds a different spool on each printer.
RECORDS = {AD5X: _record(19), U1: _record(17)}


@pytest.fixture(autouse=True)
def roster(tmp_path, monkeypatch):
    config = tmp_path / "roster.yaml"
    config.write_text("printers:\n"
                      f"  - id: {AD5X}\n    model: flashforge.ad5x\n    moonraker_url: http://ad5x.test:7125\n"
                      f"  - id: {U1}\n    model: snapmaker.u1\n    moonraker_url: http://u1.test:7125\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))


def _load(printer_id=None):
    """Each printer's own record; no id reads the default printer's, as printer_state.load does."""
    return RECORDS[printer_id or settings.default_printer_id()]


def _job(tmp_path, printer_id, spoolman_id):
    path = source(tmp_path)
    manifest = colors.inventory(path)
    selection = {'slot': 2, 'color': 'black', 'material': 'PLA', 'spoolman_id': spoolman_id}
    jp = tmp_path / 'JOB.json'
    jp.write_text(json.dumps({'model_id': '1', 'downloaded_file': str(path), 'printer_id': printer_id,
                              'color_decisions': {'source_sha256': manifest['source_sha256'],
                                                  'mode': 'single_color', 'selection': selection}}))
    return jp


def _slice(jp):
    seen = {}

    def fake_slice(job_json, brim_override=None):
        seen['model'] = printers.current().key
        return 'fake.gcode'

    with patch.object(sys, 'argv', ['model_job.py', 'slice', str(jp), '--approved']), \
            patch.object(job.printer_state, 'load', side_effect=_load), \
            patch.object(job.printer_state, 'check', side_effect=AssertionError('slice contacted the printer')), \
            patch_bound(jobs_slice, 'slice_job', side_effect=fake_slice) as slicer, \
            patch_bound(launch_print_now, 'print_now') as start, \
            patch.object(sys.stdin, 'isatty', return_value=False), \
            patch('sys.stdout', new_callable=io.StringIO):
        jobs_cli.main()
    start.assert_not_called()
    return slicer, seen


def test_slice_validates_a_routed_jobs_colors_against_its_own_printers_slots(tmp_path):
    jp = _job(tmp_path, U1, 17)
    slicer, seen = _slice(jp)
    slicer.assert_called_once()
    # The slice ran with the U1's settings and adapter, not the default AD5X's.
    assert seen['model'] == 'snapmaker.u1'
    assert json.loads(jp.read_text())['color_decisions']['selection']['spoolman_id'] == 17
    assert printers.current().key == 'flashforge.ad5x'


def test_slice_refuses_the_default_printers_spool_for_a_routed_job(tmp_path):
    jp = _job(tmp_path, U1, 19)
    with pytest.raises(ValueError, match='requested #19, configured #17'):
        _slice(jp)


def test_slice_for_the_default_printer_is_unchanged(tmp_path):
    jp = _job(tmp_path, AD5X, 19)
    slicer, seen = _slice(jp)
    slicer.assert_called_once()
    assert seen['model'] == 'flashforge.ad5x'


def test_filament_select_binds_to_the_jobs_own_printer(tmp_path):
    jp = _job(tmp_path, U1, 17)
    argv = ['model_job.py', 'filament-select', str(jp), '--slot', '2', '--color', 'black',
            '--material', 'PLA', '--spoolman-id', '17']
    with patch.object(sys, 'argv', argv), patch.object(job.printer_state, 'load', side_effect=_load), \
            patch('sys.stdout', new_callable=io.StringIO) as out:
        jobs_cli.main()
    assert 'FILAMENT SELECTION RECORDED' in out.getvalue()
    assert json.loads(jp.read_text())['filament_selection']['spoolman_id'] == 17
