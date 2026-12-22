"""The U1 guard refuses a file that moves or changes heads before homing (#2230 section 2, from #2209).

Snapmaker U1, 2026-12-17: a start of bare PRINT_START, heaters and T<n> made the first toolchange move
with nothing homed and Klipper stopped the print ("Must home Z axis first"). The start was replaced
with Snapmaker's own (#2203), but nothing refused a file in the old shape. These tests pin the
refusal, and the order check a real-Orca slice is held to (tests/slicer/test_u1_split_real.py).

Offline: fixture G-code only. No printer, network or slicer.
"""
import os

import pytest

from print_handy import printers
from print_handy.printers.snapmaker import adapter as u1_adapter, start_order

from .test_adapters import adapter_for
from .test_snapmaker import NATIVE_CONFIG, U1_NATIVE_FIXTURES
from .test_snapmaker_live_verify import _refusal as launch_refusal, _verify as launch_verify, u1_file as launch_file

REAL_FILES = ["benchy_t1_orca251.gcode", "four_tool_pla_orca242.gcode", "petg_t0_orca242.gcode",
              "single_filament_t0_orca251.gcode"]
HOMING = "has homed"


def u1_file(body):
    """A native U1 file around body: every other native check passes, so only the order is judged."""
    return f"PRINT_START\nM140 S55\n{body}PRINT_END\n; CONFIG_BLOCK_START\n{NATIVE_CONFIG}"


def homing_refusals(text, state=None):
    return [p for p in adapter_for("snapmaker.u1").gcode_problems(text, state) if HOMING in p]


def real_file(name):
    with open(os.path.join(U1_NATIVE_FIXTURES, name), encoding="utf-8") as handle:
        return handle.read()


SAFE = ("G28 X Y\nT2\nM109 T2 S220\nG28 Z I140 J140\nDETECT_BED_PLATE\nG0 Z5 F10000\nG28 Z\n"
        "BED_MESH_CALIBRATE mesh_min=1,1 mesh_max=9,9\nG1 X10 Y10 Z0.2 E1\n")


def test_a_start_in_snapmakers_order_is_not_refused():
    text = u1_file(SAFE)
    assert adapter_for("snapmaker.u1").gcode_problems(text) == []
    assert start_order.preparation_problems(text, "Snapmaker U1") == []


def test_the_2026_12_17_start_with_no_homing_is_refused_for_its_toolchange_and_its_move():
    # The shape that stopped on the printer: PRINT_START, heaters, T<n>, then the print.
    problems = homing_refusals(u1_file("T2\nM109 T2 S220\nG1 Z0.49 F600\nG1 X10 Y10 E1\n"))
    assert len(problems) == 2, problems
    move = next(p for p in problems if p.startswith("'G1 Z0.49 F600' moves the toolhead"))
    assert "before a G28 has homed Z" in move and "Must home Z axis first" in move
    assert "Slice it again" in move and "Snapmaker U1" in move
    tool = next(p for p in problems if p.startswith("T2 selects a toolhead"))
    assert "before a G28 has homed X and Y" in tool and "Slice it again" in tool


