"""Offline half of #2230 section 1, P13/P14: the U1 head-change reader and checks on fixture G-code.

tests/slicer/test_u1_head_changes_real.py runs the same functions on what the pinned real Orca writes. Here
they read Snapmaker's own Orca files (tests/printers/fixtures/u1_native), pass a correct file, and name what
is wrong in a broken one, so a pass on the real slice is not an empty one.
"""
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
