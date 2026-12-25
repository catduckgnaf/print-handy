"""Each shipped printer moves by OrcaSlicer's own profile for it, never by the AD5X's (core/orca_motion.py)."""
import importlib.util
import json
from pathlib import Path

import pytest

from print_handy import printers, settings
from print_handy.core import orca_adapter, orca_motion, printer_state
from tests.corpus.harness import CASES, fake_orca_run
from tests.roster_2230 import install

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "print_handy" / "templates" / "orca"
# Templates tuned on their own: no OrcaSlicer motion goes over them.
OWN_TUNING = ("flashforge", "snapmaker")
MOVED = sorted(key for key, model in printers.MODELS.items()
               if not model.generated_templates and not key.startswith(OWN_TUNING))


def _folder(model):
    return TEMPLATES / printers.MODELS[model].templates


def _template(model, kind):
    return json.loads((_folder(model) / f"{kind}.json").read_text())


def _script():
    spec = importlib.util.spec_from_file_location("build_orca_motion", ROOT / "scripts" / "build_orca_motion.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_printer_without_its_own_tuning_has_motion_data():
    assert set(_script().PRESETS) == set(MOVED)
    for model in MOVED:
        assert orca_motion.load(_folder(model)), model


@pytest.mark.parametrize("model", MOVED)
def test_the_templates_carry_the_0_4_mm_motion_and_nothing_else(model):
    row = orca_motion.load(_folder(model))["nozzles"]["0.4"]
    for kind in ("machine", "process"):
        own = {k: v for k, v in _template(model, kind).items() if orca_motion.is_motion_key(kind, k)}
        assert own == row[kind], f"{model} {kind}: run scripts/build_orca_motion.py"


@pytest.mark.parametrize("model", MOVED)
def test_no_printer_keeps_the_ad5x_speeds(model):
    ad5x, own = _template("flashforge.ad5x", "process"), _template(model, "process")
    keys = ("travel_speed", "default_acceleration", "travel_acceleration", "outer_wall_acceleration")
    assert [own.get(k) for k in keys] != [ad5x[k] for k in keys]
    assert all(float(own[k]) > 0 for k in ("outer_wall_speed", "inner_wall_speed", "travel_speed", "initial_layer_speed"))


@pytest.mark.parametrize("model", [k for k, m in printers.MODELS.items()
                                   if not m.generated_templates and k.startswith(OWN_TUNING)])
def test_the_tuned_printers_are_left_alone(model):
    machine, process = _template(model, "machine"), _template(model, "process")
    assert orca_motion.apply(machine, process, _folder(model), 0.6) == (machine, process, None)


@pytest.mark.parametrize("model", [k for k, m in printers.MODELS.items() if not m.generated_templates])
def test_every_printer_hops_straight_up(model):
    """The slice guard refuses any other hop type, and OrcaSlicer's own default when none is set is Slope Lift."""
    assert set(_template(model, "machine")["z_hop_types"]) == {"Normal Lift"}
    data = orca_motion.load(_folder(model)) or {"nozzles": {}}
    assert not [size for size, row in data["nozzles"].items() if "z_hop_types" in row["machine"]]


def test_a_setting_orcaslicer_leaves_out_is_dropped_not_kept():
    process = {"small_perimeter_speed": "50%", "outer_wall_speed": "200", "wall_loops": "2"}
    assert orca_motion.overlay(process, "process", {"outer_wall_speed": "40"}) == {
        "outer_wall_speed": "40", "wall_loops": "2"}


def test_damaged_motion_data_stops_the_slice(tmp_path):
    (tmp_path / orca_motion.FILE).write_text('{"nozzles": {"0.6": {"machine": {}, "process": {}}}}')
    with pytest.raises(orca_motion.OrcaMotionError, match="invalid printer motion data"):
        orca_motion.apply({}, {}, tmp_path, 0.4)


def _slice(monkeypatch, tmp_path, model, nozzle, templates=None):
    """The machine and process profiles a real slice_model call hands OrcaSlicer."""
    octoprint = printers.MODELS[model].vendor.connection == "octoprint"
    entry = {"id": "p1", "model": model, "nozzle_diameter_mm": nozzle,
             ("octoprint_url" if octoprint else "moonraker_url"): "http://p1.test"}
    install(monkeypatch, tmp_path, [entry], extra={"orca": {"templates": str(templates)}} if templates else None)
    adapter = printers.get(model, settings.view_for("p1"))
    printer_state.seed_hardware_record("p1")
    state = {**printer_state.load("p1"), "printer_id": "p1"}
    state["spool"] = {"spoolman_id": 1, "material": "PLA", "name": "White"}
    seen = {}
    run = fake_orca_run(orca_adapter.subprocess.run, orca_adapter.ORCA_COMMAND)

    def recorded(cmd, *args, **kwargs):
        if list(cmd[:len(orca_adapter.ORCA_COMMAND)]) == list(orca_adapter.ORCA_COMMAND):
            files = cmd[cmd.index("--load-settings") + 1].split(";")
            seen.update(zip(("machine", "process"), (json.loads(Path(f).read_text()) for f in files), strict=False))
        return run(cmd, *args, **kwargs)

    monkeypatch.setattr(orca_adapter.subprocess, "run", recorded)
    try:
        orca_adapter.slice_model(CASES / "single-part" / "model.3mf", tmp_path / "out", state, adapter=adapter,
                                 printer_id="p1")
    except RuntimeError:
        # The harness's G-code is the AD5X's; what this test reads was handed over before any check of it.
        assert seen
    return seen["machine"], seen["process"]


@pytest.mark.parametrize("model, nozzle, retraction, travel, inner", [
    ("octoprint.ender3", 0.4, "4", "150", "40"),
    ("octoprint.i3megas", 0.4, "6", "180", "40"),
    ("sovol.sv08", 0.4, "0.5", "600", "300"),
    ("sovol.sv08_max", 0.6, "1.8", "600", None),   # OrcaSlicer's own 0.6 mm profile
    ("klipper.generic", 0.4, "0.8", "350", "200"),
    ("flashforge.ad5x", 0.4, "0.8", "500", "300"),  # unchanged
])
def test_a_slice_moves_by_its_own_printers_profile(model, nozzle, retraction, travel, inner, tmp_path, monkeypatch):
    machine, process = _slice(monkeypatch, tmp_path, model, nozzle)
    assert machine["retraction_length"][0] == retraction
    assert set(machine["z_hop_types"]) == {"Normal Lift"}
    assert process["travel_speed"] == travel
    if inner is not None:
        assert process["inner_wall_speed"] == inner
    data = orca_motion.load(_folder(model))
    if data:
        row = data["nozzles"][f"{nozzle:g}"]
        for kind, sent in (("machine", machine), ("process", process)):
            assert {k: sent[k] for k in row[kind]} == row[kind]


def test_an_operators_own_templates_are_not_changed(tmp_path, monkeypatch):
    own = tmp_path / "templates"
    own.mkdir()
    for kind in ("machine", "process", "filament"):
        data = _template("klipper.generic", kind)
        if kind == "process":
            data.update(travel_speed="111", default_acceleration="1234")
        (own / f"{kind}.json").write_text(json.dumps(data))
    _, process = _slice(monkeypatch, tmp_path, "klipper.generic", 0.4, templates=own)
    assert process["travel_speed"] == "111" and process["default_acceleration"] == "1234"


def test_the_script_reads_a_vendor_tree(tmp_path, monkeypatch):
    script = _script()
    vendor = tmp_path / "Acme"
    presets = {
        "machine/base.json": {"name": "base", "retraction_length": ["3", "9"], "machine_max_speed_x": ["500", "200", "1"]},
        "machine/m.json": {"name": "Acme One 0.4 nozzle", "inherits": "base", "instantiation": "true",
                           "printer_model": "Acme One", "nozzle_diameter": ["0.4"], "printable_height": "9",
                           "default_print_profile": "std", "default_filament_profile": ["Acme PLA"]},
        "process/std.json": {"name": "std", "instantiation": "true", "outer_wall_speed": ["33", "44"],
                             "initial_layer_speed": "35%", "small_perimeter_speed": "50%", "layer_height": "0.2"},
        "filament/pla.json": {"name": "Acme PLA", "instantiation": "true", "filament_type": ["PLA"],
                              "filament_flow_ratio": ["0.97"], "filament_max_volumetric_speed": ["15", "20"],
                              "slow_down_layer_time": ["7"], "fan_max_speed": ["80"]},
    }
    for name, data in presets.items():
        (vendor / name).parent.mkdir(parents=True, exist_ok=True)
        (vendor / name).write_text(json.dumps(data), encoding="utf-8-sig")  # some vendor files carry a BOM
    monkeypatch.setattr(script, "PRESETS", {"klipper.generic": "Acme One"})
    data = script.motion_data(tmp_path, "9.9.9", "a" * 40)["klipper.generic"]
    assert "9.9.9" in data["source"]
    assert data["nozzles"] == {"0.4": {
        "machine_preset": "Acme One 0.4 nozzle", "process_preset": "std", "pla_preset": "Acme PLA",
        "pla": {"flow_ratio": 0.97, "max_volumetric_speed": 15.0, "min_layer_time": 7.0},
        "machine": {"machine_max_speed_x": ["500", "200"], "retraction_length": ["3"]},
        # OrcaSlicer reads "35%" of a plain speed as 35 mm/s; a real percentage stays one.
        "process": {"initial_layer_speed": "35", "outer_wall_speed": "33", "small_perimeter_speed": "50%"}}}
    monkeypatch.setattr(script, "PRESETS", {"klipper.generic": "Acme Two"})
    with pytest.raises(SystemExit, match="no 0.4 mm profile"):
        script.motion_data(tmp_path, "9.9.9", "a" * 40)
