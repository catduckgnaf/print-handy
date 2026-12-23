"""Offline tests for the Snapmaker U1. No printer, network or slicer."""

import os
import pytest

from print_handy import printers
from print_handy.core.filament_color import normalize_hex
from print_handy.printers.base import MultiColorUnsupported
from print_handy.printers.snapmaker import facts

from .test_adapters import adapter_for


def test_u1_is_a_four_tool_changer():
    model = printers.MODELS["snapmaker.u1"]
    assert model.vendor is printers.VENDORS["snapmaker"]
    assert model.label == "Snapmaker U1"
    assert model.generated_templates is False
    defaults = model.defaults()["printer"]
    assert defaults["bed_mm"] == [270.0, 270.0]
    assert defaults["max_print_height_mm"] == 270.0
    assert defaults["filament_slots"] == 1
    assert defaults["tool_count"] == 4
    assert defaults["firmware"] == "Klipper"
    for fact in facts.U1.values():
        assert fact.verified is False
        assert fact.source == "SNAPMAKER"


def test_u1_generated_start_uses_the_native_macro_and_waits_for_real_targets():
    # Snapmaker's own U1 start (#2200): only slicer setup lines before a bare PRINT_START, the bed
    # awaited before the fine Z home, the printing head selected and awaited before it extrudes.
    adapter = adapter_for("snapmaker.u1")
    lines = adapter.machine_start_gcode("ignored").splitlines()
    assert lines[:3] == ["SET_PRINT_AUTO_BED_LEVELING ENABLE=1", "SET_TIME_LAPSE_CAMERA ENABLE=1", "PRINT_START"]
    assert "T{initial_extruder}" in lines
    assert lines.index("M190 S{bed_temperature_initial_layer_single}") < lines.index("G28 Z")
    assert lines.index("M109 S{nozzle_temperature_initial_layer[initial_extruder]}") < lines.index(
        "G1 X185 E15 F360")
    assert adapter.start_plan(60, 210, tool=2) == [
        "PRINT_START", "M140 S60", "G28 X Y", "T2", "G28 Z I140 J140", "DETECT_BED_PLATE", "M190 S60",
        "G28 Z", "BED_MESH_CALIBRATE", "M109 S210"]


def test_tool_mapping_keeps_each_tool_on_its_own_head():
    adapter = adapter_for("snapmaker.u1")
    assert adapter.multi_tool is True
    assert (adapter.slot_count, adapter.multi_slot) == (4, False)
    assert adapter.normalize_tool_mapping({"0": 1, "1": 2, "2": 3, "3": 4}, {}) == {
        "0": 1, "1": 2, "2": 3, "3": 4}
    with pytest.raises(MultiColorUnsupported, match="toolhead 1"):
        adapter.normalize_tool_mapping({"0": 2}, {})
    with pytest.raises(MultiColorUnsupported, match="T4"):
        adapter.normalize_tool_mapping({"4": 5}, {})


def test_guard_refuses_foreign_start_and_over_limit_heat():
    adapter = adapter_for("snapmaker.u1")
    assert any("takes no arguments" in p for p in adapter.gcode_problems("PRINT_START BED=60 HOTEND=210\n"))
    foreign = adapter.gcode_problems("START_PRINT BED_TEMP=60\n")
    assert foreign and "START_PRINT" in foreign[0]
    hot = adapter.gcode_problems("M104 S310\nM140 S110\n")
    assert any("M104" in line for line in hot)
    assert any("M140" in line for line in hot)


def test_guard_treats_bed_mesh_commands_as_foreign_like_the_other_klipper_family_guards():
    # Consistency, not a claim about Klipper: qidi, creality and elegoo refuse the same markers.
    from print_handy.printers.qidi import guard as qidi_guard
    from print_handy.printers.snapmaker import guard
    assert {"BED_MESH_CALIBRATE", "BED_MESH_PROFILE"} <= set(guard.FOREIGN_MARKERS)
    assert set(guard.FOREIGN_MARKERS) <= set(qidi_guard.FOREIGN_MARKERS) | {"PRINT_START"}
    adapter = adapter_for("snapmaker.u1")
    assert any("BED_MESH_CALIBRATE" in p for p in adapter.gcode_problems("BED_MESH_CALIBRATE\n"))


