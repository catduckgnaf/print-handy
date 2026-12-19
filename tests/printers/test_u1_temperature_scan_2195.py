"""Recorded U1 temperatures reuse text facts, not the pass/fail decision."""
import pytest

from print_handy.gcode.verify import verify_gcode_offline
from print_handy.printers import job_checks
from .test_adapters import adapter_for


@pytest.mark.parametrize("text", [
    "M104 S101\n\tM109 T0 S110 ; S999\nM140 S50\r\n M190 S60",
    "A_B X0 EXTRUDER=200 BED=43\n START_FOO BED_TEMP=54 HOTEND=-1.5\nG1 X20",
    "m104 S220\nM104T0 S201\nM1901 S202\nM109 S100 S200\n; M140 S203\nA_B ; BED=204",
    "M104-S211\nM104é S212\nA_Bé BED=52\nA_B. BED=53\nG1 X10\rM190 S60",
    "A_B HOTEND=201 ; BED_TEMP=999\nM109 R210\nM190 ; S60\nA_B BED_TEMP=55",
])
def test_u1_sparse_temperature_scan_preserves_legacy_matches(text, monkeypatch):
    monkeypatch.setattr(job_checks, "_last_temperature_targets", None)
    assert job_checks._u1_temperature_targets(text) == job_checks._collect_temperature_targets(text)


def test_u1_guard_and_offline_verify_share_temperature_scan(tmp_path, monkeypatch):
    adapter = adapter_for("snapmaker.u1")
    state = {"nozzle": {"diameter_mm": 0.4, "type": "stainless_steel"}, "spool": {"material": "PLA"},
             "temps_c": {"nozzle": 210, "bed": 60},
             "axis_limits_mm": {axis: [0, 270] for axis in "xyz"}}
    text = ("M109 S210\nM190 S60\nG90\nG1 X10 Y10 Z0.2\nT0\n"
            "; nozzle_diameter = 0.4\n; filament_type = PLA\n")
    plate = tmp_path / "plate.gcode"
    plate.write_text(text)
    calls = []

    def count(fn):
        def run(source, *args):
            calls.append(len(source))
            return fn(source, *args)
        return run

    monkeypatch.setattr(job_checks, "_commands", count(job_checks._commands))
    monkeypatch.setattr(job_checks, "_macro_args", count(job_checks._macro_args))
    assert adapter.gcode_problems(text, state) == []
    assert verify_gcode_offline(plate, state, adapter, recorded_temps=state["temps_c"])["offline"]
    assert calls == [len("M109 S210\nM190 S60")] * 6

    with pytest.raises(RuntimeError, match="no heater command sets the recorded nozzle temperature 215"):
        verify_gcode_offline(plate, state, adapter, recorded_temps={"nozzle": 215, "bed": 60})
    assert len(calls) == 6

    plate.write_text(text.replace("S210", "S211"))
    with pytest.raises(RuntimeError, match="no heater command sets the recorded nozzle temperature 210"):
        verify_gcode_offline(plate, state, adapter, recorded_temps=state["temps_c"])
    assert len(calls) == 12
