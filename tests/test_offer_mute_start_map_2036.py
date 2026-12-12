"""Shared names across printers: offers, mutes and start maps stay per printer (#2036, criterion 2).

Three paths read one install-wide value where each printer needs its own:

* The empty-bed next-plate offer (#621) lived in one slot every listener read,
  so a plate one printer finished was offered on another printer's camera
  verdict, in that other printer's channel.
* The per-print watchdog mute (#476) was keyed by file and print identity. Every
  printer's Moonraker numbers its own history, so two printers can run one file
  under one job id, and a mute on one silenced the other.
* The start record read the default printer's adapter for a job routed to
  another printer, so a secondary multi-slot printer lost its slot map when the
  default printer is single slot.

Offline only: Moonraker, the camera, the vision model and chat are fakes; no
printer is contacted.
"""
import asyncio
import copy
import json
import time
from unittest import mock

import pytest

from print_handy import settings
from print_handy.gcode import tool_map
from print_handy.jobs import store as jobs_store
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import _config, next_plate_offer, print_next, print_records
from print_handy.runtime import moonraker_event_listener as mel
from print_handy.runtime import print_alert_buttons as pab
from tests.bound_names import patch_bound
from tests.test_printer_scoping_2036 import (GARAGE, SHARED, WORKSHOP, as_listener as as_listener,
                                             fleet as fleet)

GARAGE_PLAN, WORKSHOP_PLAN = "plan-garage", "plan-workshop"


@pytest.fixture
def offers(tmp_path, monkeypatch):
    path = tmp_path / "next_plate_offer.json"
    monkeypatch.setenv("PRINT_HANDY_NEXT_PLATE_OFFER", str(path))
    monkeypatch.setattr(print_next, "load_plan", lambda plan_id: {"plan_id": plan_id})
    monkeypatch.setattr(print_records, "remaining_plate_choices",
                        lambda plan: [{"id": f"{plan['plan_id']}-p2", "label": "Plate 2"}])
    monkeypatch.setattr(print_next, "plate_choice_label", lambda part: part["label"])
    return path


def _bed_look(monkeypatch, verdict="empty_idle"):
    """A listener's empty-bed look with a fake camera and verdict; returns what it posted."""
    posted = []
    monkeypatch.setattr(mel, "log", lambda line: None)
    monkeypatch.setattr(mel, "warn", lambda line: None)
    monkeypatch.setattr(mel, "_camera_snapshot_bytes", lambda: b"frame")
    monkeypatch.setattr(mel._visual_watch, "frame_dark", lambda image: False)
    monkeypatch.setattr(mel, "_visual_verdict", lambda image, prompt, idle=False: (verdict, "bed"))
    monkeypatch.setattr(mel, "post_bed_clear_offer", lambda choice: posted.append(choice) or True)
    monkeypatch.setattr(mel, "post", lambda text, **kw: posted.append(text) or True)

    def look():
        listener = mel.Listener()
        listener.state = "standby"
        monkeypatch.setattr(listener, "_watch_ready", lambda: True)
        asyncio.run(listener.offer_next_plate_if_clear())
    return look, posted


def test_a_plate_one_printer_finished_is_offered_only_on_its_own_bed(fleet, offers, as_listener, monkeypatch):
    as_listener(GARAGE)
    next_plate_offer.remember(GARAGE_PLAN)  # what the garage listener's plate picker records
    look, posted = _bed_look(monkeypatch)
    as_listener(WORKSHOP)
    assert next_plate_offer.due() is False
    look()  # the workshop's camera sees its own empty bed
    assert posted == []
    as_listener(GARAGE)
    assert next_plate_offer.due() is True  # the workshop's look did not use up the garage's offer
    look()
    assert [choice["plan_id"] for choice in posted] == [GARAGE_PLAN]


def test_two_printers_keep_their_own_offers_and_a_dismiss_ends_only_its_plan(
        fleet, offers, as_listener, monkeypatch):
    as_listener(GARAGE)
    next_plate_offer.remember(GARAGE_PLAN)
    as_listener(WORKSHOP)
    next_plate_offer.remember(WORKSHOP_PLAN)
    look, posted = _bed_look(monkeypatch)
    look()
    as_listener(GARAGE)
    look()
    assert [choice["plan_id"] for choice in posted] == [WORKSHOP_PLAN, GARAGE_PLAN]
    as_listener(GARAGE)
    next_plate_offer.remember(GARAGE_PLAN)  # the garage finished another plate of its plan
    as_listener(None)  # the bot serves no printer and dismisses the garage offer by its plan
    next_plate_offer.clear(GARAGE_PLAN)
    as_listener(GARAGE)
    assert next_plate_offer.due() is False
    as_listener(WORKSHOP)
    assert next_plate_offer._load()["plan_id"] == WORKSHOP_PLAN