def test_u1_is_in_the_web_ui_printer_picker_and_matches_the_registry_label():
    from print_handy.webui.catalog import choices_for, field_by_id
    assert "snapmaker.u1" in choices_for(field_by_id("printer.model"))


def test_doubled_hash_color_matches_a_plain_hex():
    assert normalize_hex("##aabbcc") == "AABBCC"
    assert normalize_hex("#AABBCC") == normalize_hex("aabbcc")
    assert normalize_hex("#abc") == "AABBCC"  # #RGB is a hex color now


def test_u1_templates_carry_the_fields_the_slicing_pipeline_reads():
    # orca_adapter.slice_model reads process['brim_type'] unconditionally and
    # falls back to filament['filament_colour'] when no spool color is recorded;
    # every other shipped template carries both fields (P1-119).
    import json
    templates = adapter_for("snapmaker.u1").templates_dir()
    process = json.loads((templates / "process.json").read_text())
    filament = json.loads((templates / "filament.json").read_text())
    assert process["brim_type"] == "outer_only"
    assert filament["filament_colour"] == ["#FFFFFF"]


def test_u1_profile_matches_effective_orca_settings():
    import json

    from print_handy.core.slice_guard import post_slice

    templates = adapter_for("snapmaker.u1").templates_dir()
    machine = json.loads((templates / "machine.json").read_text())
    filament = json.loads((templates / "filament.json").read_text())
    gcode = ("; print_settings_id = 0.20mm Standard @Snapmaker U1\n"
             "; printer_settings_id = Snapmaker U1 0.4 nozzle\n"
             "G1 X10 Y10 Z0.2\n")
    result = post_slice(gcode, templates=templates, bed=(270, 270), filament_slots=4)
    assert not any("Foreign effective setting" in problem for problem in result.blocked)
    assert machine["z_hop_types"] == ["Normal Lift"] * 4
    assert filament["filament_z_hop_types"] == ["Normal Lift"]
    unsafe = post_slice(gcode + "; z_hop_types = Slope Lift\n",
                        templates=templates, bed=(270, 270), filament_slots=4)
    assert any("only Normal Lift" in problem for problem in unsafe.blocked)


def test_u1_slice_model_preparation_completes_without_a_spool_color(tmp_path):
    # An actual slice_model preparation for the U1, with the slicer faked:
    # before P1-119 this raised KeyError('brim_type') before Orca ever ran,
    # and KeyError('filament_colour') once brim_type existed.
    import copy
    import json
    from pathlib import Path
    from unittest import mock

    from print_handy.core import model_job, orca_adapter, slice_guard

    adapter = adapter_for("snapmaker.u1")
    hardware = Path(__file__).parent.parent / "pipeline" / "fixtures" / "printer_hardware.json"
    with mock.patch.object(model_job.printer_state, "STATE_ROOT", str(tmp_path / "state-root")), \
            mock.patch.dict(os.environ, {"PRINTER_HARDWARE_STATE": ""}):
        record = model_job.printer_state.state_path()
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_bytes(hardware.read_bytes())
        state = copy.deepcopy(model_job.printer_state.load())
    state["filament_slots"] = {}
    state["spool"].update(material="PLA", density=1.24, color_code=None, color=None)
    source = tmp_path / "part.stl"
    source.write_text("solid x\nfacet normal 0 0 0\nouter loop\nvertex 0 0 0\n"
                      "vertex 1 0 0\nvertex 0 1 0\nendloop\nendfacet\nendsolid x\n")

    def run(command, **_kwargs):
        output = Path(command[command.index("--outputdir") + 1]) / "plate_1.gcode"
        output.write_text("; generated by OrcaSlicer 2.4.2\n"
                          "PRINT_START\nM140 S60\nM190 S60\nG28 X Y\nT0\nM104 S210\nM109 S210\n"
                          "G28 Z\nG90\nG1 X1 Y1 Z0.2 E1\nPRINT_END\n"
                          "; nozzle_diameter = 0.4\n; filament_type = PLA\n"
                          "; nozzle_temperature = 210\n; nozzle_temperature_initial_layer = 210\n")
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    with mock.patch.object(orca_adapter, "pre_slice", lambda **kw: slice_guard.Result()), \
         mock.patch.object(orca_adapter, "post_slice", lambda *a, **kw: slice_guard.Result()), \
         mock.patch.object(orca_adapter.sg, "enforce_approved_baseline", lambda *a: slice_guard.Result()), \
         mock.patch.object(orca_adapter, "finalize_zmod", lambda *a: None), \
         mock.patch.object(orca_adapter.subprocess, "run", run):
        output, _provenance, configs = orca_adapter.slice_model(
            source, tmp_path / "out", state, adapter=adapter)
    assert output.is_file()
    written = {path.name: json.loads(path.read_text()) for path in configs}
    assert written["process.json"]["brim_type"] == "outer_only"
    assert written["filament.json"]["filament_colour"] == ["#FFFFFF"]


