"""Offline half of #2230 section 1, P10/P11 and P13/P14: the U1 head-change reader and checks on fixture G-code.

tests/slicer/test_u1_head_changes_real.py runs the same functions on what the pinned real Orca writes. Here
they read Snapmaker's own Orca files (tests/printers/fixtures/u1_native), pass a correct file, and name what
is wrong in a broken one, so a pass on the real slice is not an empty one.
"""
import math
import re

import pytest

from tests.slicer import u1_head_changes as u1

CONFIG = """; EXECUTABLE_BLOCK_END
; CONFIG_BLOCK_START
; nozzle_temperature = 220,225,230,235
; nozzle_temperature_initial_layer = 220,225,230,235
; outer_wall_line_width = 0
; CONFIG_BLOCK_END
"""
START = """PRINT_START
G28
T0
M109 S220 T0
SM_PRINT_PREEXTRUDE_FILAMENT INDEX=0
G90
M83
"""
END = "G1 E-.8 F1800\nPRINT_END\nTIMELAPSE_STOP\nM73 P100 R0\n"


def square(name, x, y, width, depth, z=0.2):
    """One labelled square of outer wall at (x, y), its path half a 0.42 mm line inside the surface."""
    x0, y0, x1, y1 = x + 0.21, y + 0.21, x + width - 0.21, y + depth - 0.21
    return (f"; printing object {name}\nG1 X{x0} Y{y0} Z{z} F7200\n;TYPE:Outer wall\n"
            f"G1 X{x1} Y{y0} E1\nG1 X{x1} Y{y1} E1\nG1 X{x0} Y{y1} E1\nG1 X{x0} Y{y0} E1\n"
            f"; stop printing object {name}\n")


def change(head, target):
    return (f"G91\nG1 Z1.5 F600\nG90\nM109 S{target} T{head}\nM400\nT{head}\n"
            f"SM_PRINT_PREEXTRUDE_FILAMENT INDEX={head}\nG90\nM109 S{target} T{head}\n")


def two_heads(changed=None, end=END):
    return (START + square("A", 10, 10, 20, 30) + (change(1, 225) if changed is None else changed)
            + square("B", 60, 10, 25, 15) + end + CONFIG)


def problems(text, heads=(0, 1)):
    reading = u1.read(text)
    return (u1.head_problems(reading, heads) + u1.change_problems(reading, u1.sliced_temperatures(text))
            + u1.end_problems(reading) + u1.foreign_problems(reading, u1.reference_vocabulary())
            + [f"T{each.head} is not primed" for each in u1.unprimed_changes(reading)])


def test_snapmakers_four_tool_file_is_read_as_three_waited_and_primed_changes():
    text = (u1.REFERENCES / "four_tool_pla_orca242.gcode").read_text(encoding="utf-8")
    reading = u1.read(text)
    assert reading.initial_head == 2
    assert [(each.previous, each.head) for each in reading.changes] == [(2, 1), (1, 3), (3, 0)]
    assert all(each.waited_before == each.waited_after == 220 for each in reading.changes)
    assert all(each.primed == (u1.PRE_EXTRUDE,) and each.other_heads == () for each in reading.changes)
    assert u1.change_problems(reading, u1.sliced_temperatures(text)) == []
    # The fixture keeps the commands of each change and drops the printing between them, and says so here.
    assert any("prints nothing before the next head" in problem for problem in u1.head_problems(reading, range(4)))


@pytest.mark.parametrize("name,head", [("benchy_t1_orca251", 1), ("petg_t0_orca242", 0),
                                       ("single_filament_t0_orca251", 0)])
def test_snapmakers_one_tool_files_pass_every_check(name, head):
    text = (u1.REFERENCES / f"{name}.gcode").read_text(encoding="utf-8")
    assert problems(text, [head]) == []


def test_a_correct_two_head_file_passes_every_check():
    text = two_heads()
    assert problems(text) == []
    assert u1.part_problems(u1.read(text), [(20, 30, 0.2, 0), (25, 15, 0.2, 1)],
                            wall_width=u1.outer_wall_width(text)) == []