@pytest.mark.parametrize("body,refused", [
    # X and Y homed, but the first move comes before any G28 of Z.
    ("G28 X Y\nT2\nM109 T2 S220\nG1 X10 Y10 Z0.2 E1\nG28 Z\n", "'G1 X10 Y10 Z0.2 E1' moves the toolhead"),
    # A Z-only lift is still a move of an unhomed Z.
    ("G28 X Y\nT2\nM109 T2 S220\nG0 Z5 F10000\nG28 Z\nG1 X10 Y10 E1\n", "'G0 Z5 F10000' moves the toolhead"),
    # Z is never homed at all.
    ("G28 X Y\nT2\nM109 T2 S220\nG1 X10 Y10 E1\n", "'G1 X10 Y10 E1' moves the toolhead"),
    # An arc is a move too.
    ("G28 X Y\nT2\nM109 T2 S220\nG2 X10 Y10 I1 J1 E1\nG28 Z\n", "'G2 X10 Y10 I1 J1 E1' moves the toolhead"),
    # Offset-only arcs move even without an X/Y/Z endpoint word.
    ("G28 X Y\nT2\nM109 T2 S220\nG2 I1 J1\nG28 Z\n", "'G2 I1 J1' moves the toolhead"),
    # Klipper splits a classic command at each letter, so an exponent-looking offset is an R word
    # and an E word: still an arc, still a move.
    ("G28 X Y\nT2\nM109 T2 S220\nG2 R1e1\nG28 Z\n", "'G2 R1 E1' moves the toolhead"),
    ("G28 X Y\nT2\nM109 T2 S220\ng3i1e-1\nG28 Z\n", "'G3 I1 E-1' moves the toolhead"),
    # Signed and bare-point offsets, as float() reads them.
    ("G28 X Y\nT2\nM109 T2 S220\nG2 R+.5\nG28 Z\n", "'G2 R+.5' moves the toolhead"),
    # A Z_OFFSET word on a G28 of X and Y is not a Z home.
    ("G28 X Y Z_OFFSET=-0.07\nT2\nM109 T2 S220\nG1 X10 Y10 E1\n", "'G1 X10 Y10 E1' moves the toolhead"),
    # Klipper's reading: compact and lower-case commands are the same commands.
    ("g28 x y\nT2\nM109 T2 S220\ng1x10y10e1\ng28z\n", "'G1 X10 Y10 E1' moves the toolhead"),
])
def test_a_move_before_z_is_homed_is_refused(body, refused):
    problems = homing_refusals(u1_file(body))
    assert len(problems) == 1 and problems[0].startswith(refused), problems
    assert "before a G28 has homed Z" in problems[0]


@pytest.mark.parametrize("body", [
    "T2\nG28 X Y\nM109 T2 S220\nG28 Z\nG1 X10 Y10 E1\n",       # the head is selected, then X and Y home
    "G28 X\nT2\nG28 Y\nM109 T2 S220\nG28 Z\nG1 X10 Y10 E1\n",  # only X is homed when the head is selected
    "G28 Z\nT2\nG28 X Y\nM109 T2 S220\nG1 X10 Y10 E1\n",       # Z homed, X and Y not
    "G28 Z\nG1 X10 Y10 E1\nT2\nG28 X Y\nM109 T2 S220\n",       # first tool after the first XY move
])
def test_a_toolchange_before_x_and_y_are_homed_is_refused(body):
    problems = homing_refusals(u1_file(body))
    assert len(problems) == 1 and problems[0].startswith("T2 selects a toolhead before a G28 has homed X and Y")


def test_a_change_to_another_head_before_z_is_homed_is_refused():
    body = "G28 X Y\nT2\nM109 T2 S220\nT1\nM109 T1 S220\nG28 Z\nG1 X10 Y10 E1\n"
    problems = homing_refusals(u1_file(body))
    assert len(problems) == 1, problems
    assert problems[0].startswith("T1 changes to another toolhead before a G28 has homed Z")
    assert "Must home Z axis first" in problems[0]


@pytest.mark.parametrize("body", [
    SAFE,
    SAFE.replace("G28 X Y\n", "G28\n").replace("G28 Z I140 J140\n", ""),  # a bare G28 homes every axis
    SAFE.replace("G28 X Y\n", "G28 X0 Y0\n"),                             # axis words may carry a number
    SAFE.replace("G28 X Y\n", "G28 Y\nG28 X\n"),                          # one axis at a time
    SAFE.replace("T2\n", "T2\nT2\nT2\n"),                                 # Snapmaker's start repeats its head
    SAFE.replace("G28 X Y\n", "G1 E-0.8 F1800\nG1 F3000\nG28 X Y\n"),     # no X, Y or Z word: nothing unhomed moves
    SAFE + "T1\nM109 T1 S220\nG1 X20 Y20 E1\n",                           # a toolchange in the print, after homing
    SAFE.replace("G28 Z\n", "G28 Z Z_OFFSET -0.07\n"),                    # the High Temp Plate fine home
])
def test_safe_orders_are_not_refused(body):
    assert homing_refusals(u1_file(body)) == []