def test_u1_status_uses_the_selected_toolhead_temperature():
    adapter = adapter_for("snapmaker.u1")
    assert "toolhead" in adapter.moonraker_objects()
    out = adapter.normalize_status({
        "print_stats": {"state": "printing"},
        "toolhead": {"extruder": "extruder1"},
        "extruder": {"temperature": 28.0, "target": 0.0},
        "extruder1": {"temperature": 225.0, "target": 225.0},
        "heater_bed": {"temperature": 60.0, "target": 60.0},
    })
    assert (out["hotend_c"], out["hotend_target_c"]) == (225.0, 225.0)

    missing_target = adapter.normalize_status({
        "toolhead": {"extruder": "extruder1"},
        "extruder": {"temperature": 28.0, "target": 0.0},
        "extruder1": {"temperature": 225.0},
    })
    assert (missing_target["hotend_c"], missing_target["hotend_target_c"]) == (225.0, None)

    invalid_target = adapter.normalize_status({
        "toolhead": {"extruder": "extruder1"},
        "extruder": {"temperature": 28.0, "target": 0.0},
        "extruder1": {"temperature": 225.0, "target": True},
    })
    assert (invalid_target["hotend_c"], invalid_target["hotend_target_c"]) == (225.0, None)


def test_spool_remain_reads_a_present_number_and_ignores_absence():
    adapter = adapter_for("snapmaker.u1")
    status = {"extruder": {"filament_spool_id": 7, "filament_remaining_g": 120.5},
              "extruder1": {"spool_remain_g": 0}}
    assert adapter.spool_remain_g(status, 0) == 120.5
    assert adapter.spool_remain_g(status, 1) == 0.0
    assert adapter.spool_remain_g(status, 2) is None
    assert adapter.spool_remain_g({}, 0) is None


# --- Native U1 start/end semantics (Related #2118). Fixtures follow the macros read from live U1 firmware. ---
NATIVE_CONFIG = ("; nozzle_diameter = 0.4,0.4,0.4,0.4\n; filament_type = PLA;PLA;PLA;PLA\n"
                 "; nozzle_temperature = 220,220,220,220\n; nozzle_temperature_initial_layer = 220,220,220,220\n")


def native_file(tool=2, start="PRINT_START", purge="", end="PRINT_END", heat=220, extra=""):
    # Homed as Snapmaker's start homes: X and Y before the head is selected, Z before the first move (#2230).
    return (f"{start}\nM140 S55\nM104 T{tool} S140\nG28 X Y\n"
            f"SM_PRINT_CHECK_SWITCH_EXTRUDER\nSM_PRINT_AUTO_FEED EXTRUDER={tool}\n"
            f"M104 T{tool} S{heat}\nT{tool}\nM109 T{tool} S{heat}\nG28 Z\n"
            f"BED_MESH_CALIBRATE mesh_min=1,1 mesh_max=9,9\n"
            f"{purge}G1 X10 Y10 Z0.2 E1\n{extra}{end}\n; CONFIG_BLOCK_START\n{NATIVE_CONFIG}")


def native_problems(text, state=None):
    return adapter_for("snapmaker.u1").gcode_problems(text, state)


def test_native_u1_start_with_bed_mesh_passes_the_guard_and_reports_what_it_cannot_prove():
    from print_handy.printers.snapmaker import guard
    adapter = adapter_for("snapmaker.u1")
    text = native_file()
    assert native_problems(text) == []
    unverified = guard.unverified_facts(text, adapter)
    assert any("extruders_used" in line for line in unverified)


