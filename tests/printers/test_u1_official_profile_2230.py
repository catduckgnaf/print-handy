"""The U1's start, end and head-change G-code against OrcaSlicer's Snapmaker U1 profile (#2230 section 2).

tests/printers/fixtures/u1_official/orcaslicer_2.5.4.json is a verbatim copy of the profile's G-code with
its commit. Every difference Print Handy has is written out below, so an edit on either side fails here
until this list (and docs/SNAPMAKER.md, which explains each one) is changed on purpose. That the copy is
what the pinned OrcaSlicer ships is checked in tests/slicer/test_u1_official_profile_real.py.

This compares text. It does not say what a U1 does with it: docs/SNAPMAKER.md does, from Snapmaker's
published firmware source.
"""
import json
import re
from pathlib import Path

import pytest

from print_handy.printers import get
from print_handy.printers.snapmaker import guard

OFFICIAL = json.loads((Path(__file__).parent / "fixtures" / "u1_official" / "orcaslicer_2.5.4.json")
                      .read_text(encoding="utf-8"))
GCODE = OFFICIAL["gcode"]

# Left out of the start: the per-head preparation, and the reset of the 140 C it leaves on the heads.
PER_HEAD_BLOCK = [
    "SM_PRINT_CHECK_SWITCH_EXTRUDER",
    "SM_PRINT_EXTRUDER_PREHEAT EXTRUDER=1 TEMP=140",
    "SM_PRINT_AUTO_FEED EXTRUDER=0",
    "SM_PRINT_FLOW_CALIBRATE EXTRUDER=0",
    "SM_PRINT_EXTRUDER_PREHEAT EXTRUDER=2 TEMP=140",
    "SM_PRINT_AUTO_FEED EXTRUDER=1",
    "SM_PRINT_FLOW_CALIBRATE EXTRUDER=1",
    "SM_PRINT_EXTRUDER_PREHEAT EXTRUDER=3 TEMP=140",
    "SM_PRINT_AUTO_FEED EXTRUDER=2",
    "SM_PRINT_FLOW_CALIBRATE EXTRUDER=2",
    "SM_PRINT_AUTO_FEED EXTRUDER=3",
    "SM_PRINT_FLOW_CALIBRATE EXTRUDER=3",
    "M104 S0 T0 A0",
    "M104 S0 T1 A0",
    "M104 S0 T2 A0",
    "M104 S0 T3 A0",
]

# Left out of the end: the lift that only a "by object" print runs.
BY_OBJECT_LIFT = [
    '{if print_sequence == "by object"}',
    "{",
    "local move_z = max_print_height;",
    "if max_layer_z < ((max_print_height - z_offset) - 2) then",
    "move_z = z_offset + min(((max_layer_z - z_offset) + 2), max_print_height);",
    "endif",
    "}",
    "G91",
    "G1 X2 Y2 Z1 F24000",
    "G90",
    "G1 Z{move_z} F600",
    "{endif}",
]

# The head change is a program on both sides, so the parts are listed in order. Both follow the same order:
# lift, travel speed, wait, M400, select, pre-extrude, G90.
OFFICIAL_CHANGE = [
    "local move_z = 1.5;",                          # ours: at most the room left under the height limit
    "local max_speed_toolchange = 350.0;",
    "position[2] = position[2] + 2.0;",             # ours: the lift that was made
    'if print_sequence == "by object" then',        # ours: left out
    '"G91\nG1 Z" + move_z + " F600\nG90\n";',
    '"G1 F" + (speed_toolchange * 60) + "\n";',
    "if wait_for_extruder_temp and not((layer_num < 0) and (next_extruder == initial_tool)) then",  # ours: always
    '"M109 S" + first_layer_temperature[next_extruder] + " T" + next_extruder',
    '"M109 S" + temperature[next_extruder] + " T" + next_extruder',
    '"M400" + "\n";',
    '"T" + next_extruder + "\n";',
    'if filament_type[next_extruder] == "PVA" then\n"SET_VELOCITY_LIMIT ACCEL=3000\n";',  # ours: left out
    "if previous_extruder != next_extruder and initial_extruder != next_extruder then",
    '"SM_PRINT_PREEXTRUDE_FILAMENT INDEX=" + next_extruder',
    '"G90\n";',
]
OUR_CHANGE = """\
{
local lift_z = max(0.0, min(1.5, max_print_height - position[2]));
position[2] = position[2] + lift_z;
"G91\\nG1 Z" + lift_z + " F600\\nG90\\n";
"G1 F" + (min(travel_speed, 350.0) * 60);
}
M109 S{new_filament_temp} T{next_extruder}
M400
T{next_extruder}
{if previous_extruder != next_extruder and initial_extruder != next_extruder}SM_PRINT_PREEXTRUDE_FILAMENT INDEX={next_extruder}
{endif}G90
M109 S{new_filament_temp} T{next_extruder}""".splitlines()