def test_comments_and_the_config_block_are_not_read_as_commands():
    body = "; G1 X1 Y1 before homing, in a comment\n" + SAFE
    text = u1_file(body) + "G1 X5 Y5 ; config text is not a move\n"
    assert homing_refusals(text) == []
    order = start_order.read(text)
    assert order.first_bed_move.line == "G1 X10 Y10 Z0.2 E1"


@pytest.mark.parametrize("name", REAL_FILES)
def test_real_snapmaker_orca_files_are_in_the_order_the_guard_requires(name):
    """Files Snapmaker's Orca wrote for a live U1 (2026-12-13): the rules must hold for all of them."""
    text = real_file(name)
    assert homing_refusals(text) == []
    assert start_order.preparation_problems(text, "Snapmaker U1") == []
    order = start_order.read(text)
    assert order.xy_home.line == "G28 X Y" and order.z_home.line == "G28 Z I140 J140"
    assert (order.xy_home.position < order.first_tool.position < order.z_home.position
            < order.plate_check.position < order.first_move.position < order.bed_mesh.position
            < order.first_bed_move.position)
    assert order.first_move.line == "G0 Z5 F10000"
    assert order.first_head_change is None  # the start only ever selects the printing head


@pytest.mark.parametrize("name", REAL_FILES)
def test_a_real_file_with_its_homing_removed_is_refused(name):
    text = "\n".join(line for line in real_file(name).splitlines() if not line.startswith("G28")) + "\n"
    problems = homing_refusals(text)
    assert any("'G0 Z5 F10000' moves the toolhead before a G28 has homed Z" in p for p in problems), problems
    assert any("selects a toolhead before a G28 has homed X and Y" in p for p in problems), problems


def _resolved_unified_start(tool=3):
    start = (u1_adapter.UNIFIED_START.replace("{total_layer_count}", "10")
             .replace("{bed_temperature_initial_layer_single}", "55").replace("{initial_extruder}", str(tool)))
    return "\n".join(line for line in start.splitlines() if "{" not in line and "[" not in line) + "\n"


def test_print_handys_own_u1_start_is_in_the_order_the_guard_requires():
    # The constant, with its placeholders resolved (the per-plate branches and the bracketed mesh line dropped).
    text = _resolved_unified_start() + "BED_MESH_CALIBRATE ADAPTIVE=0\nG1 X100 Y100 Z0.2 E1\n"
    assert start_order.homing_problems(text, "Snapmaker U1") == []
    order = start_order.read(text)
    assert order.xy_home.position < order.first_tool.position < order.z_home.position < order.plate_check.position
    assert order.first_move.line == "G0 Z5 F10000" and order.first_move.position > order.z_home.position


@pytest.mark.parametrize("remove,missing", [
    ("G28 Z", "Z homing (a G28 that homes Z) does not run before"),
    ("DETECT_BED_PLATE", "the build plate check (DETECT_BED_PLATE) does not run before"),
    ("BED_MESH_CALIBRATE", "the bed mesh (BED_MESH_CALIBRATE) does not run before"),
])
def test_preparation_names_each_step_missing_before_the_print_begins(remove, missing):
    text = "\n".join(line for line in real_file("petg_t0_orca242.gcode").splitlines()
                     if not line.startswith(remove)) + "\n"
    problems = start_order.preparation_problems(text, "Snapmaker U1")
    assert any(p.startswith(missing) and "where the print begins" in p for p in problems), problems
    assert not any(p.startswith(other) for p in problems
                   for other in ("Z homing", "the build plate check", "the bed mesh") if not missing.startswith(other))


