"""Per-printer hardware configuration, precedence, isolation, and Web UI editor (#2232)."""
from __future__ import annotations

import copy
import http.client
import json
import re
import threading
from pathlib import Path
from urllib.parse import urlencode

import pytest

from print_handy import printers, settings
from print_handy.core import (build_plate, hardware, heater_ceiling, nozzle, orca_adapter, printer_state,
                              slice_guard, spoolman_client)
from print_handy.gcode import verify as gcode_verify
from print_handy.launch import preheat
from print_handy.printers import job_checks
from print_handy.runtime import discord_print_summary
from print_handy.webui import dashboard, server

TWO_PRINTERS_YAML = """
material_temps:
  PLA:
    nozzle: 210
    bed: 60
  PETG:
    nozzle: 240
    bed: 80
printers:
  - id: u1
    model: snapmaker.u1
    name: Workshop U1
    moonraker_url: http://u1.invalid:7125
    build_plate: cryogrip_glacier
    plate_temps:
      PLA: 47
      PETG: 65
    nozzle_type: hardened_steel
    nozzle_diameter_mm: 0.4
    tool_count: 4
    bed_mm: [260, 260]
    max_print_height_mm: 260
    material_temps:
      PLA:
        nozzle: 222
        bed: 49
  - id: ad5x
    model: flashforge.ad5x
    name: Bench AD5X
    moonraker_url: http://ad5x.invalid:7125
    build_plate: textured_pei
    plate_temps:
      PLA: 58
    nozzle_type: stainless_steel
    nozzle_diameter_mm: 0.6
    bed_mm: [210, 210]
    max_print_height_mm: 200
"""


def _load(tmp_path: Path, text: str, environ: dict | None = None):
    local = tmp_path / "local.yaml"
    local.write_text(text, encoding="utf-8")
    return settings.load(local=local, environ=environ or {})


# ------------------------------------------------------------------ settings & isolation


def test_two_printer_views_isolate_hardware_and_material_temps(tmp_path):
    data = _load(tmp_path, TWO_PRINTERS_YAML)
    u1 = settings.view_for("u1", data)
    ad5x = settings.view_for("ad5x", data)

    assert u1["printer"]["build_plate"] == "cryogrip_glacier"
    assert u1["printer"]["plate_temps"] == {"PLA": 47, "PETG": 65}
    assert u1["printer"]["nozzle_type"] == "hardened_steel"
    assert u1["printer"]["nozzle_diameter_mm"] == 0.4
    assert u1["printer"]["bed_mm"] == [260.0, 260.0]
    assert u1["material_temps"]["PLA"] == {"nozzle": 222, "bed": 49}
    assert u1["material_temps"]["PETG"] == {"nozzle": 240, "bed": 80}

    assert ad5x["printer"]["build_plate"] == "textured_pei"
    assert ad5x["printer"]["plate_temps"] == {"PLA": 58}
    assert ad5x["printer"]["nozzle_type"] == "stainless_steel"
    assert ad5x["printer"]["nozzle_diameter_mm"] == 0.6
    assert ad5x["printer"]["bed_mm"] == [210.0, 210.0]
    assert ad5x["printer"]["max_print_height_mm"] == 200.0
    # Default printer's per-entry material_temps must not leak into ad5x.
    assert ad5x["material_temps"]["PLA"] == {"nozzle": 210, "bed": 60}


