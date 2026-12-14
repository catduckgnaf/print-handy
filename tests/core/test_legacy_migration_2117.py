"""Legacy single-printer migration end to end (#2117, phase 1, slice 5).

Covers adding a printer to an install that still runs on the legacy single-printer settings,
clean U1 and AD5X installs, adding a U1 to an existing AD5X, and fresh-versus-repaired
equivalence across adapters. Every case runs on temp files through the real settings loader and
the real roster writer and hardware-record code with sanitized documentation addresses
(192.0.2.x). No printer, Moonraker, Spoolman or other service is contacted; these are simulated
results, not physical observations.
"""
import json
from pathlib import Path

import pytest
import yaml

from print_handy import printers, roster_write, settings
from print_handy.core import hardware_repair as hr
from print_handy.core import printer_state

HOME = settings.HOME
AD5X_ID = "garage-ad5x"
SLOTS = {"1": {"spoolman_id": 11, "name": "White PLA", "material": "PLA", "hex": "FFFFFF"},
         "2": {"spoolman_id": 12, "name": "Pink PLA", "material": "PLA", "hex": "FF69B4"},
         "4": {"spoolman_id": 14, "name": "Green PLA", "material": "PLA", "hex": "2E8B57"}}

LEGACY_AD5X = """
discord:
  chat_id: "111"
printer:
  model: flashforge.ad5x
  name: Garage AD5X
services:
  moonraker_url: http://192.0.2.10:7125
  spoolman_url: http://spoolman.test:8000
"""

FACTS = {"nozzle_diameter_mm": "0.4mm", "nozzle_type": "hardened_steel"}

NEW_U1 = {"id": "bench-u1", "model": "snapmaker.u1", "name": "Bench U1",
          "moonraker_url": "http://192.0.2.11:7125"}

# One clean single-printer install per adapter family the roster supports.
CLEAN = {
    "flashforge.ad5x": ("printer:\n  model: flashforge.ad5x\n  name: Bench AD5X\n"
                        "services:\n  moonraker_url: http://192.0.2.10:7125\n"),
    "snapmaker.u1": ("printer:\n  model: snapmaker.u1\n  name: Bench U1\n"
                     "services:\n  moonraker_url: http://192.0.2.11:7125\n"),
    "creality.ender3v3ke": ("printer:\n  model: creality.ender3v3ke\n  name: Bench Ender\n"
                            "services:\n  moonraker_url: http://192.0.2.12:7125\n"),
    "bambulab.a1": ("printer:\n  model: bambulab.a1\n  name: Bench A1\n"
                    "bambu:\n  lan_host: 192.0.2.60\n  lan_serial: \"00M00A000000000\"\n"
                    "  lan_access_code_env: BAMBU_LAN_PASSWORD_A1\n"),
}


@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    return tmp_path / "state"


def _write(tmp_path, text, name="local.yaml"):
    path = tmp_path / name
    path.write_text(text)
    return path


def _load(path, environ=None):
    return settings.load(home=HOME, local=path, environ=environ or {})


def _add(path, entry, **kw):
    kw.setdefault("environ", {})
    kw.setdefault("home", HOME)
    kw.setdefault("timestamp", "20261214-120000")
    return roster_write.add_printer(entry, config_path=path, **kw)