@pytest.mark.parametrize("kwargs,needle", [
    ({"start": "PRINT_START BED=55 HOTEND=220"}, "takes no arguments"),
    ({"end": "PRINT_END TEMP=0"}, "bare PRINT_END"),
    ({"end": "M84"}, "PRINT_END"),
    ({"tool": 4}, "T4"),
    ({"heat": 300}, "profile prints at"),
    ({"purge": "SM_PRINT_START_LINE_EXTRUDER_2\n"}, "250"),
    ({"purge": "SM_PRINT_START_LINE_EXTRUDER_2 TARGET_TEMP=250\n"}, "250"),
])
def test_native_u1_start_and_end_defects_are_refused(kwargs, needle):
    problems = native_problems(native_file(**kwargs))
    assert any(needle in line for line in problems), problems


@pytest.mark.parametrize("bed", ["M190 R110", "M190 S55 R110", "M140 S110"])
def test_u1_bed_target_over_the_limit_is_refused_for_s_and_r(bed):
    problems = native_problems(native_file(extra=f"{bed}\n"))
    assert any(bed.split()[0] in p and "exceeds" in p for p in problems), problems


def test_u1_nozzle_wait_with_r_over_the_limit_is_refused_by_the_guard():
    problems = adapter_for("snapmaker.u1").gcode_problems("M109 R310\n")
    assert any("M109" in p and "exceeds" in p for p in problems), problems


def test_native_u1_later_head_left_at_preheat_is_refused():
    # T2 prints first; T1 is selected later but only ever preheated to 140 C.
    text = native_file(extra="M104 T1 S140\nT1\nG1 X20 Y20 E1\n")
    assert any("T1 extrudes before it is heated to its first-layer 220 C" in p for p in native_problems(text))


def test_native_u1_head_that_extrudes_cold_and_is_heated_later_is_refused():
    # T1 prints while cold; a matching target set only afterwards does not count.
    text = native_file(extra="T1\nG1 X20 Y20 E1\nM109 T1 S220\nG1 X30 Y30 E1\n")
    assert any("T1 extrudes before it is heated to its first-layer 220 C" in p for p in native_problems(text))


def test_native_u1_extrusion_before_any_tool_selection_is_refused():
    # A positive-E move before the first T line prints with an unknown head, even if T2 is heated later.
    text = native_file().replace("SM_PRINT_CHECK_SWITCH_EXTRUDER\n", "SM_PRINT_CHECK_SWITCH_EXTRUDER\nG1 X5 Y5 E2\n", 1)
    assert any("before any T<n> line selects a toolhead" in p for p in native_problems(text))


def test_native_u1_head_set_by_m104_without_a_wait_is_refused():
    # M104 only sets the target; extruding before an M109 waits for it prints with a cold nozzle.
    text = native_file().replace("M109 T2 S220\n", "")
    problems = native_problems(text)
    assert any("T2 extrudes after an M104 sets its 220 C target" in p for p in problems), problems


def test_u1_template_tool_change_waits_for_the_next_head_and_passes_the_native_checks():
    # Orca's own head change only preheats the next head with M104; the template's change G-code waits for it.
    import json
    from print_handy import settings
    path = settings.ROOT / "print_handy" / "templates" / "orca" / "snapmaker_u1" / "machine.json"
    change = json.loads(path.read_text())["change_filament_gcode"]
    lift, commands = change.split("\n}\n")
    # Snapmaker's order (OrcaSlicer's Snapmaker U1 profile): lift clear of the print, wait, select, prime.
    assert "Snapmaker U1 (0.4 nozzle)" in lift and "dated 20260607" in lift
    assert '"G91\\nG1 Z" + lift_z + " F600\\nG90\\n"' in lift.replace("\n", "\\n")
    prime = "{if previous_extruder != next_extruder and initial_extruder != next_extruder}"
    assert commands.count(prime) == 1 and commands.count("{endif}") == 1
    rendered = "G91\nG1 Z1.5 F600\nG90\nG1 F7200\n" + (
        commands.replace(prime, "").replace("{endif}", "")
        .replace("{new_filament_temp}", "220").replace("{next_extruder}", "1"))
    assert rendered.splitlines()[4:] == ["M109 S220 T1", "M400", "T1", "SM_PRINT_PREEXTRUDE_FILAMENT INDEX=1",
                                         "G90", "M109 S220 T1"]
    # Orca preheats the next head before the change; without the template's waits this is refused.
    assert any("T1 extrudes after an M104" in p for p in native_problems(native_file(extra="M104 T1 S220\nT1\nG1 X20 Y20 E1\n")))
    assert native_problems(native_file(extra=f"M104 T1 S220\n{rendered}\nG1 X20 Y20 E1\n")) == []


