"""The temperatures Orca receives come from the job's own spool, on every printer.

2026-10-31: a Silk PLA spool in AD5X IFS slot 2 sliced at 210 °C, the printer-wide
temps_c left by an earlier PLA spool, instead of 220 °C (PLA 210 + the #512 Silk
adjustment). resolve_material_temperatures was right; the slice never asked it. These
tests read the filament JSON slice_model hands Orca, so they fail on exactly that.
"""
import copy
import json
from pathlib import Path

from print_handy.core import printer_state

import pytest

from print_handy import printers, settings
from print_handy.core import orca_adapter, slice_guard, spoolman_client
from print_handy.printers.bambulab import profiles

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "tests" / "pipeline" / "fixtures" / "printer_hardware.json"
MODEL = ROOT / "tests" / "corpus" / "cases" / "single-part" / "model.3mf"

# Expected targets written out, not derived, so a wrong resolver fails here too.
EXPECTED = {
    "PLA": (210, 60), "Pla": (210, 60), "PLA+": (215, 60), "PLA Plus": (215, 60), "Silk PLA": (220, 60),
    "PLA Silk": (220, 60), "Shiny Silk PLA": (220, 60), "Matte PLA": (215, 60), "PLA-CF": (215, 60),
    "PETG": (240, 85), "PETG-CF": (245, 85), "ABS": (245, 100), "ASA": (260, 105), "TPU": (230, 50),
}
# Models whose Orca profiles ship in the repo, so CI can slice them offline. The others (Prusa,
# Creality K1, Qidi, Elegoo SDCP, Snapmaker U1, Bambu Lab, stock-firmware AD5X) read profiles from the
# host's state folder at runtime; their temperatures come from the same slice_temperatures call.
ORCA_IN_REPO = sorted(m for m in printers.MODELS
                      if m.split(".")[0] in {"flashforge", "klipper", "octoprint", "sovol", "sovol_marlin"})
# One model per transport / vendor family that slices offline.
FAMILIES = ["flashforge.ad5x", "flashforge.creator5", "klipper.generic", "sovol.sv06", "sovol_marlin.sv06",
            "octoprint.ender3"]