# The profile's G-code between layers and at a pause. The U1 template sets none of the three.
OFFICIAL_LAYERS_AND_PAUSE = {
    "before_layer_change_gcode": ["G92 E0", "TIMELAPSE_TAKE_FRAME", "DEFECT_DETECTION_DETECT"],
    "layer_change_gcode": ["SET_PRINT_STATS_INFO TOTAL_LAYER={total_layer_count} CURRENT_LAYER={layer_num+1}"],
    "machine_pause_gcode": ["M600"],
}


def _lines(text):
    """The lines that do something: no blank lines, no comment lines, no padding."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith(";")]


def _without(lines, block):
    """lines with one contiguous run of block taken out; the block must be there exactly once."""
    at = [i for i in range(len(lines)) if lines[i:i + len(block)] == block]
    assert len(at) == 1, f"the listed difference is in the official text {len(at)} times, not once: {block[0]!r}"
    return lines[:at[0]] + lines[at[0] + len(block):]


def _date(key):
    return re.search(r"date: (\d{8})", GCODE[key]).group(1)


@pytest.fixture
def u1():
    return get("snapmaker.u1")


@pytest.fixture
def machine(u1):
    return json.loads((u1.templates_dir() / "machine.json").read_text(encoding="utf-8"))


def test_the_start_is_the_official_start_without_the_per_head_block(u1, machine):
    ours = _lines(u1.machine_start_gcode(machine["machine_start_gcode"]))
    assert ours == _without(_lines(GCODE["machine_start_gcode"]), PER_HEAD_BLOCK)


def test_the_end_is_the_official_end_without_the_by_object_lift(u1, machine):
    ours = _lines(u1.machine_end_gcode(machine["machine_end_gcode"]))
    assert ours == _without(_lines(GCODE["machine_end_gcode"]), BY_OBJECT_LIFT)


def test_the_head_change_differs_from_the_official_one_only_as_listed(machine):
    official, at = GCODE["change_filament_gcode"], 0
    for part in OFFICIAL_CHANGE:
        found = official.find(part, at)
        assert found >= 0, f"the official head change no longer has, in this order: {part!r}"
        at = found + len(part)
    assert _lines(machine["change_filament_gcode"]) == OUR_CHANGE


def test_the_layer_and_pause_gcode_the_template_leaves_out_is_listed(machine):
    for key, official in OFFICIAL_LAYERS_AND_PAUSE.items():
        assert _lines(GCODE[key]) == official
        assert key not in machine, f"the template now sets {key}: compare it here and in docs/SNAPMAKER.md"


def test_the_template_and_the_docs_name_the_source_they_were_compared_with(machine):
    from print_handy import settings
    source = OFFICIAL["source"]
    dates = [_date(key) for key in ("machine_start_gcode", "machine_end_gcode", "change_filament_gcode")]
    docs = (settings.ROOT / "docs" / "SNAPMAKER.md").read_text(encoding="utf-8")
    for where in (machine["printer_notes"], docs):
        for fact in (source["release"], source["commit"][:12], source["commit_date"], *dates):
            assert fact in where
    assert OFFICIAL["snapmaker_fork"]["commit"][:12] in docs


def test_the_source_note_does_not_read_as_gcode_to_the_guard(u1, machine):
    # Orca copies printer_notes into the file's config block, which the guard also reads.
    note = f"; printer_notes = {machine['printer_notes']}\n"
    native = "PRINT_START\nPRINT_END\n"
    assert "\n" not in machine["printer_notes"]
    assert guard.gcode_problems(native + note, u1) == guard.gcode_problems(native, u1)


def test_every_nozzle_the_u1_supports_has_an_official_profile_with_this_gcode(u1):
    supported = {f"{size:g}" for size in get("snapmaker.u1").model.supported_nozzle_sizes}
    assert supported == {"0.4"}
    assert supported <= set(OFFICIAL["nozzles_with_this_gcode"])