def test_u1_template_is_not_single_extruder_multi_material():
    # Orca defaults single_extruder_multi_material on, and then follows every T<n>, the start's included,
    # with a bare M104 that nothing waits for. The U1 has four heads, each with its own heater.
    import json
    from print_handy import settings
    path = settings.ROOT / "print_handy" / "templates" / "orca" / "snapmaker_u1" / "machine.json"
    assert json.loads(path.read_text())["single_extruder_multi_material"] == "0"
    # What Orca would emit after the start's wait with the option on is refused.
    assert any("T2 extrudes after an M104" in p for p in native_problems(native_file(tool=2, purge="T2\nM104 S220\n")))


@pytest.mark.parametrize("temp,needle", [
    ("999", "over the"), ("250", "profile prints at"), ("hot", "TEMP is not a number"), ("nan", "TEMP is not a number")])
def test_native_u1_preheat_macro_temperature_is_checked(temp, needle):
    # SM_PRINT_EXTRUDER_PREHEAT heats its head like an M104, so its TEMP meets the same ceiling and profile.
    text = native_file().replace("SM_PRINT_CHECK_SWITCH_EXTRUDER\n",
                                 f"SM_PRINT_EXTRUDER_PREHEAT EXTRUDER=1 TEMP={temp}\nSM_PRINT_CHECK_SWITCH_EXTRUDER\n", 1)
    problems = native_problems(text)
    assert any("SM_PRINT_EXTRUDER_PREHEAT" in p and needle in p for p in problems), problems


def test_native_u1_preheat_macro_at_the_standby_or_profile_temperature_passes():
    for temp in ("140", "220"):
        text = native_file().replace("SM_PRINT_CHECK_SWITCH_EXTRUDER\n",
                                     f"SM_PRINT_EXTRUDER_PREHEAT EXTRUDER=1 TEMP={temp}\nSM_PRINT_CHECK_SWITCH_EXTRUDER\n", 1)
        assert native_problems(text) == []


def test_native_u1_preheat_macro_without_temp_is_reported_unverified():
    from print_handy.printers.snapmaker import guard
    text = native_file().replace("SM_PRINT_CHECK_SWITCH_EXTRUDER\n",
                                 "SM_PRINT_EXTRUDER_PREHEAT EXTRUDER=1\nSM_PRINT_CHECK_SWITCH_EXTRUDER\n", 1)
    assert native_problems(text) == []
    assert any("gives no TEMP" in line for line in guard.unverified_facts(text, adapter_for("snapmaker.u1")))


def test_native_u1_head_cooled_after_its_wait_is_refused():
    # The latest target counts: a wait at 220 C followed by a drop to 130 C leaves the head too cold.
    text = native_file().replace("BED_MESH_CALIBRATE", "M109 T2 S130\nBED_MESH_CALIBRATE", 1)
    assert any("T2 extrudes before it is heated to its first-layer 220 C" in p for p in native_problems(text))


@pytest.mark.parametrize("move", ["G1X20Y20E1", "g1 x20 y20 e1", "G1X20Y20E.5"])
def test_native_u1_compact_or_lower_case_extrusion_is_still_judged(move):
    # Klipper splits a classic command at each letter, so a compact move extrudes like a spaced one.
    text = native_file(extra=f"M104 T1 S140\nT1\n{move}\n")
    assert any("T1 extrudes before it is heated to its first-layer 220 C" in p for p in native_problems(text))


@pytest.mark.parametrize("heater", ["M104T2S300", "m104 t2 s300", "M109T2S300"])
def test_u1_compact_or_lower_case_heater_over_the_limit_is_refused(heater):
    problems = native_problems(native_file(extra=f"{heater}\n"))
    assert any("300" in p for p in problems), problems