def test_oversize_geometry_still_loads_and_is_named_for_the_writers(tmp_path):
    # A settings file that loaded before #2232 keeps loading (doctor reports the template drift);
    # the limit check names the problem for the Web UI editor and the slicer's printable area.
    data = _load(tmp_path, """
printers:
  - id: ad5x
    model: flashforge.ad5x
    moonraker_url: http://ad5x.invalid:7125
    bed_mm: [300, 300]
    max_print_height_mm: 250
""")
    printer = settings.view_for("ad5x", data)["printer"]
    assert printer["bed_mm"] == [300.0, 300.0]
    model = printers.MODELS["flashforge.ad5x"]
    problems = settings.geometry_limit_problems(printer, model)
    assert any("bed_mm [300, 300] exceeds model" in p for p in problems)
    assert any("max_print_height_mm 250 exceeds model" in p for p in problems)
    assert settings.geometry_limit_problems({"bed_mm": [210, 210], "max_print_height_mm": 200}, model) == []

    generic = _load(tmp_path, """
printers:
  - id: custom
    model: klipper.generic
    moonraker_url: http://custom.invalid:7125
    bed_mm: [350, 350]
    max_print_height_mm: 400
  - id: octo
    model: octoprint.marlin
    octoprint_url: http://octoprint.invalid
    bed_mm: [350, 350]
    max_print_height_mm: 400
""")
    custom = settings.view_for("custom", generic)["printer"]
    assert custom["bed_mm"] == [350.0, 350.0]
    assert settings.geometry_limit_problems(custom, printers.MODELS["klipper.generic"]) == []
    octo = settings.view_for("octo", generic)["printer"]
    assert octo["bed_mm"] == [350.0, 350.0]
    assert settings.geometry_limit_problems(octo, printers.MODELS["octoprint.marlin"]) == []
    with pytest.raises(settings.SettingsError, match="bed_mm must be two positive numbers"):
        _load(tmp_path, """
printers:
  - id: ad5x
    model: flashforge.ad5x
    moonraker_url: http://ad5x.invalid:7125
    bed_mm: [0, 210]
""")


def test_toolheads_validation_and_env_override_for_nozzle_diameter(tmp_path):
    data = _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
    toolheads:
      - nozzle_type: hardened_steel
        nozzle_diameter_mm: 0.4
      - nozzle_type: stainless_steel
        nozzle_diameter_mm: 0.4
  - id: ad5x
    model: flashforge.ad5x
    moonraker_url: http://ad5x.invalid:7125
""", environ={"PRINT_HANDY__PRINTERS__AD5X__NOZZLE_DIAMETER_MM": "0.6"})
    assert settings.view_for("ad5x", data)["printer"]["nozzle_diameter_mm"] == 0.6
    assert settings.view_for("u1", data)["printer"]["toolheads"][1]["nozzle_type"] == "stainless_steel"

    with pytest.raises(settings.SettingsError, match="multi-tool"):
        _load(tmp_path, """
printers:
  - id: ad5x
    model: flashforge.ad5x
    moonraker_url: http://ad5x.invalid:7125
    toolheads:
      - nozzle_type: hardened_steel
""")
    with pytest.raises(settings.SettingsError, match="tool_count"):
        _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
    tool_count: 2
    toolheads:
      - nozzle_type: hardened_steel
      - nozzle_type: hardened_steel
      - nozzle_type: stainless_steel
""")
    with pytest.raises(settings.SettingsError, match="mapping table"):
        _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
""", environ={"PRINT_HANDY__PRINTERS__U1__PLATE_TEMPS": "PLA=50"})


# ------------------------------------------------------------------ precedence & fallback


def test_precedence_record_over_entry_over_model_default_without_silent_guess(tmp_path):
    data = _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
  - id: sv06
    model: sovol.sv06
    moonraker_url: http://sv06.invalid:7125
    nozzle_type: hardened_steel
    nozzle_diameter_mm: 0.6
""")
    u1_default = settings.view_for("u1", data)
    u1_explicit = settings.view_for("sv06", data)

    # No entry config and no record -> U1 model default (stainless_steel), NOT hardened_steel.
    assert hardware.resolve_nozzle_type(u1_default, {}) == ("stainless_steel", hardware.SOURCE_MODEL_DEFAULT)
    # A recorded "stock" names no type: the model default still answers.
    assert hardware.resolve_nozzle_type(u1_default, {"nozzle": {"type": "stock"}}) == (
        "stainless_steel", hardware.SOURCE_MODEL_DEFAULT)

    # The hardware record beats the model default and the entry config (catduck's call on #2232).
    assert hardware.resolve_nozzle_type(u1_default, {"nozzle": {"type": "hardened_steel"}}) == (
        "hardened_steel", hardware.SOURCE_HARDWARE_RECORD)
    assert hardware.resolve_nozzle_type(u1_explicit, {"nozzle": {"type": "brass"}}) == (
        "brass", hardware.SOURCE_HARDWARE_RECORD)
    assert hardware.resolve_nozzle_diameter(u1_explicit, {"nozzle": {"diameter_mm": 0.4}}) == (
        0.4, hardware.SOURCE_HARDWARE_RECORD)

    # The entry config answers where the record names none.
    assert hardware.resolve_nozzle_type(u1_explicit, {"nozzle": {"type": "stock"}}) == (
        "hardened_steel", hardware.SOURCE_ENTRY_CONFIG)
    assert hardware.resolve_nozzle_type(u1_explicit, {}) == ("hardened_steel", hardware.SOURCE_ENTRY_CONFIG)

    # A slice takes the recorded diameter only, never a configured or stock one: with no record it
    # gets none and refuses. The dashboard shows what the settings say instead, and names the source.
    assert hardware.resolve_nozzle_diameter(u1_explicit, {}) == (None, None)
    assert hardware.resolve_nozzle_diameter(u1_default, {}) == (None, None)
    assert hardware.resolve_nozzle_diameter(u1_explicit, {}, allow_model_default=True) == (
        0.6, hardware.SOURCE_ENTRY_CONFIG)
    assert hardware.resolve_nozzle_diameter(u1_default, {}, allow_model_default=True) == (
        0.4, hardware.SOURCE_MODEL_DEFAULT)
    # The configured diameter reaches the record when the record is first seeded.
    assert printer_state._seed_record(u1_explicit, "sv06")["nozzle"] == {
        "diameter_mm": 0.6, "type": "hardened_steel", "installed": printer_state._seed_record(
            u1_explicit, "sv06")["nozzle"]["installed"]}

    # Unknown printer view with no model or record raises instead of guessing hardened_steel.
    with pytest.raises(nozzle.NozzleError):
        hardware.resolve_nozzle_type({}, {})
    # The check side falls back to the softest nozzle, never a hardened guess.
    assert printer_state.recorded_nozzle_type({}, view={}) == "brass"


