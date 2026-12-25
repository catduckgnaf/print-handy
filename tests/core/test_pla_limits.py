"""Each printer slices PLA with its own limits; the recipe tested on the AD5X stays on the printers tuned with it."""
import json
from pathlib import Path

import pytest

from print_handy import printers, settings
from print_handy.core import orca_adapter, orca_motion, printer_state
from print_handy.printers.base import TESTED_PLA_TUNING
from tests.corpus.harness import CASES, fake_orca_run
from tests.roster_2230 import install

RECIPE = TESTED_PLA_TUNING["material_tuning"]["PLA"]
TUNED = ("flashforge", "snapmaker")


def _entry(pid, model, nozzle=0.4):
    connection = "octoprint_url" if printers.MODELS[model].vendor.connection == "octoprint" else "moonraker_url"
    return {"id": pid, "model": model, "nozzle_diameter_mm": nozzle, connection: f"http://{pid}.test"}


def _slice(monkeypatch, tmp_path, pid, material="PLA", nozzle_type="brass"):
    """The process and filament profiles a real slice_model call hands OrcaSlicer for one printer of the roster."""
    printer_state.seed_hardware_record(pid)
    state = {**printer_state.load(pid), "printer_id": pid}
    state["spool"] = {"spoolman_id": 1, "material": material, "name": "White"}
    state["nozzle"] = {**(state.get("nozzle") or {}), "type": nozzle_type}
    seen = {}
    run = fake_orca_run(orca_adapter.subprocess.run, orca_adapter.ORCA_COMMAND)

    def recorded(cmd, *args, **kwargs):
        if list(cmd[:len(orca_adapter.ORCA_COMMAND)]) == list(orca_adapter.ORCA_COMMAND):
            process = cmd[cmd.index("--load-settings") + 1].split(";")[1]
            filament = cmd[cmd.index("--load-filaments") + 1].split(";")[0]
            seen.update(process=json.loads(Path(process).read_text()), filament=json.loads(Path(filament).read_text()))
        return run(cmd, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(orca_adapter.subprocess, "run", recorded)
        try:
            orca_adapter.slice_model(CASES / "single-part" / "model.3mf", tmp_path / f"out-{pid}-{material}", state,
                                     adapter=printers.get(settings.by_id(pid)["model"], settings.view_for(pid)),
                                     printer_id=pid)
        except RuntimeError:
            assert seen  # the harness's G-code is the AD5X's; what this reads was handed over before any check of it
    return seen["process"], seen["filament"]


def _limits(process, filament):
    return (*(filament[key][0] for key in ("filament_flow_ratio", "filament_max_volumetric_speed",
                                           "slow_down_layer_time")), float(process["outer_wall_speed"]))


def test_only_the_printers_tuned_with_the_recipe_carry_it():
    for key, model in printers.MODELS.items():
        row = (model.defaults().get("material_tuning") or {}).get("PLA")
        assert row == (RECIPE if key.startswith(TUNED) else None), key


def test_every_shipped_template_has_pla_limits_of_its_own():
    root = Path(orca_adapter.__file__).resolve().parents[1] / "templates" / "orca"
    for key, model in printers.MODELS.items():
        if model.generated_templates or key.startswith(TUNED):
            continue
        for size, row in orca_motion.load(root / model.templates)["nozzles"].items():
            assert set(row["pla"]) == set(orca_motion.PLA_KEYS.values()), (key, size)
            assert row["pla_preset"] and 0.9 <= row["pla"]["flow_ratio"] <= 1.05, (key, size)


@pytest.mark.parametrize("first", ["flashforge.ad5x", "sovol.sv08"])
def test_each_printer_of_a_roster_gets_its_own_limits(first, tmp_path, monkeypatch):
    models = {"ad5x": "flashforge.ad5x", "sv08": "sovol.sv08", "ender": "octoprint.ender3v2",
              "klipper": "klipper.generic"}
    rows = sorted((_entry(pid, model) for pid, model in models.items()), key=lambda row: row["model"] != first)
    install(monkeypatch, tmp_path, rows)
    got = {pid: _limits(*_slice(monkeypatch, tmp_path, pid)) for pid in models}
    assert got == {"ad5x": ("0.98", "12", "8", 60.0),       # the tested recipe
                   "sv08": ("0.98", "21", "5", 200.0),      # OrcaSlicer's PLA profile and outer wall for each
                   "ender": ("1", "10", "8", 25.0),
                   "klipper": ("0.98", "12", "4", 120.0)}


def test_another_nozzle_size_uses_its_own_limits(tmp_path, monkeypatch):
    install(monkeypatch, tmp_path, [_entry("sv08", "sovol.sv08", nozzle=0.2)])
    assert _limits(*_slice(monkeypatch, tmp_path, "sv08"))[:3] == ("0.98", "10", "5")


def test_the_operators_values_win_on_every_printer(tmp_path, monkeypatch):
    install(monkeypatch, tmp_path, [_entry("ad5x", "flashforge.ad5x"), _entry("sv08", "sovol.sv08")],
            extra={"material_tuning": {"PLA": {"flow_ratio": 1.01, "max_volumetric_speed": None,
                                               "outer_wall_speed_max": 90}}})
    # A key left out keeps each printer's own value; null switches the row off and keeps the printer's own too.
    assert _limits(*_slice(monkeypatch, tmp_path, "sv08")) == ("1.01", "21", "5", 90.0)
    assert _limits(*_slice(monkeypatch, tmp_path, "ad5x")) == ("1.01", "25", "8", 90.0)


def test_silk_still_slows_down_and_other_materials_do_not_take_pla_limits(tmp_path, monkeypatch):
    install(monkeypatch, tmp_path, [_entry("sv08", "sovol.sv08")])
    assert _limits(*_slice(monkeypatch, tmp_path, "sv08", "Silk PLA")) == ("0.98", "12", "8", 60.0)
    _process, petg = _slice(monkeypatch, tmp_path, "sv08", "PETG")
    assert petg["filament_max_volumetric_speed"] != ["21"]


@pytest.mark.parametrize("nozzle_type", ["brass", "hardened_steel"])
def test_the_flow_ratio_is_final_whatever_the_nozzle(nozzle_type, tmp_path, monkeypatch):
    """OrcaSlicer prints with the profile's ratio as it stands, and so did the recipe before it."""
    install(monkeypatch, tmp_path, [_entry("sv08", "sovol.sv08")])
    assert _slice(monkeypatch, tmp_path, "sv08", nozzle_type=nozzle_type)[1]["filament_flow_ratio"] == ["0.98"]


def test_an_operators_own_templates_keep_their_own_pla_values(tmp_path, monkeypatch):
    own = tmp_path / "templates"
    own.mkdir()
    shipped = Path(orca_adapter.__file__).resolve().parents[1] / "templates" / "orca" / "klipper_generic"
    for kind in ("machine", "process", "filament"):
        data = json.loads((shipped / f"{kind}.json").read_text())
        if kind == "filament":
            data.update(filament_max_volumetric_speed=["17"], slow_down_layer_time=["9"])
        (own / f"{kind}.json").write_text(json.dumps(data))
    install(monkeypatch, tmp_path, [_entry("k", "klipper.generic")], extra={"orca": {"templates": str(own)}})
    _process, filament = _slice(monkeypatch, tmp_path, "k")
    assert (filament["filament_max_volumetric_speed"], filament["slow_down_layer_time"]) == (["17"], ["9"])
