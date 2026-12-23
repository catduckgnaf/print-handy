"""A hardware record without a Moonraker URL takes its printer's URL from settings.

Snapmaker U1, 2026-12-17: the U1's record was written by hand to unblock slicing and never
carried ``moonraker_url``. The pre-start idle check read ``state["moonraker_url"]`` and the
start was refused with a bare KeyError, posted as "check the printer screen". Settings
already named the U1's address. Everything here is temp files; no printer is contacted.
"""
import asyncio
import json

import pytest

from print_handy import settings
from print_handy.core import prepared_intake, printer_state
from print_handy.runtime import print_next

U1 = "snapmaker-u1"
U1_URL = "http://u1.test:7125"
AD5X_URL = "http://ad5x.test:7125"


@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    config = tmp_path / "roster.yaml"
    config.write_text("printers:\n"
                      f"  - id: flashforge-ad5x\n    model: flashforge.ad5x\n    moonraker_url: {AD5X_URL}\n"
                      f"  - id: {U1}\n    model: snapmaker.u1\n    moonraker_url: {U1_URL}\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))
    return tmp_path / "state"


def _write(printer_id, data):
    path = printer_state.state_path(printer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def test_record_without_url_gets_its_own_printers_url():
    path = _write(U1, {"printer": "Snapmaker U1", "filament_slots": {}, "spool": {}})
    assert printer_state.load(U1)["moonraker_url"] == U1_URL
    # Filled in memory only: the stored record is not rewritten by a read.
    assert "moonraker_url" not in json.loads(path.read_text())


def test_settings_name_the_address_and_a_stored_url_is_only_the_fallback(monkeypatch):
    _write(U1, {"printer": "Snapmaker U1", "moonraker_url": ""})
    assert printer_state.load(U1)["moonraker_url"] == U1_URL
    # #2230: a stored URL used to win, so after an address change in settings the
    # upload and start went to the old address and everything else to the new one.
    path = _write(U1, {"printer": "Snapmaker U1", "moonraker_url": "http://old.test:7125"})
    assert printer_state.load(U1)["moonraker_url"] == U1_URL
    assert json.loads(path.read_text())["moonraker_url"] == "http://old.test:7125"
    # Settings that name no address leave the record as stored.
    view = settings.view_for(U1)
    view["services"]["moonraker_url"] = ""
    monkeypatch.setattr(settings, "view_for", lambda *_a, **_k: view)
    assert printer_state.load(U1)["moonraker_url"] == "http://old.test:7125"


def test_default_printer_record_uses_the_default_printers_url():
    _write("flashforge-ad5x", {"printer": "AD5X"})
    assert printer_state.load()["moonraker_url"] == AD5X_URL


def test_internal_error_in_the_idle_check_is_not_posted_as_a_printer_problem(tmp_path):
    gcode = tmp_path / "plate_1.gcode"
    gcode.write_text("G28\n")
    target = {"gcode": str(gcode), "gcode_sha256": print_next._sha256(gcode)}

    def broken():
        raise KeyError("moonraker_url")
    ok, detail = asyncio.run(print_next.start(target, idle_check=broken, claims_dir=tmp_path / "claims"))
    assert not ok and detail.startswith("REFUSED: fresh printer check failed: internal error (KeyError")
    post = prepared_intake.plain_start_failure(detail)
    assert "internal error" in post and "printer screen" not in post
    assert not (tmp_path / "claims").exists()


def test_a_stated_readiness_problem_keeps_its_wording(tmp_path):
    gcode = tmp_path / "plate_1.gcode"
    gcode.write_text("G28\n")
    target = {"gcode": str(gcode), "gcode_sha256": print_next._sha256(gcode)}

    def busy():
        raise RuntimeError("printer is not idle (printing, x.gcode, Printing)")
    ok, detail = asyncio.run(print_next.start(target, idle_check=busy, claims_dir=tmp_path / "claims"))
    assert not ok and "internal error" not in detail and "printer is not idle" in detail