def adapter_for(model):
    return printers.get(model, settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": model}))


# The two shapes of the one genuine material refusal, as pinned by tests/printers/test_bambulab_a1.py:
# profiles._no_profile ("no checked vendor filament profile for '<material>' (checked: ...)") and the
# adapter's templates-folder refusal ("has no <KEY> filament profile (its filament.json is <kind>)").
# profiles.ProfileError also covers missing, unreadable or unchecked profile installs; those are
# environment failures, so the message has to name the material refusal itself for a skip to count.
_REFUSAL_SHAPES = ("no checked vendor filament profile for", " filament profile (its filament.json is")


def material_refused(adapter, material, tmp_path):
    """A printer that has no checked profile for a material refuses it before Orca (Bambu Lab).

    Only that refusal counts. Any other error from filament_template — a broken
    profile install, a missing template file, an adapter regression — propagates
    and fails the test instead of being masked as a skip.
    """
    try:
        adapter.filament_template(Path(adapter.config.get("orca_templates", tmp_path)), material)
    except profiles.ProfileError as exc:
        return any(shape in str(exc) for shape in _REFUSAL_SHAPES)
    return False


class _StubAdapter:
    """filament_template stub with a real adapter's config shape and one canned outcome."""

    def __init__(self, outcome):
        self.config = {}
        self.outcome = outcome

    def filament_template(self, templates, material):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return Path(templates) / "filament.json"


def test_material_refused_counts_only_the_checked_profile_refusal(tmp_path):
    refusal = profiles.ProfileError(
        "Bambu Lab A1: no checked vendor filament profile for 'TPU' (checked: PLA, PETG); "
        "load a checked material or add one (docs/BAMBU-LAB.md). Nothing was sliced")
    assert material_refused(_StubAdapter(refusal), "TPU", tmp_path)
    folder_refusal = profiles.ProfileError(
        "Bambu Lab A1: the [orca] templates folder /x has no TPU filament profile "
        "(its filament.json is PLA). Nothing was sliced")
    assert material_refused(_StubAdapter(folder_refusal), "TPU", tmp_path)
    # A missing profile install is an environment failure, not a material refusal.
    not_installed = profiles.ProfileError("Bambu Lab A1 Orca profiles are not installed in /x")
    assert not material_refused(_StubAdapter(not_installed), "TPU", tmp_path)
    assert not material_refused(_StubAdapter(None), "TPU", tmp_path)


def test_material_refused_lets_other_errors_fail_the_test(tmp_path):
    with pytest.raises(RuntimeError, match="adapter exploded"):
        material_refused(_StubAdapter(RuntimeError("adapter exploded")), "TPU", tmp_path)
    with pytest.raises(FileNotFoundError):
        material_refused(_StubAdapter(FileNotFoundError("filament.json")), "TPU", tmp_path)


@pytest.fixture
def slice_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(orca_adapter, "ORCA_COMMAND", list(settings.load(local=False, environ={})["orca"]["command"]))
    monkeypatch.setattr(orca_adapter, "pre_slice", lambda **k: slice_guard.Result())
    monkeypatch.setattr(orca_adapter, "post_slice", lambda *a, **k: slice_guard.Result())
    monkeypatch.setattr(orca_adapter.sg, "enforce_approved_baseline", lambda out, **k: slice_guard.Result())

    def run(command, **_kwargs):
        folder = Path(command[command.index("--outputdir") + 1])
        filament = json.loads((folder / "filament.json").read_text())
        material = filament["filament_type"][0]
        machine_path = folder / "machine.json"
        machine = json.loads(machine_path.read_text()) if machine_path.exists() else {}
        # The shape Orca writes: a tool change and the quoted per-tool filament type in
        # the header, an executable block with layer markers around the toolpath, and
        # the config footer (printer model, nozzle, first-layer temperatures). The
        # family guards read that shape — a file without it is refused as unlocatable
        # or unchecked, exactly as a real guard treats a non-Orca file (#1469).
        header = f'T0\n; filament_type = "{material}"\n; filament_colour = #0C6283\n'
        footer = ""
        if machine.get("printer_model"):
            footer += f'; printer_model = {machine["printer_model"]}\n'
        footer += f'; nozzle_diameter = {(machine.get("nozzle_diameter") or ["0.4"])[0]}\n'
        if filament.get("nozzle_temperature_initial_layer"):
            footer += f'; nozzle_temperature_initial_layer = {filament["nozzle_temperature_initial_layer"][0]}\n'
        if filament.get("cool_plate_temp_initial_layer"):
            footer += f'; cool_plate_temp_initial_layer = {filament["cool_plate_temp_initial_layer"][0]}\n'
        for key in ('nozzle_temperature', 'nozzle_temperature_initial_layer',
                    'cool_plate_temp', 'cool_plate_temp_initial_layer',
                    'hot_plate_temp', 'hot_plate_temp_initial_layer',
                    'textured_plate_temp', 'textured_plate_temp_initial_layer'):
            if filament.get(key):
                footer += f'; {key} = {filament[key][0]}\n'
        (folder / "plate_1.gcode").write_text(
            header + "; generated by OrcaSlicer 2.4.2\n; EXECUTABLE_BLOCK_START\nM104 S0\nG90\n"
            + ";LAYER_CHANGE\nG1 X1 Y1 Z0.2 E1\n" * 40
            + ";TYPE:Custom\nEND_PRINT\n; EXECUTABLE_BLOCK_END\n" + footer)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(orca_adapter.subprocess, "run", run)
    spools = {}  # spoolman_id -> Spoolman spool record the mocked client returns
    monkeypatch.setattr(spoolman_client, "get_spool", lambda sid, **k: spools.get(int(sid)))
    monkeypatch.setattr(spoolman_client, "note_unavailable_once", lambda *a, **k: None)

    def slice_for(model, state, **kw):
        folder = tmp_path / model.replace(".", "_")
        adapter = adapter_for(model)
        orca_adapter.slice_model(MODEL, folder, state, adapter=adapter, **kw)
        filament = json.loads((folder / "filament.json").read_text())
        nozzle = (int(filament["nozzle_temperature"][0]), int(filament["nozzle_temperature_initial_layer"][0]))
        beds = {int(filament[k][0]) for k in ("cool_plate_temp", "hot_plate_temp", "textured_plate_temp")
                if k in filament}
        bed_initials = {int(filament[k][0]) for k in ("cool_plate_temp_initial_layer", "hot_plate_temp_initial_layer",
                                                       "textured_plate_temp_initial_layer") if k in filament}
        assert len(beds) == 1 and len(bed_initials) == 1, (beds, bed_initials)
        return nozzle[0], beds.pop(), filament

    return type("Inputs", (), {"slice": staticmethod(slice_for), "spools": spools, "tmp": tmp_path})


def stale_state(material, spool_id=17):
    """The active spool is `material`, but temps_c and its resolution are an earlier PLA spool's
    (what slot selection, active-spool sync and Spoolman slot sync all leave behind)."""
    state = copy.deepcopy(json.loads(STATE.read_text()))
    state["temps_c"] = {"nozzle": 210, "bed": 60}
    state["temperature_resolution"] = {"material_family": "PLA", "material": "PLA", "spoolman_id": 10,
                                       "sources": {"nozzle": "material default", "bed": "material default"},
                                       "source": "material default"}
    state["spool"] = {**state["spool"], "spoolman_id": spool_id, "name": "job spool", "material": material}
    state["filament_slots"] = {"1": {"slot": 1, "spoolman_id": spool_id, "material": material,
                                     "physical_color_verified": True, "hex": "0C6283"}}
    return state


def nozzle_effective(model, nozzle):
    """The adapter's nozzle-type rule (core/nozzle.effective_nozzle_temperature) may raise a target."""
    from print_handy.core.nozzle import effective_nozzle_temperature
    state = json.loads(STATE.read_text())
    return int(effective_nozzle_temperature((state.get("nozzle") or {}).get("type", "hardened_steel"), nozzle))


@pytest.mark.parametrize("model", ORCA_IN_REPO)
@pytest.mark.parametrize("material", ["PLA", "Silk PLA"])
def test_every_printer_slices_the_job_spool_temperature_not_a_stale_one(slice_inputs, model, material):
    adapter = adapter_for(model)
    if material_refused(adapter, material, slice_inputs.tmp):
        pytest.skip(f"{model} has no checked profile for {material}")
    nozzle, bed, _ = slice_inputs.slice(model, stale_state(material))
    want_nozzle, want_bed = EXPECTED[material]
    assert (nozzle, bed) == (nozzle_effective(model, want_nozzle), want_bed)


@pytest.mark.parametrize("model", FAMILIES)
@pytest.mark.parametrize("material", sorted(EXPECTED))
def test_material_matrix_reaches_orca_for_each_printer_family(slice_inputs, model, material):
    adapter = adapter_for(model)
    if material_refused(adapter, material, slice_inputs.tmp):
        pytest.skip(f"{model} has no checked profile for {material}")
    nozzle, bed, filament = slice_inputs.slice(model, stale_state(material))
    want_nozzle, want_bed = EXPECTED[material]
    if model.startswith("flashforge.") and material != "PLA":
        state = stale_state(material)
        state["printer_model"] = model
        _temps, resolution = printer_state.slice_temperatures(
            state, filament={"material": material}, stored_ok=False, printer_model=model)
        want_nozzle = _temps["nozzle"]
        want_bed = _temps["bed"]
    assert (nozzle, bed) == (nozzle_effective(model, want_nozzle), want_bed)
    assert filament["filament_type"] == [material]


def test_a_per_job_bed_target_reaches_both_bed_fields_and_leaves_the_nozzle(slice_inputs):
    # #2130: the Web UI print API's bed_c, put on the job's state by slice_job,
    # is the first-layer and later-layer bed in the filament JSON Orca receives.
    state = stale_state("PLA")
    plain_nozzle, plain_bed, _ = slice_inputs.slice("klipper.generic", copy.deepcopy(state))
    state[printer_state.JOB_BED_OVERRIDE_KEY] = 40
    nozzle, bed, filament = slice_inputs.slice("klipper.generic", state)
    assert plain_bed == 60 and bed == 40
    assert nozzle == plain_nozzle
    assert {int(filament[k][0]) for k in filament if k.endswith("plate_temp_initial_layer")} == {40}


def test_ifs_slot_swap_resolves_the_slot_spool_temperature(slice_inputs):
    """The incident: active spool PLA #10 at 210, job on IFS slot 2 holding Silk PLA #17."""
    state = copy.deepcopy(json.loads(STATE.read_text()))
    state["temperature_resolution"] = {"material_family": "PLA", "material": "PLA", "spoolman_id": 10,
                                       "sources": {}, "source": "material default"}
    state["filament_slots"]["2"] = {"spoolman_id": 17, "color": "rose red blue green", "material": "Silk PLA",
                                    "hex": "0C6283", "physical_color_verified": True}
    slice_inputs.spools[17] = {"id": 17, "filament": {"material": "Silk PLA", "settings_extruder_temp": None,
                                                      "settings_bed_temp": None}}
    nozzle, bed, _ = slice_inputs.slice("flashforge.ad5x", state, filament_slot=2)
    assert (nozzle, bed) == (nozzle_effective("flashforge.ad5x", 220), 60)


def test_spoolman_temperatures_win_and_are_not_adjusted(slice_inputs):
    state = stale_state("Silk PLA")
    slice_inputs.spools[17] = {"id": 17, "filament": {"material": "Silk PLA", "settings_extruder_temp": 205,
                                                      "settings_bed_temp": 55}}
    assert slice_inputs.slice("flashforge.ad5x", state)[:2] == (nozzle_effective("flashforge.ad5x", 205), 55)


def test_spoolman_record_of_another_material_is_ignored_for_temperatures(slice_inputs):
    state = stale_state("Silk PLA")
    slice_inputs.spools[17] = {"id": 17, "filament": {"material": "PETG", "settings_extruder_temp": 250,
                                                      "settings_bed_temp": 80}}
    assert slice_inputs.slice("flashforge.ad5x", state)[:2] == (nozzle_effective("flashforge.ad5x", 220), 60)


def test_stored_temperatures_hold_only_for_the_spool_they_were_set_for(slice_inputs):
    state = stale_state("Silk PLA")
    state["temps_c"] = {"nozzle": 225, "bed": 65}
    state["temperature_resolution"] = {"material_family": "PLA", "material": "Silk PLA", "spoolman_id": 17,
                                       "sources": {}, "source": "operator setting"}
    assert slice_inputs.slice("flashforge.ad5x", state)[:2] == (nozzle_effective("flashforge.ad5x", 225), 65)
    state["temperature_resolution"]["spoolman_id"] = 10  # set for another spool: resolved again
    assert slice_inputs.slice("flashforge.ad5x", state)[:2] == (nozzle_effective("flashforge.ad5x", 220), 60)


def test_unknown_material_refuses_rather_than_slicing_at_pla_temperatures(slice_inputs):
    with pytest.raises((RuntimeError, ValueError), match="(?i)unsupported filament material"):
        slice_inputs.slice("flashforge.ad5x", stale_state("NoPLA+"))


# Verification checks a G-code against its own spool's temperatures, resolved the way the slice
# resolved them. Against the printer-wide record a correct 220 °C Silk slot job would be refused.

def slot_job_state():
    state = stale_state("PLA", spool_id=10)
    state["filament_slots"] = {"1": {"spoolman_id": 10, "material": "PLA", "hex": "FFFFFF",
                                     "physical_color_verified": True},
                               "2": {"spoolman_id": 17, "material": "Silk PLA", "hex": "0C6283",
                                     "physical_color_verified": True}}
    return state


def test_gcode_temperatures_resolve_for_the_slot_spool_the_gcode_names():
    from print_handy.core import printer_state
    state = slot_job_state()
    assert printer_state.gcode_temperatures(state, ["Silk PLA"]) == {"nozzle": 220, "bed": 60}
    assert printer_state.gcode_temperatures(state, ["PLA"]) == {"nozzle": 210, "bed": 60}
    fetched = {17: {"material": "Silk PLA", "settings_extruder_temp": 205, "settings_bed_temp": 55}}
    assert printer_state.gcode_temperatures(state, ["Silk PLA"], fetched.get) == {"nozzle": 205, "bed": 55}


def test_two_slots_of_one_material_with_different_temperatures_refuse():
    from print_handy.core import printer_state
    state = slot_job_state()
    state["filament_slots"]["3"] = {"spoolman_id": 18, "material": "Silk PLA", "hex": "AA0000",
                                    "physical_color_verified": True}
    fetched = {17: {"material": "Silk PLA", "settings_extruder_temp": 205},
               18: {"material": "Silk PLA", "settings_extruder_temp": 225}}
    with pytest.raises(RuntimeError, match="different temperatures"):
        printer_state.gcode_temperatures(state, ["Silk PLA"], fetched.get)


def gcode_at(tmp_path, nozzle, material="Silk PLA"):
    path = tmp_path / f"job_{nozzle}.gcode"
    path.write_text(f"M190 S60\nM104 S{nozzle} T0\nSTART_PRINT BED_TEMP=60 EXTRUDER_TEMP={nozzle} MESH=auto\n"
                    "G90\nG1 X10 Y10 Z0.2 E1\nEND_PRINT\n"
                    f'; filament_type = "{material}"\n; nozzle_diameter = 0.4\n')
    return path


def operator_record():
    """The AD5X record as it was on 2026-10-31: no temperature_resolution at all, an active
    spool with no Spoolman id whose material is Silk PLA, temps_c 210/60, and Silk PLA spool 17
    in IFS slot 2. Slicing swapped to slot 2; verification must agree with that slice."""
    state = copy.deepcopy(json.loads(STATE.read_text()))
    state.pop("temperature_resolution", None)
    state["temps_c"] = {"nozzle": 210, "bed": 60}
    state["spool"] = {**state["spool"], "spoolman_id": None, "name": "Rose red blue green", "material": "Silk PLA"}
    state["filament_slots"] = {"1": {"spoolman_id": 16, "material": "Pla", "hex": "FFFFFF", "physical_color_verified": True},
                               "2": {"spoolman_id": 17, "material": "Silk PLA", "hex": "0C6283", "physical_color_verified": True},
                               "3": {"spoolman_id": 15, "material": "PLA+", "hex": "161616", "physical_color_verified": True},
                               "4": {"spoolman_id": 12, "material": "PLA", "hex": "067749", "physical_color_verified": True}}
    return state


def test_the_operator_record_slices_slot_2_silk_at_220_and_verifies_it(slice_inputs, tmp_path, monkeypatch):
    from print_handy.core import model_job, printer_state
    from print_handy.gcode import verify as gcode_verify
    slice_inputs.spools[17] = {"id": 17, "filament": {"material": "Silk PLA", "settings_extruder_temp": None,
                                                      "settings_bed_temp": None}}
    state = operator_record()
    nozzle, bed, _ = slice_inputs.slice("flashforge.ad5x", state, filament_slot=2)
    assert (nozzle, bed) == (nozzle_effective("flashforge.ad5x", 220), 60)
    assert printer_state.gcode_temperatures(state, ["Silk PLA"]) == {"nozzle": 220, "bed": 60}
    monkeypatch.setattr(model_job.printers, "current", lambda: adapter_for("flashforge.ad5x"))
    state["nozzle"] = {**state.get("nozzle", {}), "type": "brass", "diameter_mm": 0.4}
    for gcode_nozzle, ok in ((220, True), (210, False)):
        try:
            gcode_verify.verify_gcode_offline(gcode_at(tmp_path, gcode_nozzle), state)
            message = ""
        except RuntimeError as exc:
            message = str(exc)
        assert ("START_PRINT matching" not in message) is ok, (gcode_nozzle, message)


@pytest.mark.parametrize("nozzle,ok", [(220, True), (210, False)])
def test_offline_verification_checks_the_slot_job_at_its_own_temperature(tmp_path, monkeypatch, nozzle, ok):
    from print_handy.core import model_job
    from print_handy.gcode import verify as gcode_verify
    monkeypatch.setattr(model_job.printers, "current", lambda: adapter_for("flashforge.ad5x"))
    monkeypatch.setattr(spoolman_client, "get_spool", lambda sid, **k: None)
    state = slot_job_state()
    state["nozzle"] = {**state.get("nozzle", {}), "type": "brass", "diameter_mm": 0.4}
    try:
        gcode_verify.verify_gcode_offline(gcode_at(tmp_path, nozzle), state)
        message = ""
    except RuntimeError as exc:
        message = str(exc)
    temperature_errors = [m for m in ("startup heater prefix", "START_PRINT matching") if m in message]
    assert (temperature_errors == []) is ok, message


def test_bare_seeded_pla_default_does_not_hold_for_the_active_silk_spool():
    """Live AD5X 2026-10-31 (Print #64): active spool IS slot 2 Silk PLA #17, temps_c 210/60 with no
    temperature_resolution (the seeded PLA default). It must resolve to Silk's 220, not slice at 210."""
    from print_handy.core import printer_state
    state = operator_record()
    state["spool"] = {**state["spool"], "spoolman_id": 17}
    temps, resolution = printer_state.slice_temperatures(state)
    assert temps == {"nozzle": 220, "bed": 60}
    assert resolution["material"] == "Silk PLA"


def test_bare_stored_temperatures_resolve_afresh():
    # A record with no temperature_resolution at all (pre-#697) no longer
    # attests its stored temperatures (#1817): the spool resolves again.
    from print_handy.core import printer_state
    state = operator_record()
    state["spool"] = {**state["spool"], "spoolman_id": 17}
    state["temps_c"] = {"nozzle": 225, "bed": 55}
    temps, resolution = printer_state.slice_temperatures(state)
    assert temps == {"nozzle": 220, "bed": 60}
    assert resolution["material"] == "Silk PLA" and resolution["spoolman_id"] == 17


def test_a_seeded_record_resolves_per_slice():
    from print_handy.core import printer_state
    seeded = printer_state._seed_record({"printer": {"name": "P", "bed_mm": [220, 220], "max_print_height_mm": 220,
                                                     "nozzle_diameter_mm": 0.4, "nozzle_type": "hardened_steel"}},
                                        "p1")
    assert seeded["temperature_resolution"] == {"source": "seed; resolved per slice"}
    state = {**seeded, "spool": {"spoolman_id": 17, "material": "Silk PLA"}}
    temps, resolution = printer_state.slice_temperatures(state, fetch_filament=lambda spool_id: None)
    assert temps == {"nozzle": 220, "bed": 60}
    assert resolution["material"] == "Silk PLA"


def _legacy_resolution_state(material="PLA", family="PLA", temps=(225, 65), spoolman_id=7):
    """A hardware record as written before #697: the temperature_resolution names
    only the material family and the per-key sources — never material or spoolman_id —
    while temps_c holds the temperatures recorded for the spool (here the Spoolman
    filament's explicit 225/65, not the 210/60 family default)."""
    return {"spool": {"spoolman_id": spoolman_id, "material": material, "name": "Operator PLA"},
            "temps_c": {"nozzle": temps[0], "bed": temps[1]},
            "temperature_resolution": {"material_family": family,
                                       "sources": {"nozzle": "Spoolman filament", "bed": "Spoolman filament"},
                                       "source": "Spoolman filament"}}


def test_legacy_family_only_resolution_resolves_afresh():
    """A pre-#697 family-only resolution no longer attests the stored
    temperatures (#1817): the spool resolves again, here at the PLA defaults
    with Spoolman unavailable. `set --spool` records an exact resolution."""
    from print_handy.core import printer_state
    temps, resolution = printer_state.slice_temperatures(
        _legacy_resolution_state(), fetch_filament=lambda spool_id: None)
    assert temps == {"nozzle": 210, "bed": 60}
    assert resolution["material"] == "PLA"
    assert resolution["spoolman_id"] == 7


def test_legacy_resolution_for_another_family_does_not_hold():
    from print_handy.core import printer_state
    state = _legacy_resolution_state(material="PLA", family="PETG", temps=(240, 85))
    temps, _resolution = printer_state.slice_temperatures(state, fetch_filament=lambda spool_id: None)
    assert temps == {"nozzle": 210, "bed": 60}  # resolved for the PLA spool, not the PETG record


def test_legacy_seeded_family_default_still_resolves_for_a_variant_spool():
    """A legacy record holding exactly the unadjusted family default for a variant
    material is a seeded value, not a choice (the #705 guard, extended): Silk PLA
    resolves to its adjusted 220, not the seeded 210."""
    from print_handy.core import printer_state
    state = _legacy_resolution_state(material="Silk PLA", family="PLA", temps=(210, 60), spoolman_id=17)
    state["temperature_resolution"]["sources"] = {"nozzle": "material default", "bed": "material default"}
    state["temperature_resolution"]["source"] = "material default"
    temps, _resolution = printer_state.slice_temperatures(state)
    assert temps == {"nozzle": 220, "bed": 60}


def test_spool_change_marker_resolution_still_resolves_afresh():
    """The spool-sync paths mark a changed spool with a resolution that names no
    family: those stored temperatures belonged to the previous spool and must
    still be resolved again, never treated as a legacy record."""
    from print_handy.core import printer_state
    state = _legacy_resolution_state()
    state["temperature_resolution"] = {"source": "spool changed by launch sync; resolved per slice"}
    temps, _resolution = printer_state.slice_temperatures(state, fetch_filament=lambda spool_id: None)
    assert temps == {"nozzle": 210, "bed": 60}
