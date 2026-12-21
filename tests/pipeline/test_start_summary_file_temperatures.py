"""The start summary reads the used toolhead's targets from the file when the start macro takes none.

Seen live: a U1 job on toolhead 2 of four (native PRINT_START, no arguments;
the file heats with M190/M109) printed "targets nozzle unknown C, bed unknown C"
and "source: unknown" although the slice had resolved 220 C / 50 C.
"""
from print_handy.launch import gates as launch_gates
from print_handy.launch import print_now as launch_print_now

U1_TEXT = "\n".join([
    "; HEADER_BLOCK_START",
    "PRINT_START",
    "M140 S50",
    "G28 X Y",
    "T1",
    "M190 S50",
    "M109 S220",
    "G1 X10 Y10 E2 F1200",
    "PRINT_END",
    "; CONFIG_BLOCK_START",
    "; nozzle_temperature = 205,215,225,235",
    "; nozzle_temperature_initial_layer = 200,220,230,240",
    "",
])


def test_start_temperature_targets_reads_the_first_selected_toolhead_and_bed():
    assert launch_gates.start_temperature_targets(U1_TEXT) == (220.0, 50.0)
    single = "PRINT_START\nM140 S60\nM109 S210\n; nozzle_temperature_initial_layer = 210\n"
    assert launch_gates.start_temperature_targets(single) == (210.0, 60.0)
    assert launch_gates.start_temperature_targets("PRINT_START\nG1 X1\n") == (None, None)


def test_u1_job_details_show_the_used_toolhead_targets_and_word_missing_values():
    hardware = {"spool": {"material": "PLA"}}
    txt = launch_print_now.job_details(
        {"title": "Silk job"}, hardware=hardware, nozzle_mm=0.4,
        selection={"slot": 2, "color": "Gold", "material": "Silk PLA"},
        settings=launch_gates.start_print_settings(U1_TEXT), gcode_text=U1_TEXT)
    assert "Stock nozzle: 0.4 mm; targets nozzle 220 C, bed 50 C" in txt
    assert "- Temperature material: Silk PLA; source not recorded" in txt
    assert "unknown C" not in txt and "source: unknown" not in txt


def test_macro_arguments_still_win_and_missing_targets_are_worded():
    macro = "START_PRINT EXTRUDER_TEMP=215 BED_TEMP=55\nM190 S70\n"
    txt = launch_print_now.job_details({"title": "X"}, settings=launch_gates.start_print_settings(macro),
                                       gcode_text=macro)
    assert "targets nozzle 215 C, bed 55 C" in txt
    bare = launch_print_now.job_details({"title": "X"})
    assert "targets not found in the file" in bare and "unknown C" not in bare


def test_explicit_m109_names_the_nozzle_when_the_slicer_config_is_absent():
    # Review of #2244: a file with M109 but no nozzle_temperature keys still states its target.
    from print_handy.launch.gates import start_temperature_targets
    text = "PRINT_START\nM190 S55\nT1\nM109 S200 T0\nM109 S215 T1\nG1 X1 Y1\n"
    assert start_temperature_targets(text) == (215.0, 55.0)
    assert start_temperature_targets("M104 S0\nM109 S230\nM140 S60\n") == (230.0, 60.0)


def test_unqualified_heat_line_belongs_to_the_tool_active_at_that_line():
    # Review of #2244: an unqualified M109 before T1 is toolhead 0's target, not toolhead 1's.
    from print_handy.launch.gates import start_temperature_targets
    text = "M109 S200\nT1\nM109 S215\nM140 S60\n"
    assert start_temperature_targets(text) == (215.0, 60.0)
    assert start_temperature_targets("T1\nM109 S190 T0\nM104 S205\nM190 S50\n") == (205.0, 50.0)