def test_preparation_refuses_a_step_that_runs_after_the_first_move_across_the_bed():
    lines = real_file("petg_t0_orca242.gcode").splitlines()
    mesh = next(line for line in lines if line.startswith("BED_MESH_CALIBRATE"))
    prime = next(line for line in lines if line.startswith("G0 X10 Y3 Z2"))
    lines.remove(mesh)
    lines.insert(lines.index(prime) + 1, mesh)
    problems = start_order.preparation_problems("\n".join(lines) + "\n", "Snapmaker U1")
    assert problems == ["the bed mesh (BED_MESH_CALIBRATE) does not run before 'G0 X10 Y3 Z2 F18000', "
                        "where the print begins"]


def test_preparation_refuses_a_change_of_head_before_the_bed_mesh():
    lines = real_file("four_tool_pla_orca242.gcode").splitlines()
    lines.insert(lines.index(next(line for line in lines if line.startswith("BED_MESH_CALIBRATE"))), "T0")
    problems = start_order.preparation_problems("\n".join(lines) + "\n", "Snapmaker U1")
    assert problems == ["the bed mesh (BED_MESH_CALIBRATE) does not run before 'T0', where the print begins"]


def test_the_read_stops_at_the_first_move_across_the_bed(monkeypatch):
    """A large print costs only its start: nothing after the first move across the bed is read."""
    seen = []
    spaced = start_order._spaced
    monkeypatch.setattr(start_order, "_spaced", lambda line: seen.append(line) or spaced(line))
    start_order.read(u1_file(SAFE + "G1 X1 Y1 E1\n" * 1000))
    assert seen[-1] == "G1 X10 Y10 Z0.2 E1" and len(seen) < 20


def test_a_file_that_is_not_a_native_u1_file_keeps_the_old_guard_unchanged(monkeypatch):
    # No bare PRINT_START and no SM_PRINT_* line: the homing order is not judged, as before.
    monkeypatch.setattr(start_order, "homing_problems", _must_not_run)
    assert homing_refusals("T2\nG1 X10 Y10 E1\n") == []


def _must_not_run(*args, **kwargs):
    raise AssertionError("the U1 homing order check ran outside a native U1 file")


NO_HOMING = "PRINT_START\nM140 S55\nT2\nM109 T2 S220\nG1 Z0.49 F600\nG1 X10 Y10 E1\nPRINT_END\n"


@pytest.mark.parametrize("family", sorted(set(printers.MODELS) - {"snapmaker.u1"}))
def test_no_other_printers_guard_runs_the_u1_homing_order_check(family, monkeypatch):
    """The AD5X and every other printer answer the file the U1 refuses exactly as they did before."""
    monkeypatch.setattr(start_order, "homing_problems", _must_not_run)
    monkeypatch.setattr(start_order, "read", _must_not_run)
    try:
        problems = adapter_for(family).gcode_problems(NO_HOMING)
    except AssertionError:
        raise
    except Exception:  # noqa: BLE001 - a guard that needs facts this test does not install is not the U1's
        return
    assert not any(HOMING in problem for problem in problems), problems


def test_the_ad5x_guards_do_not_refuse_for_u1_homing_order():
    for family in ("flashforge.ad5x", "flashforge_stock.ad5x"):
        problems = adapter_for(family).gcode_problems(NO_HOMING)
        assert not any(HOMING in problem or "Must home Z" in problem for problem in problems), problems
    assert homing_refusals(NO_HOMING + "; CONFIG_BLOCK_START\n" + NATIVE_CONFIG)


def test_the_launch_check_refuses_a_file_with_no_homing_and_passes_the_same_file_homed(tmp_path):
    """Through verify_gcode, the check print-now runs before an upload."""
    unhomed = "PRINT_START\nM140 S60\nM190 S60\nT0\nM104 S220\nM109 S220\nG90\nM83\nG92 E0\n"
    refusal = launch_refusal(tmp_path, launch_file(start=unhomed))
    assert "moves the toolhead before a G28 has homed Z" in refusal
    assert "T0 selects a toolhead before a G28 has homed X and Y" in refusal
    homed = unhomed.replace("T0\n", "G28 X Y\nT0\n").replace("G90\n", "G28 Z\nG90\n")
    assert launch_verify(tmp_path, launch_file(start=homed)) is True