def _record(printer_id, data):
    path = printer_state.state_path(printer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")
    return path


def _verdict(readiness):
    return {key: (fact["status"], fact["value"]) for key, fact in readiness["facts"].items()}


# ------------------------------------------- a roster that inherits legacy settings

def test_adding_a_printer_keeps_the_legacy_printer_identity_and_its_state_record(tmp_path):
    path = _write(tmp_path, LEGACY_AD5X)
    before = _load(path)
    assert [entry["id"] for entry in before["printers"]] == [AD5X_ID]
    record = _record(AD5X_ID, {"printer": "Garage AD5X", "filament_slots": SLOTS,
                               "nozzle": {"diameter_mm": 0.4, "type": "hardened_steel"},
                               "bed_mm": [220.0, 220.0], "max_print_height_mm": 220.0})
    bytes_before = record.read_bytes()

    result = _add(path, NEW_U1)

    after = _load(path)
    assert result["converted"] is True
    assert [entry["id"] for entry in after["printers"]] == [AD5X_ID, "bench-u1"]
    # The default printer is still the one the legacy install ran, so its record is still found.
    assert settings.default_printer_id(after) == settings.default_printer_id(before) == AD5X_ID
    assert printer_state.state_path(AD5X_ID) == record
    assert record.read_bytes() == bytes_before
    assert printer_state.load(AD5X_ID)["filament_slots"] == SLOTS
    # Global Spoolman wiring and the channel stay shared and untouched.
    assert after["services"]["spoolman_url"] == before["services"]["spoolman_url"]
    assert after["discord"]["chat_id"] == before["discord"]["chat_id"]
    # The converted first entry keeps the connection the legacy install used.
    assert after["printers"][0]["moonraker_url"] == before["printers"][0]["moonraker_url"]
    assert after["printers"][0]["model"] == "flashforge.ad5x"


def test_preview_validates_current_and_proposed_settings_and_writes_nothing(tmp_path):
    path = _write(tmp_path, LEGACY_AD5X)
    before = path.read_bytes()

    planned = _add(path, NEW_U1, apply=False)

    assert planned["applied"] is False and planned["converted"] is True
    assert planned["printer_ids"] == [AD5X_ID, "bench-u1"]
    assert [row["id"] for row in planned["before"]] == [AD5X_ID]
    assert [row["id"] for row in planned["after"]] == [AD5X_ID, "bench-u1"]
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["local.yaml"]   # no backup, no temp file
    # Applying what was previewed gives exactly the previewed roster.
    applied = _add(path, NEW_U1)
    assert applied["printer_ids"] == planned["printer_ids"]
    assert [entry["id"] for entry in _load(path)["printers"]] == planned["printer_ids"]


def test_legacy_keys_only_in_the_user_settings_file_are_reported_by_name_and_then_moved(tmp_path):
    # The #1987 shape: the printer connection lives in the operator's own file, not the roster file.
    path = _write(tmp_path, "discord:\n  chat_id: \"111\"\nprinter:\n  model: flashforge.ad5x\n"
                            "  name: Garage AD5X\n")
    user = _write(tmp_path, "services:\n  moonraker_url: http://192.0.2.10:7125\n"
                            "  spoolman_url: http://spoolman.test:8000\n", name="settings.yaml")
    env = {"PRINT_HANDY_USER_CONFIG": str(user)}
    local_before, user_before = path.read_bytes(), user.read_bytes()
    current = _load(path, env)
    assert current["printers"][0]["moonraker_url"] == "http://192.0.2.10:7125"

    planned = _add(path, NEW_U1, environ=env, apply=False)
    assert planned["stripped_keys"] and any("moonraker_url" in key for key in planned["stripped_keys"])
    assert path.read_bytes() == local_before and user.read_bytes() == user_before

    _add(path, NEW_U1, environ=env)
    after = _load(path, env)
    assert [entry["id"] for entry in after["printers"]] == [AD5X_ID, "bench-u1"]
    assert after["printers"][0]["moonraker_url"] == "http://192.0.2.10:7125"
    assert after["services"]["spoolman_url"] == "http://spoolman.test:8000"   # global key stays
    assert "moonraker_url" not in (yaml.safe_load(user.read_text()).get("services") or {})
    assert (tmp_path / "settings.yaml.bak-20261214-120000").read_bytes() == user_before


def test_credentials_are_never_printed_in_plans_refusals_or_output(tmp_path, capsys):
    secret = "hunter2-SECRET"
    text = LEGACY_AD5X.replace("http://192.0.2.10:7125", f"http://operator:{secret}@192.0.2.10:7125")
    path = _write(tmp_path, text)

    planned = _add(path, NEW_U1, apply=False)
    assert secret not in json.dumps(planned, default=str)

    # An environment layer that blocks the write is named by variable, never by value.
    env = {"PRINT_HANDY__SERVICES__MOONRAKER_URL": f"http://192.0.2.99:7125/?token={secret}"}
    with pytest.raises(roster_write.RosterWriteError) as err:
        _add(path, NEW_U1, environ=env)
    assert "PRINT_HANDY__SERVICES__MOONRAKER_URL" in str(err.value) and secret not in str(err.value)

    # A refused candidate does not echo the stored connection either.
    bad = {"id": "bench-x", "model": "flashforge.ad5x", "name": "Bench X", "host": "192.0.2.5"}
    with pytest.raises(roster_write.RosterWriteError) as err:
        _add(path, bad)
    assert secret not in str(err.value)
    assert path.read_text() == text
    out = capsys.readouterr()
    assert secret not in out.out and secret not in out.err


def test_a_legacy_measured_build_volume_stays_with_the_printer_it_was_measured_on(tmp_path):
    text = LEGACY_AD5X.replace("  name: Garage AD5X\n",
                               "  name: Garage AD5X\n  bed_mm: [230.0, 225.0]\n"
                               "  max_print_height_mm: 210.0\n")
    path = _write(tmp_path, text)
    before = _load(path)
    assert before["printer"]["bed_mm"] == [230.0, 225.0]

    _add(path, NEW_U1)

    after = _load(path)
    ad5x, u1 = after["printers"]
    assert ad5x["bed_mm"] == [230.0, 225.0] and ad5x["max_print_height_mm"] == 210.0
    u1_view = settings.view_for("bench-u1", after)
    assert u1_view["printer"]["bed_mm"] == [270.0, 270.0]        # the U1's own, never the AD5X's
    assert u1_view["printer"]["max_print_height_mm"] == 270.0
    assert settings.view_for(AD5X_ID, after)["printer"]["bed_mm"] == [230.0, 225.0]


def test_a_legacy_nozzle_diameter_stays_with_the_printer_it_was_set_for(tmp_path):
    text = LEGACY_AD5X.replace("  name: Garage AD5X\n",
                               "  name: Garage AD5X\n  nozzle_diameter_mm: 0.6\n")
    path = _write(tmp_path, text)
    assert _load(path)["printer"]["nozzle_diameter_mm"] == 0.6

    _add(path, NEW_U1)

    after = _load(path)
    assert settings.view_for(AD5X_ID, after)["printer"]["nozzle_diameter_mm"] == 0.6
    assert settings.view_for("bench-u1", after)["printer"]["nozzle_diameter_mm"] == 0.4


# ------------------------------------------------------------------ clean installs

@pytest.mark.parametrize("model", ["flashforge.ad5x", "snapmaker.u1"])
def test_clean_install_seeds_only_that_printers_own_facts_and_claims_nothing_loaded(tmp_path, model):
    data = _load(_write(tmp_path, CLEAN[model]))
    printer_id = settings.default_printer_id(data)
    defaults = printers.MODELS[model].defaults()["printer"]

    assert printer_state.seed_hardware_record(printer_id, data) is True

    record = printer_state.load(printer_id)
    assert record["bed_mm"] == [float(v) for v in defaults["bed_mm"]]
    assert record["max_print_height_mm"] == float(defaults["max_print_height_mm"])
    assert record["spool"] == {} and record["filament_slots"] == {}
    assert not record.get("z_offset_verified")
    assert printer_state.seed_hardware_record(printer_id, data) is False   # never overwritten
    assert [p.parent.name for p in printer_state.state_root().glob("printers/*/printer_hardware.json")] \
        == [printer_id]


def test_clean_ad5x_and_u1_installs_do_not_share_or_borrow_each_others_records(tmp_path):
    ad5x = _load(_write(tmp_path, CLEAN["flashforge.ad5x"], name="ad5x.yaml"))
    u1 = _load(_write(tmp_path, CLEAN["snapmaker.u1"], name="u1.yaml"))
    printer_state.seed_hardware_record("bench-ad5x", ad5x)
    printer_state.seed_hardware_record("bench-u1", u1)
    assert printer_state.load("bench-ad5x")["bed_mm"] == [220.0, 220.0]
    assert printer_state.load("bench-u1")["bed_mm"] == [270.0, 270.0]
    assert printer_state.state_path("bench-ad5x") != printer_state.state_path("bench-u1")


# ----------------------------------------------------- adding a U1 to an existing AD5X

def test_adding_a_u1_to_an_existing_ad5x_gives_the_u1_its_own_record_and_leaves_the_ad5x_alone(tmp_path):
    path = _write(tmp_path, LEGACY_AD5X)
    ad5x_record = _record(AD5X_ID, {
        "printer": "Garage AD5X", "filament_slots": SLOTS, "spool": {"spoolman_id": 11},
        "nozzle": {"diameter_mm": 0.25, "type": "hardened_steel"}, "bed_mm": [235.0, 235.0],
        "max_print_height_mm": 250.0, "z_offset_mm": -0.2, "z_offset_verified": True})
    ad5x_bytes = ad5x_record.read_bytes()

    _add(path, NEW_U1)
    data = _load(path)
    u1_view = settings.view_for("bench-u1", data)
    assert printer_state.seed_hardware_record("bench-u1", u1_view) is True

    u1 = printer_state.load("bench-u1")
    assert u1["bed_mm"] == [270.0, 270.0] and u1["max_print_height_mm"] == 270.0
    assert u1["filament_slots"] == {} and u1["spool"] == {}
    assert u1["nozzle"]["diameter_mm"] != 0.25           # not the AD5X's nozzle
    assert "z_offset_mm" not in u1 and not u1.get("z_offset_verified")
    assert u1["moonraker_url"] == "http://192.0.2.11:7125"
    assert ad5x_record.read_bytes() == ad5x_bytes
    assert settings.view_for(AD5X_ID, data)["services"]["moonraker_url"] == "http://192.0.2.10:7125"


def test_repairing_the_added_u1_never_touches_the_ad5x_mapping(tmp_path):
    path = _write(tmp_path, LEGACY_AD5X)
    ad5x_record = _record(AD5X_ID, {"printer": "Garage AD5X", "filament_slots": SLOTS})
    _add(path, NEW_U1)
    data = _load(path)
    u1_view = settings.view_for("bench-u1", data)
    _record("bench-u1", {"filament_slots": {"1": {"spoolman_id": 31, "name": "Red PLA"}}})
    ad5x_bytes = ad5x_record.read_bytes()

    result = hr.apply("bench-u1", FACTS, view=u1_view)

    assert result["applied"] and result["readiness"]["slice_ready"]
    assert printer_state.load("bench-u1")["filament_slots"]["1"]["spoolman_id"] == 31
    assert ad5x_record.read_bytes() == ad5x_bytes
    assert hr.classify(ad5x_record) == hr.INCOMPLETE          # nothing was repaired for the AD5X


# ------------------------------------------ fresh versus repaired across adapters

@pytest.mark.parametrize("model", sorted(CLEAN))
def test_fresh_and_repaired_records_reach_the_same_readiness_on_every_adapter(tmp_path, model):
    data = _load(_write(tmp_path, CLEAN[model]))
    fresh = hr.apply("fresh", FACTS, view=data)                      # no record yet
    _record("repaired", {"filament_slots": json.loads(json.dumps(SLOTS))})
    repaired = hr.apply("repaired", FACTS, view=data)                # slots-only record

    assert fresh["readiness"]["slice_ready"] and repaired["readiness"]["slice_ready"]
    assert _verdict(fresh["readiness"]) == _verdict(repaired["readiness"])
    fresh_saved, repaired_saved = printer_state.load("fresh"), printer_state.load("repaired")
    for key in ("bed_mm", "max_print_height_mm", "nozzle"):
        assert fresh_saved[key] == repaired_saved[key]
    assert repaired_saved["filament_slots"] == SLOTS and fresh_saved["filament_slots"] == {}


@pytest.mark.parametrize("model", sorted(CLEAN))
def test_a_repair_with_nothing_supplied_never_invents_a_nozzle_on_any_adapter(tmp_path, model):
    data = _load(_write(tmp_path, CLEAN[model]))
    _record("repaired", {"filament_slots": json.loads(json.dumps(SLOTS))})

    result = hr.apply("repaired", {}, view=data)

    assert result["readiness"]["slice_ready"] is False
    assert {"nozzle.diameter_mm", "nozzle.type"} <= set(result["readiness"]["blocking"])
    assert "nozzle" not in printer_state.load("repaired")
    assert printer_state.load("repaired")["filament_slots"] == SLOTS


def test_a_converted_roster_repairs_each_printer_from_its_own_view(tmp_path):
    path = _write(tmp_path, LEGACY_AD5X)
    _add(path, NEW_U1)
    data = _load(path)
    _record(AD5X_ID, {"filament_slots": json.loads(json.dumps(SLOTS))})
    _record("bench-u1", {"filament_slots": {"1": {"spoolman_id": 31}}})

    ad5x = hr.apply(AD5X_ID, FACTS, view=settings.view_for(AD5X_ID, data))
    u1 = hr.apply("bench-u1", FACTS, view=settings.view_for("bench-u1", data))

    assert ad5x["readiness"]["slice_ready"] and u1["readiness"]["slice_ready"]
    assert printer_state.load(AD5X_ID)["bed_mm"] == [220.0, 220.0]
    assert printer_state.load("bench-u1")["bed_mm"] == [270.0, 270.0]
    assert printer_state.load(AD5X_ID)["filament_slots"] == SLOTS
    assert printer_state.load("bench-u1")["filament_slots"]["1"]["spoolman_id"] == 31