def test_toolhead_entries_answer_only_where_the_record_names_no_nozzle(tmp_path):
    data = _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
    toolheads:
      - nozzle_type: hardened_steel
        nozzle_diameter_mm: 0.4
      - nozzle_type: stainless_steel
""")
    view = settings.view_for("u1", data)
    unrecorded = hardware.resolve_toolheads(view, {}, tool_count=4)
    assert [(t["nozzle_type"], t["nozzle_diameter_mm"]) for t in unrecorded] == [
        ("hardened_steel", 0.4), ("stainless_steel", 0.4), ("stainless_steel", 0.4), ("stainless_steel", 0.4)]
    assert unrecorded[0]["nozzle_diameter_source"] == hardware.SOURCE_ENTRY_CONFIG
    assert unrecorded[1]["nozzle_diameter_source"] == hardware.SOURCE_MODEL_DEFAULT
    assert unrecorded[0]["nozzle_type_source"] == hardware.SOURCE_ENTRY_CONFIG
    assert unrecorded[2]["nozzle_type_source"] == hardware.SOURCE_MODEL_DEFAULT
    # The record names one nozzle for the printer, so it applies to every head.
    recorded = hardware.resolve_toolheads(view, {"nozzle": {"type": "hardened_steel", "diameter_mm": 0.4}},
                                          tool_count=4)
    assert {(t["nozzle_type"], t["nozzle_diameter_mm"], t["nozzle_type_source"]) for t in recorded} == {
        ("hardened_steel", 0.4, hardware.SOURCE_HARDWARE_RECORD)}


def test_a_slice_takes_per_toolhead_sizes_only_when_every_head_names_one(tmp_path):
    """Review finding on #2233: sizes set only in ``toolheads`` were refused before they were read."""
    from print_handy.core.slice_refusal import SliceRefusal

    def view_with(toolheads_yaml):
        folder = tmp_path / f"config{len(list(tmp_path.iterdir()))}"
        folder.mkdir()
        return settings.view_for("u1", _load(folder, f"""
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
    toolheads:
{toolheads_yaml}"""))

    every_head = view_with("\n".join("      - nozzle_diameter_mm: 0.4" for _ in range(4)))
    adapter = printers.get("snapmaker.u1", every_head)
    # No recorded size: the per-toolhead entry is the operator's statement of what each head has.
    assert orca_adapter._resolve_slice_nozzle_diameter({}, adapter, view=every_head) == (
        0.4, hardware.SOURCE_ENTRY_CONFIG)
    heads = hardware.resolve_toolheads(every_head, {}, fallback_diameter=0.4, tool_count=4)
    assert {(t["nozzle_diameter_mm"], t["nozzle_diameter_source"]) for t in heads} == {
        (0.4, hardware.SOURCE_ENTRY_CONFIG)}
    # The record still wins where it names a size.
    recorded = {"nozzle": {"type": "hardened_steel", "diameter_mm": 0.4}}
    assert orca_adapter._resolve_slice_nozzle_diameter(recorded, adapter, view=every_head) == (
        0.4, hardware.SOURCE_HARDWARE_RECORD)
    # A list that leaves a head out is not that statement: the slice refuses, as it does with none.
    some_heads = view_with("      - nozzle_diameter_mm: 0.4\n      - nozzle_type: hardened_steel")
    assert hardware.toolhead_diameters(some_heads) is None
    with pytest.raises(SliceRefusal, match="no valid nozzle diameter"):
        orca_adapter._resolve_slice_nozzle_diameter({}, printers.get("snapmaker.u1", some_heads), view=some_heads)
    # The printer-wide configured size alone never answers for a slice.
    plain = settings.view_for("u1", _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
    nozzle_diameter_mm: 0.4
"""))
    with pytest.raises(SliceRefusal, match="no valid nozzle diameter"):
        orca_adapter._resolve_slice_nozzle_diameter({}, printers.get("snapmaker.u1", plain), view=plain)


def test_a_named_printer_never_reads_another_printers_hardware(tmp_path, monkeypatch):
    data = _load(tmp_path, TWO_PRINTERS_YAML)
    # This process serves the U1 (a listener's settings override, or an open printer_scope).
    monkeypatch.setattr(settings, "_override", settings.view_for("u1", data))
    ad5x_view = settings.view_for("ad5x", data)

    # Named by view: the AD5X's own plate and the install-wide material table, not the U1's.
    _family, targets, sources = printer_state.resolve_material_temperatures("PLA", {}, config=ad5x_view)
    assert targets == {"nozzle": 210, "bed": 58}
    assert sources["bed"] == "textured PEI plate (configured)"
    state = {"spool": {"material": "PLA", "spoolman_id": 1}, "nozzle": {"type": "stock", "diameter_mm": 0.6}}
    temps, resolution = printer_state.slice_temperatures(state, config=ad5x_view)
    assert temps == {"nozzle": 210, "bed": 58}
    assert resolution["sources"]["bed"] == "textured PEI plate (configured)"
    assert printer_state.gcode_temperatures(state, ["PLA"], config=ad5x_view) == {"nozzle": 210, "bed": 58}
    assert preheat.bed_target_c(["PLA"], ad5x_view) == 58.0
    # A recorded "stock" is the AD5X's own factory nozzle, not the U1's configured hardened steel.
    ad5x_adapter = printers.get("flashforge.ad5x", ad5x_view)
    assert printer_state.recorded_nozzle_type(state, ad5x_adapter) == "stainless_steel"
    assert heater_ceiling.ceiling(ad5x_adapter, "nozzle", state=state) == 300.0

    # A caller that names no printer reads this process's printer, as every settings reader does.
    _family, targets, sources = printer_state.resolve_material_temperatures("PLA", {})
    assert targets == {"nozzle": 222, "bed": 47}
    assert sources["bed"] == "BIQU CryoGrip Pro Glacier plate (configured)"
    assert build_plate.plate_for(None) == "cryogrip_glacier"
    assert build_plate.plate_for("ad5x") == "textured_pei"


# ------------------------------------------------------------------ slice, preheat, ceiling, dashboard

MODEL_3MF = Path(__file__).resolve().parents[1] / "corpus" / "cases" / "single-part" / "model.3mf"
RECORD = Path(__file__).resolve().parents[1] / "pipeline" / "fixtures" / "printer_hardware.json"

TWO_SLICERS_YAML = """
printers:
  - id: ad5x
    model: flashforge.ad5x
    moonraker_url: http://ad5x.invalid:7125
    build_plate: textured_pei
    plate_temps:
      PLA: 58
    bed_mm: [200, 200]
  - id: sv06
    model: sovol.sv06
    moonraker_url: http://sv06.invalid:7125
    build_plate: smooth_pei
    plate_temps:
      PLA: 52
    nozzle_type: hardened_steel
    bed_mm: [400, 400]
"""


@pytest.fixture
def fake_slicer(monkeypatch):
    """slice_model with Orca replaced by a writer of the file shape the guards read."""
    monkeypatch.setattr(orca_adapter, "ORCA_COMMAND",
                        list(settings.load(local=False, environ={})["orca"]["command"]))
    monkeypatch.setattr(orca_adapter, "pre_slice", lambda **k: slice_guard.Result())
    monkeypatch.setattr(orca_adapter, "post_slice", lambda *a, **k: slice_guard.Result())
    monkeypatch.setattr(orca_adapter.sg, "enforce_approved_baseline", lambda out, **k: slice_guard.Result())
    monkeypatch.setattr(spoolman_client, "get_spool", lambda sid, **k: None)
    monkeypatch.setattr(spoolman_client, "note_unavailable_once", lambda *a, **k: None)

    def run(command, **_kwargs):
        folder = Path(command[command.index("--outputdir") + 1])
        filament = json.loads((folder / "filament.json").read_text())
        machine = json.loads((folder / "machine.json").read_text())
        nozzle_c, bed_c = filament["nozzle_temperature"][0], filament["hot_plate_temp"][0]
        footer = f'; nozzle_diameter = {machine["nozzle_diameter"][0]}\n'
        for key in ("nozzle_temperature", "nozzle_temperature_initial_layer", "hot_plate_temp",
                    "hot_plate_temp_initial_layer", "textured_plate_temp", "textured_plate_temp_initial_layer",
                    "cool_plate_temp", "cool_plate_temp_initial_layer"):
            if filament.get(key):
                footer += f"; {key} = {filament[key][0]}\n"
        (folder / "plate_1.gcode").write_text(
            f'T0\n; filament_type = "{filament["filament_type"][0]}"\n; filament_colour = #0C6283\n'
            "; generated by OrcaSlicer 2.4.2\n; EXECUTABLE_BLOCK_START\n"
            f"M140 S{bed_c}\nM104 S{nozzle_c}\nG90\n" + ";LAYER_CHANGE\nG1 X1 Y1 Z0.2 E1\n" * 40
            + ";TYPE:Custom\nEND_PRINT\n; EXECUTABLE_BLOCK_END\n" + footer)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(orca_adapter.subprocess, "run", run)


def _record(**nozzle_fields):
    state = copy.deepcopy(json.loads(RECORD.read_text()))
    state["spool"] = {**state["spool"], "material": "PLA", "spoolman_id": None}
    state["filament_slots"] = {}
    state.pop("temps_c", None)
    state.pop("temperature_resolution", None)
    state["nozzle"] = {**state["nozzle"], **nozzle_fields}
    return state


def _slice(tmp_path, data, printer_id, state):
    view = settings.view_for(printer_id, data)
    adapter = printers.get(view["printer"]["model"], view)
    folder = tmp_path / f"out_{printer_id}"
    out, provenance, _configs = orca_adapter.slice_model(
        MODEL_3MF, folder, state, adapter=adapter, printer_id=printer_id)
    read = lambda name: json.loads((folder / f"{name}.json").read_text())  # noqa: E731
    return adapter, Path(out), provenance, read("machine"), read("process"), read("filament")


def test_two_printers_slice_with_their_own_hardware_and_report_fallbacks(tmp_path, monkeypatch, capsys,
                                                                        fake_slicer):
    data = _load(tmp_path, TWO_SLICERS_YAML)
    monkeypatch.setattr(settings, "_override", data)  # this process's printer is the AD5X

    # The AD5X: its own textured plate target, a bed override inside the model's reach, and a
    # recorded "stock" nozzle resolved to its own model default, named as a fallback.
    state = _record(type="stock")
    adapter, out, provenance, machine, process, filament = _slice(tmp_path, data, "ad5x", state)
    assert machine["nozzle_type"] == "stainless_steel"
    assert machine["printable_area"] == ["0x0", "200x0", "200x200", "0x200"]
    assert process["curr_bed_type"] == "Textured PEI Plate"
    assert filament["textured_plate_temp"] == ["58"] and filament["nozzle_temperature"] == ["215"]
    hardware_resolution = provenance["hardware_resolution"]
    assert hardware_resolution["nozzle_type_source"] == "model default"
    assert hardware_resolution["nozzle_diameter_source"] == "hardware record"
    assert hardware_resolution["build_plate"] == "textured_pei"
    assert "SLICE HARDWARE: nozzle 0.4 mm (hardware record), stainless_steel (model default)" in capsys.readouterr().out
    assert discord_print_summary.preparation_hardware_details({"provenance": provenance}, str(out)) == [
        "Nozzle: stainless steel (model default)"]

    # The Sovol is not this process's printer. Its entry names hardened steel where the record
    # only says "stock"; its oversize bed never reaches the slicer; its own plate target applies.
    state = _record(type="stock")
    adapter, out, provenance, machine, process, filament = _slice(tmp_path, data, "sv06", state)
    assert machine["nozzle_type"] == "hardened_steel"
    assert provenance["hardware_resolution"]["nozzle_type_source"] == "entry config"
    assert machine["printable_area"] != ["0x0", "400x0", "400x400", "0x400"]
    assert "exceeds model 'sovol.sv06' limit" in capsys.readouterr().out
    assert process["curr_bed_type"] == "High Temp Plate"
    assert filament["hot_plate_temp"] == ["52"] and filament["nozzle_temperature"] == ["215"]
    assert discord_print_summary.preparation_hardware_details({"provenance": provenance}, str(out)) == [
        "Nozzle: hardened steel (entry config)"]
    # Every check of that file resolves the Sovol's nozzle the way its slice did, although the
    # process's own printer is an AD5X whose factory nozzle is a different one.
    sliced_state = {**state, "temps_c": {"nozzle": 210, "bed": 52}}
    assert printer_state.recorded_nozzle_type(sliced_state, adapter) == "hardened_steel"
    assert job_checks.temperature_problems(out.read_text(), sliced_state, adapter=adapter) == []
    assert gcode_verify._with_gcode_temperatures(dict(state), out.read_text(), adapter=adapter)["temps_c"] == {
        "nozzle": 210, "bed": 52}

    # The record wins: a brass nozzle recorded on the Sovol is sliced and checked as brass,
    # whatever its entry says.
    state = _record(type="brass")
    adapter, out, provenance, machine, _process, filament = _slice(tmp_path, data, "sv06", state)
    assert machine["nozzle_type"] == "brass" and filament["nozzle_temperature"] == ["210"]
    assert provenance["hardware_resolution"]["nozzle_type_source"] == "hardware record"
    assert discord_print_summary.preparation_hardware_details({"provenance": provenance}, str(out)) == []
    assert job_checks.temperature_problems(
        out.read_text(), {**state, "temps_c": {"nozzle": 210, "bed": 52}}, adapter=adapter) == []


def test_preheat_heater_ceiling_and_dashboard_use_per_printer_views(tmp_path):
    data = _load(tmp_path, TWO_PRINTERS_YAML)
    u1_view = settings.view_for("u1", data)
    ad5x_view = settings.view_for("ad5x", data)

    assert preheat.bed_target_c(["PLA"], u1_view) == 47.0
    assert preheat.bed_target_c(["PLA"], ad5x_view) == 58.0

    u1_adapter = printers.get("snapmaker.u1", u1_view)
    ad5x_adapter = printers.get("flashforge.ad5x", ad5x_view)
    assert heater_ceiling.nozzle_type({}, u1_view, model=u1_adapter.model) == "hardened_steel"
    assert heater_ceiling.nozzle_type({}, ad5x_view, model=ad5x_adapter.model) == "stainless_steel"
    # The record wins for the ceiling too, and "stock" is this printer's own factory nozzle.
    assert heater_ceiling.nozzle_type({"nozzle": {"type": "brass"}}, u1_view, model=u1_adapter.model) == "brass"
    assert heater_ceiling.nozzle_type({"nozzle": {"type": "stock"}}, {"printer": {}},
                                      model=ad5x_adapter.model) == "stainless_steel"
    assert heater_ceiling.nozzle_type({}, {"printer": {}}) is None

    u1_facts = dashboard.hardware_facts(u1_view, {})
    ad5x_facts = dashboard.hardware_facts(ad5x_view, {})
    assert u1_facts["type"] == "hardened_steel" and u1_facts["nozzle_type_source"] == "entry config"
    assert u1_facts["build_plate"] == "cryogrip_glacier"
    assert next(m for m in u1_facts["materials"] if m["family"] == "PLA")["bed_c"] == 47.0
    assert ad5x_facts["type"] == "stainless_steel"
    assert ad5x_facts["diameter_mm"] == 0.6 and ad5x_facts["diameter_source"] == "entry config"
    assert next(m for m in ad5x_facts["materials"] if m["family"] == "PLA")["bed_c"] == 58.0
    recorded = dashboard.hardware_facts(ad5x_view, {"nozzle": {"type": "hardened_steel", "diameter_mm": 0.4}})
    assert (recorded["type"], recorded["diameter_mm"]) == ("hardened_steel", 0.4)
    assert recorded["nozzle_type_source"] == recorded["diameter_source"] == "hardware record"


# ------------------------------------------------------------------ Web UI printer editor


FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def _page_errors(body):
    """The error lines of a rendered page (an assertion message, never the whole page)."""
    body = re.sub(r"<style.*?</style>|<script.*?</script>", "", body, flags=re.S)
    return [re.sub(r"<[^>]+>", " ", found).strip()
            for found in re.findall(r'class="error"[^>]*>(.*?)</(?:p|ul)>', body, flags=re.S)]


class _WebUI:
    """The real Web UI server over one settings file."""

    def __init__(self, tmp_path, text):
        self.local = tmp_path / "local.yaml"
        self.local.write_text(f"paths:\n  state_home: {tmp_path}/state\n"
                              "webui:\n  enabled: true\n  port: 8765\n" + text, encoding="utf-8")
        self.environ = {"PRINT_HANDY_CONFIG": str(self.local)}
        self.httpd = server.make_server(self.load(), environ=self.environ, port=0,
                                        snapshot_func=lambda: {"ok": True})
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def load(self):
        return settings.load(local=self.local, environ=self.environ)

    def request(self, method, path, fields=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
        try:
            conn.request(method, path, body=urlencode(fields) if fields is not None else None,
                         headers=FORM if fields is not None else {})
            response = conn.getresponse()
            return response.status, response.read().decode()
        finally:
            conn.close()

    def page(self, printer):
        code, body = self.request("GET", f"/printer-settings?printer={printer}")
        assert code == 200, _page_errors(body)
        csrf = re.search(r'<input type="hidden" name="_csrf" value="([^"]*)"', body).group(1)
        # What a browser posts for the page's install-wide multi-select, which the form always carries.
        base = [("_csrf", csrf), ("printer", printer), ("delivery.methods", "printer")]
        return body, base

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def webui(tmp_path):
    opened = []

    def start(text):
        opened.append(_WebUI(tmp_path, text))
        return opened[-1]

    yield start
    for ui in opened:
        ui.close()


def test_webui_printer_editor_saves_a_roster_printers_hardware(webui):
    ui = webui(TWO_PRINTERS_YAML)
    body, base = ui.page("ad5x")
    assert "<h2>Hardware</h2>" in body
    assert 'name="entry.nozzle_type"' in body
    assert 'name="entry.nozzle_diameter_mm"' in body
    assert 'value="0.25"' in body and 'value="0.8"' in body  # the AD5X's own sizes
    assert 'value="hardened_steel"' in body and 'value="brass"' not in body  # and its own types
    assert 'name="entry.plate_temps.PLA"' in body
    assert "1 (single-tool model)" in body
    assert "Model limit: 220 mm." in body
    u1_body, _base = ui.page("u1")
    assert 'name="entry.tool_count"' in u1_body  # only a multi-tool model has a count to set

    # A bed larger than the AD5X's own is refused by name and nothing is written.
    before = ui.local.read_bytes()
    code, body = ui.request("POST", "/printer-settings",
                            [*base, ("entry.bed_mm_x", "350"), ("entry.bed_mm_y", "350")])
    assert code == 400
    assert any("bed_mm [350, 350] exceeds model" in line for line in _page_errors(body))
    code, body = ui.request("POST", "/printer-settings", [*base, ("entry.max_print_height_mm", "250")])
    assert code == 400
    assert any("max_print_height_mm 250 exceeds model" in line for line in _page_errors(body))
    assert ui.local.read_bytes() == before

    # The page submitted back unchanged writes nothing: a model default is never pinned.
    code, body = ui.request("POST", "/printer-settings", [
        *base, ("entry.build_plate", "textured_pei"), ("entry.nozzle_type", "stainless_steel"),
        ("entry.nozzle_diameter_mm", "0.6"), ("entry.bed_mm_x", "210"), ("entry.bed_mm_y", "210"),
        ("entry.max_print_height_mm", "200"), ("entry.plate_temps.PLA", "58")])
    assert code == 200, _page_errors(body)
    assert ui.local.read_bytes() == before

    # A valid change round-trips through the real loader, for this printer only.
    code, body = ui.request("POST", "/printer-settings", [
        *base, ("entry.build_plate", "smooth_pei"), ("entry.nozzle_type", "hardened_steel"),
        ("entry.nozzle_diameter_mm", "0.8"), ("entry.bed_mm_x", "200"), ("entry.bed_mm_y", "200"),
        ("entry.max_print_height_mm", "190"), ("entry.plate_temps.PLA", "55"),
        ("entry.plate_temps.PETG", "72")])
    assert code == 200, _page_errors(body)
    assert "Saved" in body
    data = ui.load()
    printer = settings.view_for("ad5x", data)["printer"]
    assert printer["build_plate"] == "smooth_pei"
    assert printer["nozzle_type"] == "hardened_steel"
    assert printer["nozzle_diameter_mm"] == 0.8
    assert printer["bed_mm"] == [200.0, 200.0]
    assert printer["max_print_height_mm"] == 190.0
    assert printer["plate_temps"] == {"PLA": 55, "PETG": 72}
    assert settings.view_for("u1", data)["printer"]["plate_temps"] == {"PLA": 47, "PETG": 65}

    # Blank values clear the keys back to the model's own.
    _body, base = ui.page("ad5x")
    code, body = ui.request("POST", "/printer-settings", [
        *base, ("entry.nozzle_type", ""), ("entry.nozzle_diameter_mm", ""), ("entry.bed_mm_x", ""),
        ("entry.bed_mm_y", ""), ("entry.max_print_height_mm", ""), ("entry.plate_temps.PLA", ""),
        ("entry.plate_temps.PETG", "")])
    assert code == 200, _page_errors(body)
    data = ui.load()
    printer = settings.view_for("ad5x", data)["printer"]
    assert printer["bed_mm"] == [220.0, 220.0] and printer["max_print_height_mm"] == 220.0
    assert printer["nozzle_diameter_mm"] == 0.4 and not printer.get("plate_temps")
    assert settings.explicit_hardware_keys(settings.view_for("ad5x", data)) == frozenset({"build_plate"})


def test_webui_printer_editor_saves_a_single_printer_configs_hardware(webui):
    ui = webui("printer:\n  model: flashforge.ad5x\n")
    printer_id = settings.default_printer_id(ui.load())
    body, base = ui.page(printer_id)
    assert "<h2>Hardware</h2>" in body
    assert 'name="printer.nozzle_type"' in body and 'name="printer.nozzle_diameter_mm"' in body
    assert 'name="printer.bed_mm_x"' in body and 'name="printer.plate_temps.PLA"' in body
    shown = [("printer.bed_mm_x", "220"), ("printer.bed_mm_y", "220")]

    before = ui.local.read_bytes()
    code, body = ui.request("POST", "/printer-settings",
                            [*base, ("printer.bed_mm_x", "300"), ("printer.bed_mm_y", "300")])
    assert code == 400
    assert any("bed_mm [300, 300] exceeds model" in line for line in _page_errors(body))
    code, body = ui.request("POST", "/printer-settings", [*base, *shown])
    assert code == 200, _page_errors(body)
    assert ui.local.read_bytes() == before  # the model's own bed shown and submitted back is not a change

    code, body = ui.request("POST", "/printer-settings", [
        *base, ("printer.build_plate", "textured_pei"), ("printer.nozzle_type", "hardened_steel"),
        ("printer.nozzle_diameter_mm", "0.6"), ("printer.bed_mm_x", "210"), ("printer.bed_mm_y", "205"),
        ("printer.max_print_height_mm", "200"), ("printer.plate_temps.PLA", "57")])
    assert code == 200, _page_errors(body)
    data = ui.load()
    assert data["printer"]["build_plate"] == "textured_pei"
    assert data["printer"]["nozzle_type"] == "hardened_steel"
    assert data["printer"]["nozzle_diameter_mm"] == 0.6
    assert data["printer"]["bed_mm"] == [210.0, 205.0]
    assert data["printer"]["max_print_height_mm"] == 200.0
    assert data["printer"]["plate_temps"] == {"PLA": 57}
    assert {"nozzle_type", "nozzle_diameter_mm", "bed_mm", "plate_temps"} <= settings.explicit_hardware_keys(data)
    # The operator's own values, not the model's, now resolve where the record names no nozzle.
    assert hardware.resolve_nozzle_type(data, {"nozzle": {"type": "stock"}}) == (
        "hardened_steel", hardware.SOURCE_ENTRY_CONFIG)
    assert hardware.resolve_nozzle_diameter(data, {}, allow_model_default=True) == (
        0.6, hardware.SOURCE_ENTRY_CONFIG)
    assert hardware.resolve_nozzle_diameter(data, {}) == (None, None)  # a slice still needs the record