@pytest.mark.parametrize("heater", ["M104 T2 S+310", "M109 T2 S310.", "M104 T2 S+310.0"])
def test_u1_signed_or_trailing_point_heater_over_the_limit_is_refused(heater):
    # Klipper reads S with float(), so these all set 310 C.
    problems = native_problems(native_file(extra=f"{heater}\n"))
    assert any("M10" in p and "exceeds" in p for p in problems), problems
    assert any("310" in p and "T2" in p for p in problems), problems


def test_native_u1_lower_case_macros_are_still_checked():
    # Klipper matches command names in any case, so a lower-case native file gets the same checks.
    text = native_file(start="print_start", end="print_end", purge="sm_print_start_line_extruder_2\n")
    text = text.replace("SM_PRINT_", "sm_print_").replace("BED_MESH_CALIBRATE", "bed_mesh_calibrate")
    problems = native_problems(text)
    assert any("250" in p for p in problems), problems
    assert not any("bed_mesh" in p.lower() and "ecosystem" in p for p in problems), problems
    assert native_problems(native_file().replace("PRINT_START", "print_start")) == []


def test_lower_case_foreign_start_is_still_refused():
    problems = native_problems("start_print bed_temp=60 extruder_temp=210\n" + native_file())
    assert any("START_PRINT" in p for p in problems), problems


@pytest.mark.parametrize("early", ["MOVE_TO_DISCARD_FILAMENT_POSITION", "G28", "g1 x10 y10", "M104 S200", "T1",
                                   "SM_PRINT_AUTO_FEED EXTRUDER=2"])
def test_native_u1_command_before_print_start_is_refused(early):
    # Only the slicer's setup lines may run before PRINT_START; a firmware macro can move or heat.
    text = native_file().replace("PRINT_START\n", f"M73 P0 R10\n{early}\nPRINT_START\n", 1)
    problems = native_problems(text)
    assert any(p.startswith(early.split()[0].upper()) and "comes before PRINT_START" in p for p in problems), problems


def test_native_u1_setup_lines_before_print_start_pass():
    text = native_file().replace("PRINT_START\n", "EXCLUDE_OBJECT_DEFINE NAME=a\nM73 P0 R10\nM106 S0\n"
                                 "SET_PRINT_AUTO_BED_LEVELING ENABLE=1\nPRINT_START\n", 1)
    assert native_problems(text) == []


def test_native_u1_head_selected_but_never_extruding_still_needs_its_temperature():
    text = native_file(extra="M104 T1 S140\nT1\nG1 X20 Y20\n")
    assert any("T1 is never heated to its first-layer 220 C" in p for p in native_problems(text))


def test_native_u1_later_head_heated_to_its_printing_temperature_passes():
    # Orca heats a head first used after layer one to nozzle_temperature, not the first-layer value.
    config = ("; nozzle_temperature = 210,210,210,210\n"
              "; nozzle_temperature_initial_layer = 220,220,220,220\n")
    text = native_file(extra="M109 T1 S210\nT1\nG1 X20 Y20 E1\n").replace(
        "; nozzle_temperature = 220,220,220,220\n; nozzle_temperature_initial_layer = 220,220,220,220\n", config)
    assert native_problems(text) == []


def test_native_u1_selected_tool_with_no_heater_command_is_refused():
    text = native_file()
    for heater in ("M104 T2 S140\n", "M104 T2 S220\n", "M109 T2 S220\n"):
        text = text.replace(heater, "")
    assert any("T2 extrudes before it is heated to its first-layer" in p for p in native_problems(text))


@pytest.mark.parametrize("arc", ["G2 X1 Y1 I1 J1 E1", "G3 X1 Y1 I1 J1 E1", "G1 E-1.5", "G1 E+.8", "G1 X5 E.4",
                                 "SM_PRINT_PREEXTRUDE_FILAMENT INDEX=1"])
def test_native_u1_arc_extrusion_after_print_end_is_refused(arc):
    text = native_file().replace("PRINT_END\n", f"PRINT_END\n{arc}\n", 1)
    assert any("follows PRINT_END" in p for p in native_problems(text))


def test_native_u1_print_end_before_print_start_is_refused():
    text = "PRINT_END\n" + native_file(end="")
    assert any("PRINT_END comes before PRINT_START" in p for p in native_problems(text))


def test_native_u1_purge_at_the_first_layer_temperature_passes():
    assert native_problems(native_file(purge="SM_PRINT_START_LINE_EXTRUDER_2 TARGET_TEMP=220\n")) == []


