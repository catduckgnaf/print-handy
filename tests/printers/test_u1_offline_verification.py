"""U1 offline verification uses U1 guards, not Flashforge native startup."""
import json
from pathlib import Path

import pytest

from print_handy.gcode.verify import verify_gcode_offline
from print_handy.gcode.tool_map import format_line, entry
from .test_adapters import adapter_for
from tests.pipeline.test_plate_merge import STATE


@pytest.fixture
def u1_state():
    state = json.loads(STATE.read_text())
    state['bed_mm'] = [270, 270]
    state['max_print_height_mm'] = 270
    return state


def verify(tmp_path, state, extra='', nozzle='0.4'):
    path = tmp_path / 'plate.gcode'
    path.write_text('M109 S210\nM190 S60\nG90\nG1 X10 Y10 Z0.2\nT0\n'
                    f'; nozzle_diameter = {nozzle}\n; filament_type = PLA\n' + extra)
    return verify_gcode_offline(path, state, adapter_for('snapmaker.u1'),
                                recorded_temps={'nozzle': 210, 'bed': 60})


def test_u1_offline_verification_reads_artifact_bytes_once(tmp_path, u1_state, monkeypatch):
    path = tmp_path / 'plate.gcode'
    path.write_text('M109 S210\nM190 S60\nG90\nG1 X10 Y10 Z0.2\nT0\n'
                    '; nozzle_diameter = 0.4\n; filament_type = PLA\n')
    reads = []
    read_bytes = Path.read_bytes

    def counted_read_bytes(source):
        reads.append(source)
        return read_bytes(source)

    monkeypatch.setattr(Path, 'read_bytes', counted_read_bytes)
    verify_gcode_offline(path, u1_state, adapter_for('snapmaker.u1'),
                         recorded_temps={'nozzle': 210, 'bed': 60})
    assert reads == [path]


def test_u1_offline_accepts_valid_gcode(tmp_path, u1_state):
    assert verify(tmp_path, u1_state)['offline'] is True


@pytest.mark.parametrize('extra,needle', [
    ('START_PRINT BED_TEMP=60\n', 'START_PRINT'),
    ('M104 S310\n', 'M104'),
    ('M190 S110\n', 'M190'),
    ('; nozzle_temperature = 220\n', 'nozzle normal temperature'),
    ('; hot_plate_temp = 70\n', 'bed normal temperature'),
    ('G1 X300\n', 'bounds'),
    ('T4\n', 'T4'),
    (format_line({'0': entry(2)}) + '\n', 'toolhead 1'),
])
def test_u1_offline_refuses_unsafe_gcode(tmp_path, u1_state, extra, needle):
    with pytest.raises(RuntimeError, match=needle):
        verify(tmp_path, u1_state, extra)


def test_u1_offline_refuses_wrong_nozzle(tmp_path, u1_state):
    with pytest.raises(RuntimeError, match='nozzle'):
        verify(tmp_path, u1_state, nozzle='0.6')