def test_an_offer_written_before_the_split_is_the_default_printers(fleet, offers, as_listener, monkeypatch):
    offers.write_text(json.dumps({"plan_id": GARAGE_PLAN, "said": [], "checked_at": 0}))
    look, posted = _bed_look(monkeypatch)
    as_listener(WORKSHOP)
    look()
    assert posted == []
    as_listener(GARAGE)  # the default printer
    look()
    assert [choice["plan_id"] for choice in posted] == [GARAGE_PLAN]
    assert "plan_id" not in json.loads(offers.read_text())  # moved under the default printer


@pytest.mark.parametrize("identity", ["job:00002A", None])
def test_a_watchdog_mute_on_one_printer_leaves_the_other_printer_watched(
        fleet, as_listener, identity, tmp_path, monkeypatch):
    monkeypatch.setattr(pab, "STATE", tmp_path / "alerts.json")
    alert = {"kind": "visual", "filename": SHARED,
             **pab.alert_fields(printer_id=GARAGE, identity=identity)}
    assert "Camera checks muted" in pab.handle_click("mute", alert)
    as_listener(WORKSHOP)
    assert pab.visual_muted(SHARED, identity) is False
    as_listener(GARAGE)
    assert pab.visual_muted(SHARED, identity) is True


def test_a_mute_recorded_before_the_split_still_holds(fleet, as_listener, tmp_path, monkeypatch):
    monkeypatch.setattr(pab, "STATE", tmp_path / "alerts.json")
    key = pab._mute_key(SHARED, "job:00002A")  # the old key: no printer in it
    pab._save({pab._MUTE_STORE: {key: {"filename": SHARED, "identity": "job:00002A", "at": time.time()}}})
    as_listener(GARAGE)
    assert pab.visual_muted(SHARED, "job:00002A") is True


# ------------------------------------------------------------- start slot map

K1_FIRST = """
discord:
  chat_id: "111"
printers:
  - id: office-k1
    name: Office K1
    model: creality.k1
    moonraker_url: http://office.test:7125
  - id: garage-ad5x
    name: Garage AD5X
    model: flashforge.ad5x
    chat_id: "222"
    moonraker_url: http://garage.test:7125
"""


def test_a_secondary_ad5x_start_records_its_slot_map_behind_a_single_slot_default(tmp_path, monkeypatch):
    local = tmp_path / "fleet.yaml"
    local.write_text(K1_FIRST)
    data = settings.load(home=settings.HOME, local=local, environ={})
    data["paths"] = copy.deepcopy(_config.cfg()["paths"])
    monkeypatch.setattr(settings, "_override", data)
    monkeypatch.setattr(_config, "_override", data)
    assert settings.default_printer_id() == "office-k1"
    g = tmp_path / "job" / "out" / "two_color.gcode"
    g.parent.mkdir(parents=True)
    g.write_text(tool_map.format_line({0: tool_map.entry(1), 1: tool_map.entry(2)}) + "\n"
                 "START_PRINT EXTRUDER_TEMP=220 BED_TEMP=60\nT0\nG1 X1\nT1\nG1 X2\n")
    job = {"title": "Two color", "gcode": str(g), "printer_model": "flashforge.ad5x", "printer_id": "garage-ad5x"}
    (tmp_path / "job" / "JOB.json").write_text(json.dumps(job))
    slots = {str(n): {"spoolman_id": 10 + n, "material": "PLA", "hex": "#000000",
                      "physical_color_verified": True} for n in (1, 2)}
    state = {"printer": "Garage AD5X", "moonraker_url": "http://garage.test:7125",
             "temps_c": {"nozzle": 220, "bed": 60}, "nozzle": {"diameter_mm": 0.4, "type": "brass"},
             "spool": {}, "filament_slots": slots}
    context_path = tmp_path / "print_handy_context.json"
    monkeypatch.setattr(print_records, "PRINTS_DIR", tmp_path / "Prints")
    with patch_bound(jobs_store, "_job_for_gcode", return_value=job), \
            mock.patch.object(launch_print_now.printer_state, "load", return_value=state), \
            patch_bound(jobs_store, "CONTEXT", context_path):
        launch_print_now._record_start_with_context(str(g), "two_color.gcode", started_at="2026-12-12T12:00:00Z",
                                                    print_number=7)
    side = json.loads(context_path.read_text())
    context = (side.get("printers") or {}).get("garage-ad5x") or side["jobs"]
    assert context["two_color.gcode"]["tool_to_physical_slot"] == {"0": 1, "1": 2}