def test_native_u1_requires_the_head_to_be_flagged_in_the_live_print_task():
    adapter = adapter_for("snapmaker.u1")
    live = {"snapmaker_live": {"extruders_used": [False, False, False, False]}}
    assert any("extruders_used" in p for p in adapter.gcode_problems(native_file(), live))
    live = {"snapmaker_live": {"extruders_used": [False, False, True, False]}}
    assert adapter.gcode_problems(native_file(), live) == []


def test_native_u1_material_must_match_the_printers_report_for_the_head():
    adapter = adapter_for("snapmaker.u1")
    live = {"snapmaker_live": {"tool_materials": {2: "PETG"}}}
    assert any("PETG" in p for p in adapter.gcode_problems(native_file(), live))


def test_native_u1_live_material_with_no_filament_type_in_the_file_is_refused():
    adapter = adapter_for("snapmaker.u1")
    live = {"snapmaker_live": {"tool_materials": {2: "PLA"}}}
    text = native_file().replace("; filament_type = PLA;PLA;PLA;PLA\n", "")
    problems = adapter.gcode_problems(text, live)
    assert any("records no filament_type" in p and "T2" in p for p in problems), problems


def test_native_u1_single_filament_material_applies_to_the_head_that_prints_it():
    adapter = adapter_for("snapmaker.u1")
    text = native_file().replace("; filament_type = PLA;PLA;PLA;PLA\n", "; filament_type = PLA\n")
    assert adapter.gcode_problems(text, {"snapmaker_live": {"tool_materials": {2: "PLA"}}}) == []
    problems = adapter.gcode_problems(text, {"snapmaker_live": {"tool_materials": {2: "PETG"}}})
    assert any("PETG" in p for p in problems), problems


def test_foreign_start_print_is_still_refused_even_next_to_a_native_start():
    problems = native_problems("START_PRINT BED_TEMP=60 EXTRUDER_TEMP=210\n" + native_file())
    assert any("START_PRINT" in line for line in problems)


def test_non_native_u1_file_keeps_the_old_guard_unchanged():
    # No bare PRINT_START and no SM_PRINT_* line: BED_MESH_CALIBRATE stays foreign and no native check runs.
    assert any("BED_MESH_CALIBRATE" in p for p in native_problems("BED_MESH_CALIBRATE\nG1 X1\n"))
    assert any("takes no arguments" in p for p in native_problems("PRINT_START BED=60 HOTEND=210\nG1 X1\n"))


# --- Real U1 output (Related #2118). Trimmed from files on the live U1 2026-12-13: every command kept up to
# 40 moves into the print, then only tool, heater, SM_*, PRINT_* and mesh lines; the config block keeps the
# nozzle, filament and temperature keys. The T1 Benchy printed on the U1 the same day. ---
U1_NATIVE_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "u1_native")


@pytest.mark.parametrize("name", ["benchy_t1_orca251.gcode", "four_tool_pla_orca242.gcode",
                                  "petg_t0_orca242.gcode", "single_filament_t0_orca251.gcode"])
def test_real_snapmaker_orca_output_passes_the_native_u1_checks(name):
    with open(os.path.join(U1_NATIVE_FIXTURES, name), encoding="utf-8") as handle:
        text = handle.read()
    from print_handy.printers.snapmaker import startup
    assert startup.is_native(text)
    assert native_problems(text) == []


def test_native_orca_helper_arguments_do_not_mark_idle_heads_as_used():
    # The real T1 Benchy invokes helper macros for all four heads; the live task flags only T1.
    with open(os.path.join(U1_NATIVE_FIXTURES, "benchy_t1_orca251.gcode"), encoding="utf-8") as handle:
        text = handle.read()
    state = {"snapmaker_live": {"extruders_used": [False, True, False, False], "tool_materials": {1: "PLA"}}}
    assert native_problems(text, state) == []


def test_native_macro_only_head_is_material_checked_when_live_task_marks_it_used():
    text = native_file(tool=2).replace("SM_PRINT_AUTO_FEED EXTRUDER=2", "SM_PRINT_AUTO_FEED EXTRUDER=1")
    state = {"snapmaker_live": {"extruders_used": [False, True, True, False],
                                 "tool_materials": {1: "PETG", 2: "PLA"}}}
    problems = native_problems(text, state)
    assert any(p.startswith("T1 is sliced for") for p in problems), problems


