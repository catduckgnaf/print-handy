"""Per-adapter calibration requirements as facts with provenance (#2117, phase 1, slice 3).

Everything runs on temp files with sanitized, obviously synthetic values and no network: no printer,
Moonraker or Spoolman is contacted. These are simulated results, not physical observations. The
numbers in fixtures are placeholders for the test, never a calibration for any real printer.
"""
import dataclasses
import json

import pytest

from print_handy import printers, settings
from print_handy.core import hardware_repair as hr
from print_handy.core import printer_state
from print_handy.printers import calibration_requirements as cr

AD5X = "flashforge-ad5x"
U1 = "snapmaker-u1"
SLOTS = {"1": {"spoolman_id": 11, "name": "White PLA", "material": "PLA", "hex": "FFFFFF"}}
OPERATOR_AD5X = ["--nozzle", "0.4", "--nozzle-type", "hardened_steel"]
OPERATOR_U1 = ["--nozzle", "0.4", "--nozzle-type", "hardened_steel"]
FULL = {"nozzle": {"diameter_mm": 0.4, "type": "hardened_steel"}, "bed_mm": [220, 220],
        "max_print_height_mm": 220, "moonraker_url": "http://printer.test:7125",
        "axis_limits_mm": {"x": [0, 220], "y": [0, 220], "z": [0, 220]}}


@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    return tmp_path / "state"


