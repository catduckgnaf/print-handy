"""Safe initialization and repair of a hardware record (#2117, phase 1, first slice).

Everything runs on temp files with sanitized values and no network: no printer, Moonraker or
Spoolman is contacted. These are simulated results, not physical observations.
"""
import json
import threading

import pytest

from print_handy.core import hardware_repair as hr
from print_handy.core import printer_state

U1 = "u1-bench"
AD5X = "ad5x-bench"
SLOTS = {"1": {"spoolman_id": 11, "name": "White PLA", "material": "PLA", "hex": "FFFFFF"},
         "4": {"spoolman_id": 14, "name": "Green PLA", "material": "PLA", "hex": "2E8B57"}}
VIEW = {"printer": {"name": "U1 Bench", "bed_mm": [270, 270], "max_print_height_mm": 270,
                    "nozzle_diameter_mm": 0.4, "nozzle_type": "brass"}}
OPERATOR = {"nozzle_diameter_mm": "0.4mm", "nozzle_type": "brass"}


@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    return tmp_path / "state"


def _write(printer_id, data):
    path = printer_state.state_path(printer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


def _slots_only(printer_id=U1):
    return _write(printer_id, {"filament_slots": json.loads(json.dumps(SLOTS))})


def _read(path):
    return json.loads(path.read_text())


def test_slots_only_record_is_incomplete_and_names_each_missing_fact():
    path = _slots_only()
    assert hr.classify(path) == hr.INCOMPLETE
    result = hr.plan(U1)
    assert result["readiness"]["slice_ready"] is False
    assert "nozzle.diameter_mm" in result["readiness"]["blocking"]
    assert "nozzle.type" in result["readiness"]["blocking"]
    assert "--nozzle" in result["readiness"]["facts"]["nozzle.diameter_mm"]["recovery"]


def test_preview_writes_nothing():
    path = _slots_only()
    before = path.read_bytes()
    result = hr.plan(U1, OPERATOR, view=VIEW)
    assert result["changes"] and path.read_bytes() == before
    assert not list(path.parent.glob("*.repair-journal")) and not list(path.parent.glob("*.pre-repair"))


def test_preview_uses_roster_moonraker_url_when_adapter_view_omits_it(monkeypatch):
    _slots_only()
    from print_handy import settings
    monkeypatch.setattr(settings, "by_id", lambda _printer_id: {"moonraker_url": "http://printer.test"})

    result = hr.plan(U1, OPERATOR, view=VIEW)

    assert result["candidate"]["moonraker_url"] == "http://printer.test"
    assert result["candidate"]["fact_provenance"]["moonraker_url"]["source"] == "settings"
    assert any(change["fact"] == "moonraker_url" for change in result["changes"])


def test_apply_keeps_slot_assignments_and_records_provenance():
    path = _slots_only()
    result = hr.apply(U1, OPERATOR, view=VIEW)
    record = _read(path)
    assert result["applied"] and record["filament_slots"] == SLOTS
    assert record["nozzle"]["diameter_mm"] == 0.4 and record["nozzle"]["type"] == "brass"
    assert record["fact_provenance"]["nozzle.diameter_mm"]["source"] == "operator"
    assert record["fact_provenance"]["bed_mm"]["source"] == "settings"
    assert hr.classify(path) == hr.READY


def test_nozzle_is_never_borrowed_from_settings_or_a_model_default():
    path = _slots_only()
    result = hr.apply(U1, {}, view=VIEW)  # settings say 0.4 brass; the operator supplied nothing
    record = _read(path)
    assert "nozzle" not in record
    assert result["readiness"]["slice_ready"] is False
    assert printer_state.recorded_nozzle_diameter(record) is None
    # Geometry from this printer's own settings is labelled as such, never as operator-confirmed.
    assert record["fact_provenance"]["bed_mm"]["source"] == "settings"


def test_stock_nozzle_type_is_refused():
    _slots_only()
    with pytest.raises(hr.RepairError, match="stock"):
        hr.apply(U1, {"nozzle_diameter_mm": 0.4, "nozzle_type": "stock"}, view=VIEW)


@pytest.mark.parametrize("record,fact", [
    ({"nozzle": {"diameter_mm": 0.4, "type": "brass"}, "bed_mm": [float("inf"), 270],
      "max_print_height_mm": 270, "filament_slots": {}}, "bed_mm"),
    ({"nozzle": {"diameter_mm": 0.4, "type": "brass"}, "bed_mm": [270, 270],
      "max_print_height_mm": float("nan"), "filament_slots": {}}, "max_print_height_mm"),
])
def test_non_finite_geometry_is_not_slice_ready(record, fact):
    path = _write(U1, record)
    assert hr.fact_problem(record, fact)
    assert hr.classify(path) == hr.INCOMPLETE
    assert hr.readiness(record)["slice_ready"] is False


@pytest.mark.parametrize("supplied,view", [
    ({"bed_mm": [float("inf"), 270]}, VIEW),
    ({"max_print_height_mm": float("nan")}, VIEW),
    ({}, {"printer": {"bed_mm": [270, float("inf")], "max_print_height_mm": 270}}),
    ({}, {"printer": {"bed_mm": [270, 270], "max_print_height_mm": float("inf")}}),
])
def test_non_finite_geometry_is_refused_before_any_write(supplied, view):
    path = _slots_only()
    before = path.read_bytes()
    with pytest.raises(hr.RepairError, match="finite"):
        hr.apply(U1, supplied, view=view)
    assert path.read_bytes() == before


@pytest.mark.parametrize("bad", [0, -0.4, "abc"])
def test_invalid_nozzle_diameter_is_refused_before_any_write(bad):
    path = _slots_only()
    before = path.read_bytes()
    with pytest.raises((hr.RepairError, hr.NozzleError)):
        hr.apply(U1, {"nozzle_diameter_mm": bad, "nozzle_type": "brass"}, view=VIEW)
    assert path.read_bytes() == before


def test_a_conflicting_recorded_fact_is_reported_and_kept_unless_replace():
    path = _slots_only()
    hr.apply(U1, OPERATOR, view=VIEW)
    result = hr.apply(U1, {"nozzle_diameter_mm": 0.6}, view=VIEW)
    assert result["conflicts"][0]["fact"] == "nozzle.diameter_mm" and not result["applied"]
    assert _read(path)["nozzle"]["diameter_mm"] == 0.4
    hr.apply(U1, {"nozzle_diameter_mm": 0.6}, view=VIEW, replace=True)
    assert _read(path)["nozzle"]["diameter_mm"] == 0.6


def test_settings_geometry_is_kept_not_reported_as_a_conflict(monkeypatch, capsys):
    # A record seeded with other geometry (no provenance) and this printer's settings disagreeing:
    # settings never override a recorded fact, so there is nothing to conflict over (#2117).
    pid = printer_state.default_printer_id()
    path = _write(pid, {"filament_slots": json.loads(json.dumps(SLOTS)),
                        "bed_mm": [300, 300], "max_print_height_mm": 300})
    result = hr.plan(pid, OPERATOR, view=VIEW)
    assert result["conflicts"] == []
    assert {"bed_mm", "max_print_height_mm"} <= set(result["preserved"])
    assert result["readiness"]["slice_ready"] is True
    applied = hr.apply(pid, OPERATOR, view=VIEW)
    record = _read(path)
    assert applied["applied"] and record["bed_mm"] == [300, 300] and record["max_print_height_mm"] == 300
    # The operator entry point reports the still-missing printer-specific start fields.
    hr.rollback(pid)
    monkeypatch.setattr("print_handy.settings.view_for", lambda _pid: VIEW)
    assert hr.main(["--printer", pid, "--nozzle", "0.4", "--nozzle-type", "brass"]) == 2
    out = capsys.readouterr().out
    assert "still missing: moonraker_url" in out and "still missing: axis_limits_mm" in out
    assert "conflict" not in out and "--replace" not in out


def test_repeating_a_repair_changes_nothing():
    path = _slots_only()
    hr.apply(U1, OPERATOR, view=VIEW)
    first = path.read_bytes()
    again = hr.apply(U1, OPERATOR, view=VIEW)
    assert again["applied"] is False and path.read_bytes() == first


def test_corrupt_record_is_refused_then_rebuilt_only_on_request_with_the_bytes_kept():
    path = _write(U1, "{not json")
    assert hr.classify(path) == hr.CORRUPT
    with pytest.raises(hr.RepairError, match="not readable"):
        hr.apply(U1, OPERATOR, view=VIEW)
    assert path.read_text() == "{not json"
    hr.apply(U1, OPERATOR, view=VIEW, accept_unreadable=True)
    assert _read(path)["nozzle"]["diameter_mm"] == 0.4
    hr.rollback(U1)
    assert path.read_text() == "{not json"


def test_a_json_list_is_corrupt_not_a_record():
    path = _write(U1, "[1, 2]")
    assert hr.classify(path) == hr.CORRUPT


def test_rollback_restores_the_exact_prior_bytes():
    path = _slots_only()
    before = path.read_bytes()
    hr.apply(U1, OPERATOR, view=VIEW)
    assert path.read_bytes() != before
    assert hr.rollback(U1)["outcome"] == "restored"
    assert path.read_bytes() == before
    with pytest.raises(hr.RepairError, match="nothing"):
        hr.rollback(U1)


def test_rollback_of_a_repair_that_created_the_record_removes_it():
    path = printer_state.state_path(U1)
    hr.apply(U1, OPERATOR, view=VIEW)
    assert path.exists()
    assert hr.rollback(U1)["outcome"] == "removed the record the repair created"
    assert not path.exists()


def test_rollback_after_later_slot_changes_keeps_them_and_reverts_only_the_repair():
    path = _slots_only()
    hr.apply(U1, OPERATOR, view=VIEW)

    def bind(state):
        state["filament_slots"]["2"] = {"spoolman_id": 12, "name": "Pink PLA", "material": "PLA",
                                        "hex": "FF69B4"}
    printer_state.update(bind, U1)
    result = hr.rollback(U1)
    record = _read(path)
    assert result["outcome"].startswith("reverted")
    assert "nozzle" not in record and "bed_mm" not in record and "fact_provenance" not in record
    assert set(record["filament_slots"]) == {"1", "2", "4"}
    assert record["filament_slots"]["1"] == SLOTS["1"]


def test_selective_rollback_restores_a_preexisting_malformed_nozzle_parent():
    path = _write(U1, {"nozzle": "legacy-value", "filament_slots": json.loads(json.dumps(SLOTS))})
    hr.apply(U1, OPERATOR, view=VIEW)

    def bind(state):
        state["filament_slots"]["2"] = {"spoolman_id": 12, "name": "Pink PLA", "material": "PLA",
                                        "hex": "FF69B4"}
    printer_state.update(bind, U1)
    result = hr.rollback(U1)
    record = _read(path)

    assert result["outcome"].startswith("reverted")
    assert record["nozzle"] == "legacy-value"
    assert set(record["filament_slots"]) == {"1", "2", "4"}
    assert not result.get("not_reverted")


@pytest.mark.parametrize("prior", ["bad", None, -1])
def test_selective_rollback_restores_a_preexisting_invalid_nozzle_leaf(prior):
    path = _write(U1, {"nozzle": {"diameter_mm": prior, "type": "brass"},
                       "filament_slots": json.loads(json.dumps(SLOTS))})
    hr.apply(U1, OPERATOR, view=VIEW)
    assert _read(path)["nozzle"]["diameter_mm"] == 0.4

    def bind(state):
        state["filament_slots"]["2"] = {"spoolman_id": 12, "name": "Pink PLA", "material": "PLA",
                                        "hex": "FF69B4"}
    printer_state.update(bind, U1)
    result = hr.rollback(U1)
    record = _read(path)

    assert result["outcome"].startswith("reverted")
    assert "diameter_mm" in record["nozzle"] and record["nozzle"]["diameter_mm"] == prior
    assert record["nozzle"]["type"] == "brass"
    assert set(record["filament_slots"]) == {"1", "2", "4"}


def test_selective_rollback_after_a_legacy_key_migration_keeps_later_changes():
    path = _write(U1, {"ifs_slots": json.loads(json.dumps(SLOTS))})
    hr.apply(U1, OPERATOR, view=VIEW)

    def bind(state):
        state["filament_slots"]["2"] = {"spoolman_id": 12, "name": "Pink PLA", "material": "PLA",
                                        "hex": "FF69B4"}
    printer_state.update(bind, U1)
    result = hr.rollback(U1)
    record = _read(path)

    assert result["outcome"].startswith("reverted")
    assert "nozzle" not in record
    assert set(record["filament_slots"]) == {"1", "2", "4"}


def test_a_second_repair_rolls_back_to_the_first_repairs_values():
    path = _slots_only()
    hr.apply(U1, OPERATOR, view=VIEW)
    hr.apply(U1, {"nozzle_diameter_mm": 0.6}, view=VIEW, replace=True)
    hr.rollback(U1)
    assert _read(path)["nozzle"]["diameter_mm"] == 0.4


def test_failure_during_the_final_replace_leaves_the_original_and_rollback_succeeds(monkeypatch):
    path = _slots_only()
    before = path.read_bytes()
    real = printer_state.atomic_write_json

    def failing(target, data):
        if str(target) == str(path):
            raise OSError("simulated disk failure during the replace")
        return real(target, data)

    monkeypatch.setattr(printer_state, "atomic_write_json", failing)
    with pytest.raises(OSError):
        hr.apply(U1, OPERATOR, view=VIEW)
    assert path.read_bytes() == before                      # the original is untouched
    assert path.with_name(path.name + ".repair-journal").exists()
    plan = hr.plan(U1, OPERATOR, view=VIEW)
    assert plan["interrupted"] is True
    monkeypatch.setattr(printer_state, "atomic_write_json", real)
    assert hr.rollback(U1)["outcome"] == "restored"
    assert path.read_bytes() == before
    assert not path.with_name(path.name + ".repair-journal").exists()


def test_an_interrupted_repair_completes_when_repeated(monkeypatch):
    path = _slots_only()
    real = printer_state.atomic_write_json
    calls = {"n": 0}

    def failing_once(target, data):
        if str(target) == str(path) and calls["n"] == 0:
            calls["n"] += 1
            raise OSError("simulated crash")
        return real(target, data)

    monkeypatch.setattr(printer_state, "atomic_write_json", failing_once)
    with pytest.raises(OSError):
        hr.apply(U1, OPERATOR, view=VIEW)
    result = hr.apply(U1, OPERATOR, view=VIEW)
    assert result["applied"] and _read(path)["filament_slots"] == SLOTS
    assert not path.with_name(path.name + ".repair-journal").exists()


def test_legacy_ifs_slots_key_is_migrated_with_the_assignments_kept():
    path = _write(U1, {"ifs_slots": SLOTS})
    result = hr.apply(U1, OPERATOR, view=VIEW)
    record = _read(path)
    assert "ifs_slots" not in record and record["filament_slots"] == SLOTS
    assert any(c.get("action") == "rename legacy slots key" for c in result["changes"])


def test_an_unrelated_printer_record_is_not_touched():
    _slots_only(U1)
    other = _write(AD5X, {"nozzle": {"diameter_mm": 0.4, "type": "brass"}, "bed_mm": [235, 235],
                          "max_print_height_mm": 250, "filament_slots": {"2": {"spoolman_id": 2}}})
    before = other.read_bytes()
    hr.apply(U1, OPERATOR, view=VIEW)
    assert other.read_bytes() == before


def test_adding_a_u1_to_an_existing_ad5x_does_not_inherit_ad5x_facts():
    ad5x = _write(AD5X, {"nozzle": {"diameter_mm": 0.25, "type": "hardened_steel"}, "bed_mm": [235, 235],
                         "max_print_height_mm": 250, "z_offset_mm": -0.2, "z_offset_verified": True,
                         "calibration_authority": {"mode": "native", "operator_confirmed": True},
                         "calibration_baseline": {"native_zProbeOffset": -0.2},
                         "pressure_advance": {"value": 0.05}, "filament_slots": {"1": {"spoolman_id": 1}}})
    before = ad5x.read_bytes()
    result = hr.plan(U1, {}, view=VIEW)             # no record yet for the new U1
    assert result["state"] == hr.ABSENT
    candidate = result["candidate"]
    assert "nozzle" not in candidate and "z_offset_mm" not in candidate
    assert "calibration_authority" not in candidate and "calibration_baseline" not in candidate
    assert "pressure_advance" not in candidate
    assert candidate["bed_mm"] == [270.0, 270.0]    # the U1's own settings, not 235
    assert ad5x.read_bytes() == before


def test_repair_preview_uses_this_printers_settings_and_klipper_config_only():
    payload = {"result": {"status": {"configfile": {"config": {
        "stepper_x": {"position_min": "0", "position_max": "271"},
        "stepper_y": {"position_min": "0", "position_max": "335"},
        "stepper_z": {"position_min": "-2", "position_max": "270"},
    }}}}}
    limits = hr.read_printer_axis_limits("http://u1.test:7125", opener=lambda _url: payload)
    view = {**VIEW, "services": {"moonraker_url": "http://u1.test:7125"}}
    result = hr.plan(U1, {**OPERATOR, "axis_limits_mm": limits}, view=view)

    assert result["candidate"]["moonraker_url"] == "http://u1.test:7125"
    assert result["candidate"]["bed_mm"] == [270.0, 270.0]
    assert result["candidate"]["max_print_height_mm"] == 270.0
    assert result["candidate"]["axis_limits_mm"] == {"x": [0.0, 271.0], "y": [0.0, 335.0],
                                                       "z": [-2.0, 270.0]}
    provenance = result["candidate"]["fact_provenance"]
    assert provenance["moonraker_url"]["source"] == "settings"
    assert provenance["bed_mm"]["source"] == "settings"
    assert provenance["max_print_height_mm"]["source"] == "settings"
    assert provenance["axis_limits_mm"]["source"] == "printer"
    assert not printer_state.state_path(U1).exists()


def test_fresh_and_repaired_records_reach_the_same_readiness_from_the_same_facts():
    fresh = hr.apply("fresh", OPERATOR, view=VIEW)
    _slots_only("repaired")
    repaired = hr.apply("repaired", OPERATOR, view=VIEW)

    def verdict(result):
        return {k: (v["status"], v["value"]) for k, v in result["readiness"]["facts"].items()}

    assert verdict(fresh) == verdict(repaired)
    assert fresh["readiness"]["slice_ready"] and repaired["readiness"]["slice_ready"]


def test_calibration_requirement_is_reported_unknown_for_a_native_screen_adapter():
    class Native:
        has_native_screen = True

    _slots_only()
    result = hr.plan(U1, OPERATOR, view=VIEW, adapter=Native())
    calibration = result["readiness"]["calibration"]
    assert calibration["status"] == "unknown" and "borrowed" in calibration["recovery"]
    assert "z_offset_mm" not in result["candidate"]


def test_an_observed_value_that_disagrees_is_reported_as_expected_versus_observed():
    _slots_only()
    hr.apply(U1, OPERATOR, view=VIEW)
    record = _read(printer_state.state_path(U1))
    report = hr.readiness(record, expected={"nozzle.diameter_mm": 0.6})
    fact = report["facts"]["nozzle.diameter_mm"]
    assert fact["status"] == "conflict" and fact["expected"] == 0.6 and fact["observed"] == 0.4


def test_slot_updates_racing_a_repair_neither_erase_hardware_nor_lose_slots():
    path = _slots_only()
    errors = []

    def slot_writer(n):
        try:
            for i in range(20):
                def mutate(state, i=i):
                    state.setdefault("filament_slots", {})[str(2 + n)] = {"spoolman_id": 100 * n + i}
                printer_state.update(mutate, U1)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=slot_writer, args=(n,)) for n in (0, 1)]
    for t in threads:
        t.start()
    hr.apply(U1, OPERATOR, view=VIEW)
    for t in threads:
        t.join()
    assert not errors
    record = _read(path)
    assert record["nozzle"]["diameter_mm"] == 0.4          # the slot writers did not erase hardware
    assert set(record["filament_slots"]) >= {"1", "2", "3", "4"}
    assert record["filament_slots"]["1"] == SLOTS["1"]