@pytest.mark.parametrize("changed,needle", [
    (change(1, 225).replace("SM_PRINT_PREEXTRUDE_FILAMENT INDEX=1\n", ""), "T1 is not primed"),
    (change(1, 225).replace("INDEX=1", "INDEX=2"), "names T2"),
    (change(1, 220), "selected at 220 C, not its sliced 225 C"),
    (change(1, 225).replace("M109", "M104"), "before an M109 has waited"),
    (change(1, 225).replace("G90\nM109 S225 T1\n", "G90\n"), "no M109 waits for the head between"),
    (change(2, 230), "the job was given T0, T1"),
    ("", "the file prints with T0;"),
    ("CHANGE_ZCOLOR SLOT=2\n" + change(1, 225), "CHANGE_ZCOLOR is the AD5X's"),
    ("; zmod_color_data = 1\n" + change(1, 225), "Print Handy writes only into AD5X files"),
    ("MOVE_SOMEWHERE\n" + change(1, 225), "MOVE_SOMEWHERE is not a command of any Snapmaker U1"),
])
def test_a_broken_change_is_named(changed, needle):
    found = problems(two_heads(changed))
    assert any(needle in problem for problem in found), found


@pytest.mark.parametrize("end,needle", [
    (END.replace("PRINT_END\n", ""), "one bare PRINT_END"),
    (END.replace("PRINT_END", "PRINT_END PARK=1"), "one bare PRINT_END"),
    ("T0\n" + END, "selects a head after the last printed move"),
    ("M104 S200 T0\n" + END, "heats a nozzle after the last printed move"),
    (END + "G28\n", "follows PRINT_END"),
])
def test_a_broken_end_is_named(end, needle):
    found = problems(two_heads(end=end))
    assert any(needle in problem for problem in found), found


def test_a_change_back_to_the_start_head_needs_no_prime_only_when_the_start_primed_it():
    back = change(0, 220).replace("SM_PRINT_PREEXTRUDE_FILAMENT INDEX=0\n", "")
    text = two_heads(end=back + square("C", 100, 10, 20, 20) + END)
    assert problems(text) == []
    unprimed = text.replace("SM_PRINT_PREEXTRUDE_FILAMENT INDEX=0\n", "")
    assert problems(unprimed) == ["T0 is not primed"]


@pytest.mark.parametrize("expected,needle", [
    ([(20, 30, 0.2, 0)], "matches no expected part"),
    ([(20, 30, 0.2, 0), (25, 15, 0.2, 1), (9, 9, 0.2, 1)], "no printed object is a 9 x 9"),
    ([(20.4, 30.6, 0.2, 0), (25, 15, 0.2, 1)], "no printed object is a 20.4 x 30.6"),
    ([(20, 30, 0.2, 1), (25, 15, 0.2, 0)], "part on T1"),
    ([(20, 30, 0.6, 0), (25, 15, 0.2, 1)], "20 x 30 x 0.6"),
])
def test_a_missing_extra_rescaled_or_wrong_head_part_is_named(expected, needle):
    text = two_heads()
    found = u1.part_problems(u1.read(text), expected, wall_width=u1.outer_wall_width(text))
    assert any(needle in problem for problem in found), found


@pytest.mark.parametrize("bad", ["M109 Shot T1\n", "M109 S225 T1.5\n", "SM_PRINT_PREEXTRUDE_FILAMENT INDEX=one\n",
                                 "G1 Xabc E1\n"])
def test_a_value_the_reader_cannot_follow_is_an_error_not_a_pass(bad):
    with pytest.raises(ValueError):
        u1.read(two_heads(bad + change(1, 225)))


@pytest.mark.parametrize("line", ["", "; outer_wall_line_width = 105%\n", "; outer_wall_line_width = nan\n"])
def test_an_unreadable_wall_width_is_an_error(line):
    with pytest.raises(ValueError):
        u1.outer_wall_width(two_heads().replace("; outer_wall_line_width = 0\n", line))


# --- P10/P11: what each head is given and really prints with ------------------------------------------------

FILAMENTS = """; filament_type = PETG;"PETG Pro";PETG;PETG
; filament_flow_ratio = 0.95,0.874,1,1
; filament_density = 1.21,1.29,1.24,1.24
; filament used [mm] = 100.00, 200.00, 0.00, 0.00
; filament used [cm3] = 0.24, 0.48, 0.00, 0.00
; filament used [g] = 0.29, 0.62, 0.00, 0.00
"""


def walls(name, x, flow):
    """Two layers of a 20 mm square whose upper walls push the filament of a 0.42 x 0.2 mm line at this flow."""
    line = 0.2 * (0.42 - 0.2 * (1 - math.pi / 4)) / (math.pi * 0.875 ** 2) * (20 - 0.42) * flow
    return square(name, x, 10, 20, 20) + square(name, x, 10, 20, 20, z=0.4).replace(" E1", f" E{line:.5f}")