def _with_config(text, normal, initial):
    for key, value in (("nozzle_temperature", normal), ("nozzle_temperature_initial_layer", initial)):
        old = next(line for line in text.splitlines() if line.startswith(f"; {key} = "))
        text = text.replace(old + "\n", "" if value is None else f"; {key} = {value}\n", 1)
    return text


@pytest.mark.parametrize("normal,initial", [(None, None), ("220,220", "220,220"), ("220,220,220,220", None)])
def test_native_u1_unresolved_profile_temperatures_are_refused(normal, initial):
    problems = native_problems(_with_config(native_file(), normal, initial))
    assert any("one value per toolhead" in p for p in problems), problems


def test_native_u1_single_filament_temperatures_apply_to_the_printing_head():
    single = _with_config(native_file(), "220", "220")
    assert native_problems(single) == []
    over = _with_config(native_file(heat=260), "220", "220")
    assert any("profile prints at 220" in p for p in native_problems(over))


@pytest.mark.parametrize("tool", ["4", "-1"])
def test_native_u1_heater_for_an_out_of_range_tool_is_refused_without_crashing(tool):
    text = native_file().replace("M109 T2 S220\n", f"M109 T2 S220\nM104 T{tool} S200\n", 1)
    problems = native_problems(text)
    assert any(f"the file uses T{tool}" in p for p in problems), problems


def _two_head_file():
    """Starts on T2, later switches to T1."""
    return native_file().replace("G1 X10 Y10 Z0.2 E1\n", "G1 X10 Y10 Z0.2 E1\nM104 T1 S220\nT1\nM109 T1 S220\n"
                                 "G1 X12 Y12 E1\n", 1)


def test_native_u1_live_flags_are_checked_for_every_head_the_file_uses():
    adapter = adapter_for("snapmaker.u1")
    live = {"snapmaker_live": {"extruders_used": [False, False, True, False]}}
    assert any("does not flag T1" in p for p in adapter.gcode_problems(_two_head_file(), live))
    live = {"snapmaker_live": {"extruders_used": [False, True, True, False]}}
    assert adapter.gcode_problems(_two_head_file(), live) == []


def test_native_u1_live_material_is_checked_for_every_head_the_file_uses():
    adapter = adapter_for("snapmaker.u1")
    live = {"snapmaker_live": {"tool_materials": {1: "PETG", 2: "PLA"}}}
    assert any(p.startswith("T1 is sliced for") for p in adapter.gcode_problems(_two_head_file(), live))


def test_native_u1_real_file_ending_after_print_end_passes():
    """Snapmaker's Orca ends every U1 file with these two lines after PRINT_END."""
    text = native_file().replace("PRINT_END\n", "PRINT_END\nTIMELAPSE_STOP\nM73 P100 R0\n", 1)
    assert native_problems(text) == []


@pytest.mark.parametrize("macro", ["SM_PRINT_AUTO_FEED EXTRUDER=-1", "SM_PRINT_PREEXTRUDE_FILAMENT INDEX=-1",
                                   "SM_PRINT_AUTO_FEED EXTRUDER=4"])
def test_native_u1_sm_macro_tool_index_outside_the_four_heads_is_refused(macro):
    text = native_file().replace("SM_PRINT_CHECK_SWITCH_EXTRUDER\n", f"SM_PRINT_CHECK_SWITCH_EXTRUDER\n{macro}\n", 1)
    assert any("the file uses T" in p for p in native_problems(text))


@pytest.mark.parametrize("line", ["SET_HEATER_TEMPERATURE HEATER=extruder TARGET=350",
                                  "TEMPERATURE_WAIT SENSOR=extruder MINIMUM=200"])
def test_native_u1_klipper_heater_commands_are_refused(line):
    text = native_file().replace("T2\n", f"T2\n{line}\n", 1)
    assert any("outside the checked" in p for p in native_problems(text))


def test_native_u1_m109_r_target_is_checked_like_s():
    text = native_file().replace("M109 T2 S220\n", "M109 T2 S220\nM109 T2 R350\n", 1)
    problems = native_problems(text)
    assert any("heated to 350" in p for p in problems), problems
