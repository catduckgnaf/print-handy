"""Bed preheat eligibility: ``BedPreheat.for_printer`` runs unpatched against a real roster (#2209).

The tests in ``test_bed_preheat.py`` build ``BedPreheat`` directly or patch ``for_printer`` out, so
the rules that decide which printer may be preheated at all were never exercised: Moonraker only,
no native screen (the AD5X's idle guard reads the screen's own bed target), a known material bed
temperature and a Moonraker address. Here the roster, the adapters and the hardware-record loader
are the real ones; only the Moonraker transport is an in-memory fake. No printer is contacted.
"""
import json

import pytest

from print_handy import settings
from print_handy.core import printer_state
from print_handy.launch import preheat

AD5X, U1, A1 = "flashforge-ad5x", "snapmaker-u1", "bambu-a1"
MOONRAKER = {AD5X: "http://ad5x.test:7125", U1: "http://u1.test:7125"}


class FakeMoonraker:
    """An idle printer with cold heaters; every G-code script is recorded."""

    def __init__(self, state="standby", bed=0.0, nozzle=0.0):
        self.status = {"print_stats": {"state": state}, "idle_timeout": {"state": "Idle"},
                       "heater_bed": {"target": bed}, "extruder": {"target": nozzle}}
        self.scripts = []

    def query(self, path):
        return {key: dict(value) for key, value in self.status.items()}

    def script(self, gcode):
        self.scripts.append(gcode)
        if gcode.startswith("M140 S"):
            self.status["heater_bed"]["target"] = float(gcode.split("S", 1)[1])


@pytest.fixture(autouse=True)
def roster(tmp_path, monkeypatch):
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    config = tmp_path / "roster.yaml"
    config.write_text(
        "printers:\n"
        f"  - id: {AD5X}\n    model: flashforge.ad5x\n    moonraker_url: {MOONRAKER[AD5X]}\n"
        f"  - id: {U1}\n    model: snapmaker.u1\n    moonraker_url: {MOONRAKER[U1]}\n"
        f"  - id: {A1}\n    model: bambulab.a1\n    lan_host: 192.0.2.64\n"
        '    lan_serial: "00M00A000000000"\n')
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))
    record = printer_state.state_path(U1)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"printer": "Snapmaker U1", "filament_slots": {}, "spool": {}}))
    preheat._active.clear()
    yield
    preheat._active.clear()


@pytest.fixture
def fake(monkeypatch):
    printer = FakeMoonraker()
    monkeypatch.setattr(preheat, "_moonraker_transport", lambda state: (printer.query, printer.script))
    return printer


def test_the_ad5x_is_never_offered_a_preheat_because_its_screen_guard_needs_a_cold_bed(fake):
    with pytest.raises(preheat.PreheatRefused, match="screen guard"):
        preheat.BedPreheat.for_printer(AD5X, ["PLA"])
    assert fake.scripts == []


def test_a_printer_that_is_not_moonraker_is_refused(fake):
    with pytest.raises(preheat.PreheatRefused, match="Moonraker"):
        preheat.BedPreheat.for_printer(A1, ["PLA"])
    assert fake.scripts == []


def test_the_u1_gets_a_bed_only_preheat_at_the_lowest_material_bed(fake):
    session = preheat.BedPreheat.for_printer(U1, ["PLA", "PETG"])
    assert session.printer_id == U1 and session.target_c == preheat.bed_target_c(["PLA"])
    note = session.heat()
    assert fake.scripts == [f"M140 S{session.target_c:g}"] and f"{session.target_c:g}" in note
    assert not any(line.startswith(("M104", "M109")) for line in fake.scripts)


def test_an_unknown_material_bed_is_refused_before_anything_is_sent(fake):
    with pytest.raises(preheat.PreheatRefused, match="not known"):
        preheat.BedPreheat.for_printer(U1, ["PLA", "unobtainium"])
    with pytest.raises(preheat.PreheatRefused, match="not known"):
        preheat.BedPreheat.for_printer(U1, [])
    assert fake.scripts == []


def test_a_record_with_no_moonraker_address_is_refused(fake, monkeypatch):
    monkeypatch.setattr(printer_state, "load", lambda printer_id=None: {})
    with pytest.raises(preheat.PreheatRefused, match="Moonraker address"):
        preheat.BedPreheat.for_printer(U1, ["PLA"])
    assert fake.scripts == []


@pytest.mark.parametrize("kw", [{"state": "printing"}, {"state": "paused"}, {"bed": 70.0}, {"nozzle": 200.0}])
def test_a_u1_that_is_busy_or_already_heating_is_not_preheated(monkeypatch, kw):
    printer = FakeMoonraker(**kw)
    monkeypatch.setattr(preheat, "_moonraker_transport", lambda state: (printer.query, printer.script))
    session = preheat.BedPreheat.for_printer(U1, ["PLA"])
    with pytest.raises(preheat.PreheatRefused):
        session.check()
    with pytest.raises(preheat.PreheatRefused):
        session.heat()
    assert printer.scripts == []


def test_the_u1_bed_ceiling_comes_from_the_real_printer_profile(fake):
    session = preheat.BedPreheat.for_printer(U1, ["PLA"])
    refusal = session._ceiling_refusal
    assert refusal is not None and refusal(session.target_c) is None
    assert "ceiling" in (refusal(10_000.0) or "")