def test_each_heads_settings_usage_targets_and_printed_flow_are_read_apart():
    text = START + walls("A", 10, 0.95) + change(1, 225) + walls("B", 60, 0.874) + END + CONFIG + FILAMENTS
    reading, found = u1.read(text), u1.head_settings(text)
    assert found[0] == ("PETG", 220, 220, 0.95, 1.21) and found[1] == ("PETG Pro", 225, 225, 0.874, 1.29)
    assert u1.printing_targets(reading) == {0: {220}, 1: {225}}
    assert u1.filament_usage(text, reading)[1] == (200, 0.48, 0.62)
    for head, flow in ((0, 0.95), (1, 0.874)):
        assert u1.printed_flow(reading, head, wall_width=0.42, layer_height=0.2) == pytest.approx(flow, rel=1e-3)


def test_a_wall_side_that_starts_after_a_macro_is_left_out_of_both_volume_and_length():
    # As Orca writes it: the macro comes between the travel and the loop's first side.
    text = START + walls("A", 10, 0.874).replace(";TYPE:", "SET_VELOCITY_LIMIT ACCEL=300\n;TYPE:") + END
    assert u1.printed_flow(u1.read(text), 0, wall_width=0.42, layer_height=0.2) == pytest.approx(0.874, rel=1e-3)


def test_a_wall_side_right_after_a_macro_is_not_measured_from_the_position_before_it():
    # The first side pushes ten times its filament: measured from the old position it would change the flow.
    text = START + walls("A", 10, 0.874) + END
    upper = text.rindex(";TYPE:Outer wall\n")
    first_side = re.sub(r" E(\S+)", lambda found: f" E{float(found[1]) * 10}", text[upper:], count=1)
    text = text[:upper] + "SET_VELOCITY_LIMIT ACCEL=300\n" + first_side
    assert u1.printed_flow(u1.read(text), 0, wall_width=0.42, layer_height=0.2) == pytest.approx(0.874, rel=1e-3)


def test_a_wall_printed_with_arcs_is_not_measured():
    text = START + walls("A", 10, 1).replace("G1 X29.79 Y29.79 E", "G3 X29.79 Y29.79 I0 J9 E") + END
    with pytest.raises(ValueError, match="cannot be measured"):
        u1.printed_flow(u1.read(text), 0, wall_width=0.42, layer_height=0.2)


def test_a_head_printing_at_another_heads_temperature_is_seen():
    assert u1.printing_targets(u1.read(two_heads(change(1, 220)))) == {0: {220}, 1: {220}}


@pytest.mark.parametrize("changed", [change(1, 225).replace("M109", "M104"), "T1\n", change(1, 225) + "M104 S200 T1\n"])
def test_a_head_that_prints_without_waiting_for_its_target_is_an_error(changed):
    with pytest.raises(ValueError, match="T1 prints before an M109"):
        u1.printing_targets(u1.read(two_heads(changed)))


def test_one_reported_usage_belongs_to_the_only_printing_head():
    text = START + square("A", 10, 10, 20, 20) + END + "".join(
        f"; filament used [{unit}] = 1.5\n" for unit in ("mm", "cm3", "g"))
    assert u1.filament_usage(text, u1.read(text)) == {0: (1.5, 1.5, 1.5), 1: (0, 0, 0), 2: (0, 0, 0), 3: (0, 0, 0)}


@pytest.mark.parametrize("line,bad", [("; filament_flow_ratio = 0.95,0.874,1,1\n", "; filament_flow_ratio = 0.95,1\n"),
                                      ("; filament_density = 1.21,1.29,1.24,1.24\n", ""),
                                      ('PETG;"PETG Pro";PETG;PETG', "PETG;PETG")])
def test_settings_that_do_not_cover_every_head_are_an_error(line, bad):
    text = two_heads() + FILAMENTS
    assert line in text and u1.head_settings(text)
    with pytest.raises(ValueError, match="one value per head"):
        u1.head_settings(text.replace(line, bad))


@pytest.mark.parametrize("bad", ["", "; filament used [g] = 0.29, 0.62\n", "; filament used [g] = 0.91\n",
                                 "; filament used [g] = 1, 1, 0, 0\n" * 2])
def test_usage_that_does_not_cover_every_head_is_an_error(bad):
    text = (two_heads() + FILAMENTS).replace("; filament used [g] = 0.29, 0.62, 0.00, 0.00\n", bad)
    with pytest.raises(ValueError, match="filament used"):
        u1.filament_usage(text, u1.read(text))


def test_a_head_with_only_a_first_layer_has_no_measured_flow():
    with pytest.raises(ValueError, match="no measurable outer wall above its first layer"):
        u1.printed_flow(u1.read(two_heads()), 0, wall_width=0.42, layer_height=0.2)