@pytest.fixture
def roster(tmp_path, monkeypatch):
    config = tmp_path / "roster.yaml"
    config.write_text("printers:\n"
                      f"  - id: {AD5X}\n    model: flashforge.ad5x\n    moonraker_url: http://ad5x.test:7125\n"
                      f"  - id: {U1}\n    model: snapmaker.u1\n    moonraker_url: http://u1.test:7125\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))


def _write(printer_id, data):
    path = printer_state.state_path(printer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def _adapter(printer_id):
    return printers.get(settings.by_id(printer_id)["model"], settings.view_for(printer_id))


def _calibration_lines(output):
    return [line.strip() for line in output.splitlines() if line.strip().startswith("calibration:")]


# ---- the registry, over every shipped model ----------------------------------------------------

def test_every_registered_model_has_a_sourced_requirement_and_none_is_met_by_an_empty_record():
    for key, model in printers.MODELS.items():
        requirements = cr.declared(model.adapter)
        assert requirements, key
        for requirement in requirements:
            assert requirement.source.strip(), key
            result = cr.evaluate(requirement, {})
            assert result["status"] != cr.OK, key      # nothing is known from nothing
            assert result["source"] == requirement.source


def test_a_requirement_carries_no_calibration_value():
    for model in printers.MODELS.values():
        for requirement in cr.declared(model.adapter):
            for field in dataclasses.fields(requirement):
                assert isinstance(getattr(requirement, field.name), (str, bool)), (model.key, field.name)


def test_only_adapters_with_a_native_screen_are_held_to_the_zmod_offset_authority():
    holders = {key for key, model in printers.MODELS.items()
               if any(r.key == cr.ZMOD_Z_OFFSET for r in cr.declared(model.adapter))}
    native = {key for key, model in printers.MODELS.items() if model.adapter.has_native_screen}
    assert holders == native and "flashforge.ad5x" in holders
    for key in ("snapmaker.u1", "flashforge.ad5m", "flashforge.creator5", "flashforge_stock.ad5x",
                "klipper.generic"):
        assert key not in holders, key


def test_an_adapter_that_declares_nothing_reads_as_unknown_and_says_so():
    undeclared = cr.declared(printers.MODELS["klipper.generic"].adapter)
    assert undeclared == (cr.UNDECLARED,)
    result = cr.evaluate(undeclared[0], dict(FULL))
    assert result["status"] == cr.UNKNOWN_STATUS and result["enforcement"] == cr.UNKNOWN
    assert "borrows none" in result["recovery"] or "never borrows" in result["recovery"]


def test_printer_owned_calibration_is_not_tracked_rather_than_unknown():
    owned = [m for m in printers.MODELS.values()
             if {"BambuAdapter", "ElegooSdcpAdapter"} & {c.__name__ for c in m.adapter.__mro__}]
    assert any(m.key.startswith("bambulab.") for m in owned) and any(m.key.startswith("elegoo") for m in owned)
    for model in owned:
        (requirement,) = cr.declared(model.adapter)
        result = cr.evaluate(requirement, {})
        assert (result["status"], result["enforcement"], result["basis"]) == (
            cr.NOT_TRACKED_STATUS, cr.NOT_TRACKED, cr.BASIS_POLICY), model.key


def test_reforge_is_gated_by_the_printer_and_the_record_does_not_pretend_to_hold_it():
    for key in ("flashforge_reforge.creator5", "flashforge_reforge.creator5_pro"):
        (requirement,) = cr.declared(printers.MODELS[key].adapter)
        assert requirement.enforcement == cr.PRINTER and requirement.basis == cr.BASIS_PRINTER
        # Even a record full of offsets cannot satisfy a gate that only the printer evidences.
        record = dict(FULL, z_offset_mm=-0.25, z_offset_verified=True)
        assert cr.evaluate(requirement, record)["status"] == cr.UNKNOWN_STATUS


def test_a_requirement_without_a_source_or_with_an_unsupported_enforcement_is_refused():
    with pytest.raises(ValueError, match="without a source"):
        cr.CalibrationRequirement("k", "k", cr.UNKNOWN, cr.BASIS_NONE, "  ", "recover")
    with pytest.raises(ValueError, match="enforcement"):
        cr.CalibrationRequirement("k", "k", "guessed", cr.BASIS_NONE, "src", "recover")
    with pytest.raises(ValueError, match="only a check in this repository"):
        cr.CalibrationRequirement("k", "k", cr.RECORD, cr.BASIS_POLICY, "src", "recover")


# ---- the ZMod offset authority, read from the printer's own record only --------------------------

def test_the_zmod_authority_is_met_only_by_an_operator_confirmed_authority_in_the_record():
    requirement = cr.ZMOD_Z_OFFSET_AUTHORITY
    native = {"calibration_authority": {"mode": "native", "operator_confirmed": True},
              "calibration_baseline": {"native_zProbeOffset": -0.25}}
    screenless = {"calibration_authority": {"mode": "screenless", "operator_confirmed": True},
                  "z_offset_mm": -0.25, "z_offset_verified": True}
    assert cr.evaluate(requirement, native)["status"] == cr.OK
    assert cr.evaluate(requirement, screenless)["status"] == cr.OK
    # A bare verified flag, an unconfirmed authority or a missing value is not evidence.
    assert cr.evaluate(requirement, {"z_offset_verified": True})["status"] == cr.UNKNOWN_STATUS
    unconfirmed = dict(native, calibration_authority={"mode": "native", "operator_confirmed": False})
    assert cr.evaluate(requirement, unconfirmed)["status"] == cr.UNKNOWN_STATUS
    assert cr.evaluate(requirement, dict(screenless, z_offset_mm=None))["status"] == cr.UNKNOWN_STATUS
    assert cr.evaluate(requirement, dict(screenless, z_offset_mm=float("nan")))["status"] == cr.UNKNOWN_STATUS
    assert cr.evaluate(requirement, {"calibration_authority": "native"})["status"] == cr.UNKNOWN_STATUS


def test_an_integer_too_large_for_a_float_is_unknown_not_a_crash():
    # math.isfinite raises OverflowError for an integer no float can hold; a malformed record
    # must report unknown instead of breaking readiness.
    huge = 10 ** 400
    native = {"calibration_authority": {"mode": "native", "operator_confirmed": True},
              "calibration_baseline": {"native_zProbeOffset": huge}}
    screenless = {"calibration_authority": {"mode": "screenless", "operator_confirmed": True},
                  "z_offset_mm": huge, "z_offset_verified": True}
    assert cr.evaluate(cr.ZMOD_Z_OFFSET_AUTHORITY, native)["status"] == cr.UNKNOWN_STATUS
    assert cr.evaluate(cr.ZMOD_Z_OFFSET_AUTHORITY, screenless)["status"] == cr.UNKNOWN_STATUS


def test_readiness_survives_a_record_holding_an_integer_too_large_for_a_float(roster):
    record = dict(FULL, filament_slots=SLOTS, z_offset_mm=10 ** 400, z_offset_verified=True,
                  calibration_authority={"mode": "screenless", "operator_confirmed": True})
    report = hr.readiness(record, adapter=_adapter(AD5X))
    assert report["calibration"]["status"] == cr.UNKNOWN_STATUS and report["slice_ready"]


# ---- through the production entry points: readiness() and the `repair` CLI ----------------------

def test_readiness_reports_each_adapters_own_requirement_and_never_blocks_slicing(roster):
    ad5x = hr.readiness(dict(FULL, filament_slots=SLOTS), adapter=_adapter(AD5X))
    u1 = hr.readiness(dict(FULL, filament_slots=SLOTS), adapter=_adapter(U1))
    assert [r["key"] for r in ad5x["calibration_requirements"]] == [cr.ZMOD_Z_OFFSET]
    assert [r["key"] for r in u1["calibration_requirements"]] == ["snapmaker_u1_calibration"]
    for report in (ad5x, u1):
        assert report["calibration_requirements"][0]["status"] == cr.UNKNOWN_STATUS
        assert report["slice_ready"] and not report["blocking"]     # calibration never blocks slicing
    assert ad5x["calibration"] == ad5x["calibration_requirements"][0]


def test_the_u1_never_inherits_the_ad5x_calibration_even_from_a_record_that_carries_it(roster):
    ad5x_record = dict(FULL, calibration_authority={"mode": "native", "operator_confirmed": True},
                       calibration_baseline={"native_zProbeOffset": -0.25},
                       z_offset_mm=-0.25, z_offset_verified=True)
    assert hr.readiness(ad5x_record, adapter=_adapter(AD5X))["calibration"]["status"] == cr.OK
    # The same record presented for the U1 evidences nothing: its requirement is unknown, not met.
    u1 = hr.readiness(ad5x_record, adapter=_adapter(U1))
    assert u1["calibration"]["status"] == cr.UNKNOWN_STATUS
    assert u1["calibration"]["key"] != cr.ZMOD_Z_OFFSET


def test_the_repair_command_prints_each_printers_own_calibration_line(roster, capsys):
    _write(AD5X, {"filament_slots": SLOTS})
    _write(U1, {"filament_slots": SLOTS})
    hr.main(["--printer", AD5X, *OPERATOR_AD5X])
    ad5x_out = capsys.readouterr().out
    hr.main(["--printer", U1, *OPERATOR_U1])
    u1_out = capsys.readouterr().out

    (ad5x_line,) = _calibration_lines(ad5x_out)
    (u1_line,) = _calibration_lines(u1_out)
    assert "verified Z offset" in ad5x_line and "unknown" in ad5x_line
    assert "Snapmaker U1 calibration" in u1_line and "unknown" in u1_line
    assert "Z offset" not in u1_line          # the AD5X's requirement is not stated for the U1
    assert "never borrows" in u1_line or "borrows none" in u1_line


def test_apply_writes_no_calibration_for_either_printer_and_keeps_slots(roster):
    for printer_id, operator in ((AD5X, OPERATOR_AD5X), (U1, OPERATOR_U1)):
        path = _write(printer_id, {"filament_slots": SLOTS})
        hr.main(["--printer", printer_id, *operator, "--apply"])
        record = json.loads(path.read_text())
        assert record["filament_slots"] == SLOTS, printer_id
        for key in ("z_offset_mm", "z_offset_verified", "calibration_authority", "calibration_baseline"):
            assert key not in record, (printer_id, key)


def test_a_printer_owned_requirement_is_stated_and_does_not_block_slicing():
    class PrinterOwned:
        has_native_screen = False
        calibration_requirements = (cr.CalibrationRequirement(
            "owned", "printer-owned calibration", cr.NOT_TRACKED, cr.BASIS_POLICY,
            "tests/core/test_calibration_requirements_2117.py", "calibrate at the printer"),)

    plan = hr.plan("owned-bench", {"nozzle_diameter_mm": "0.4", "nozzle_type": "brass",
                                   "bed_mm": [200, 200], "max_print_height_mm": 200},
                   adapter=PrinterOwned())
    (entry,) = plan["readiness"]["calibration_requirements"]
    assert entry["status"] == cr.NOT_TRACKED_STATUS and plan["readiness"]["slice_ready"]
    assert any(line.strip().startswith("calibration:") for line in hr.format_plan(plan).splitlines())
