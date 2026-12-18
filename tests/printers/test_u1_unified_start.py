"""The Snapmaker U1 start is Snapmaker's own sequence, and the bounds verifier reads its homing.

Snapmaker U1, 2026-12-17: Print Handy's U1 start was a bare PRINT_START, heaters and T<n>. On a U1
PRINT_START only resets per-head state, so the first toolchange moved at Z 0.49 with Z never homed
and Klipper stopped the print ("Must home Z axis first"). The start now carries Snapmaker's own
preparation (homing, plate check, nozzle cleaning, bed mesh, prime line), and the bounds verifier,
which refused every G28, reads homing as "position unknown until the next absolute move".
"""
import math

import pytest

from print_handy.gcode import bounds
from print_handy.printers.snapmaker import adapter as u1_adapter, guard


START = u1_adapter.UNIFIED_START


def _index(line):
    lines = [raw.strip() for raw in START.splitlines()]
    return next(i for i, text in enumerate(lines) if text == line or text.startswith(line))


def test_the_start_homes_xy_and_z_before_the_prime_line_and_meshes_after_the_fine_z_home():
    assert _index("PRINT_START") < _index("G28 X Y") < _index("G28 Z I140 J140")
    assert _index("G28 Z I140 J140") < _index("DETECT_BED_PLATE") < _index("BED_MESH_CALIBRATE")
    assert _index("BED_MESH_CALIBRATE") < _index("G1 X185 E15 F360")


def test_the_start_leaves_out_the_task_gated_per_head_macros():
    for gated in ("SM_PRINT_AUTO_FEED", "SM_PRINT_EXTRUDER_PREHEAT", "SM_PRINT_CHECK_SWITCH_EXTRUDER",
                  "SM_PRINT_FLOW_CALIBRATE"):
        assert gated not in START


def test_the_adapter_emits_the_unified_start_and_the_native_end():
    adapter = u1_adapter.SnapmakerAdapter.__new__(u1_adapter.SnapmakerAdapter)
    assert adapter.machine_start_gcode("PRINT_START BED=60 HOTEND=210") == START
    assert adapter.machine_end_gcode("PRINT_END") == "PRINT_END\nTIMELAPSE_STOP"


def test_bed_mesh_calibrate_is_allowed_only_in_a_native_u1_file():
    from print_handy.printers import get

    adapter = get("snapmaker.u1")
    native = "PRINT_START\nBED_MESH_CALIBRATE ADAPTIVE=0\nPRINT_END\n"
    assert not any("BED_MESH_CALIBRATE" in p for p in guard.gcode_problems(native, adapter))
    assert any("BED_MESH_CALIBRATE" in p for p in guard.gcode_problems("BED_MESH_CALIBRATE\n", adapter))


@pytest.fixture(autouse=True)
def python_bounds(monkeypatch):
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "python")


def test_homing_resets_the_named_axes_and_the_next_absolute_move_bounds_them():
    text = "G90\nG28 X Y\nG1 X10 Y20 Z5\nG28 Z I140 J140\nG0 Z5\nG1 X200 Y30 Z0.2\n"
    got = bounds.gcode_motion_bounds(text)
    assert got["x"] == (10.0, 200.0) and got["y"] == (20.0, 30.0) and got["z"] == (0.2, 5.0)


def test_a_relative_move_right_after_homing_still_refuses():
    with pytest.raises(RuntimeError, match="relative Z motion before an absolute Z position"):
        bounds.gcode_motion_bounds("G90\nG1 X1 Y1 Z1\nG28 Z\nG91\nG1 Z2\n")


def test_bare_g28_homes_every_axis():
    with pytest.raises(RuntimeError, match="relative X motion before an absolute X position"):
        bounds.gcode_motion_bounds("G90\nG1 X1 Y1 Z1\nG28\nG91\nG1 X2\n")


def test_a_homing_z_offset_widens_z_by_its_size():
    got = bounds.gcode_motion_bounds("G90\nG28 Z Z_OFFSET -0.07\nG1 X1 Y1 Z0.2\nG1 Z10\n")
    assert math.isclose(got["z"][0], 0.13) and math.isclose(got["z"][1], 10.07)


def test_a_z_offset_word_is_not_read_as_a_z_axis_word():
    # "G28 X Z_OFFSET=-0.07" homes X only: Y and Z keep their positions.
    got = bounds.gcode_motion_bounds("G90\nG1 X5 Y5 Z5\nG28 X Z_OFFSET=-0.07\nG91\nG1 Y1 Z1\nG90\nG1 X7\n")
    assert got["y"] == (5.0, 6.0)
    assert math.isclose(got["z"][0], 5 - 0.07) and math.isclose(got["z"][1], 6 + 0.07)


@pytest.mark.parametrize("text", [
    "G90\nG28 X Y\nG1 X10 Y20 Z5\nG28 Z I140 J140\nG0 Z5\nG1 X200 Y30 Z0.2\n",
    "G90\nG1 X1 Y1 Z1\nG28 Z\nG91\nG1 Z2\n",
    "G90\nG1 X1 Y1 Z1\nG28\nG91\nG1 X2\n",
    "G90\nG28 Z Z_OFFSET -0.07\nG1 X1 Y1 Z0.2\nG1 Z10\n",
    "G90\nG1 X5 Y5 Z5\nG28 X Z_OFFSET=-0.07\nG91\nG1 Y1 Z1\nG90\nG1 X7\n",
])
def test_u1_g28_cases_match_the_native_parser(text):
    """The U1 homing cases exercise native parsing as well as Python fallback."""
    module = pytest.importorskip(
        "print_handy.core._bounds_native", reason="native bounds extension not built")
    assert module.API_VERSION == bounds._BOUNDS_NATIVE_API_VERSION
    def outcome(parser):
        try:
            return ("bounds", parser(text))
        except RuntimeError as exc:
            return ("refusal", str(exc))

    assert outcome(bounds._gcode_motion_bounds_python) == outcome(module.parse_bounds)


def test_the_unified_start_with_its_placeholders_resolved_has_bounds():
    resolved = (START.replace("{total_layer_count}", "10").replace("{bed_temperature_initial_layer_single}", "60")
                .replace("{initial_extruder}", "3"))
    resolved = "\n".join(line for line in resolved.splitlines()
                         if "{" not in line and "[" not in line and not line.startswith("SET_PURIFIER"))
    got = bounds.gcode_motion_bounds(resolved + "\nG1 X100 Y100 Z0.2\n")
    assert got["x"] == (85.0, 185.0)
    assert got["z"][1] >= 5.0