def _run_cli(monkeypatch, *args):
    """The operator entry point: `python3 -m print_handy.core.printer_state repair ...`."""
    monkeypatch.setattr("sys.argv", ["printer_state", "repair", *args])
    with pytest.raises(SystemExit) as stop:
        printer_state.main()
    return stop.value.code


def test_cli_repair_previews_then_applies_then_rolls_back(monkeypatch, capsys):
    pid = printer_state.default_printer_id()
    path = _slots_only(pid)
    before = path.read_bytes()
    flags = ("--nozzle", "0.4", "--nozzle-type", "brass")
    # Preview names what is missing and writes nothing.
    assert _run_cli(monkeypatch) == 2
    assert "still missing: nozzle.diameter_mm" in capsys.readouterr().out
    assert path.read_bytes() == before
    assert _run_cli(monkeypatch, *flags) == 2 and path.read_bytes() == before
    assert "Preview only" in capsys.readouterr().out
    # Apply writes and keeps the slots, while reporting start fields it was not given.
    assert _run_cli(monkeypatch, *flags, "--apply") == 2
    record = _read(path)
    assert record["filament_slots"] == SLOTS and record["nozzle"]["diameter_mm"] == 0.4
    # Rollback restores the exact earlier bytes.
    with pytest.raises(SystemExit) as stop:
        monkeypatch.setattr("sys.argv", ["printer_state", "repair", "--rollback"])
        printer_state.main()
    assert stop.value.code == 0 and path.read_bytes() == before


def test_cli_refuses_stock_nozzle_type_with_a_plain_message(monkeypatch, capsys):
    path = _slots_only(printer_state.default_printer_id())
    before = path.read_bytes()
    code = _run_cli(monkeypatch, "--nozzle", "0.4", "--nozzle-type", "stock", "--apply")
    assert code == 2 and "stock" in capsys.readouterr().err and path.read_bytes() == before
