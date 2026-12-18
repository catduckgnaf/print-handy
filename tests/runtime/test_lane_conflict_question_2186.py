"""A lane/record conflict is asked in the printer channel, once, and both sync paths agree (#2186).

Live case, 2026-12-17 on the AD5X: slot 1's screen lane still named spool 19
(Bronze PLA+) while Print Handy's record and the loaded filament were spool 16
(Matte White PLA). Reconcile only logged the conflict, and `/spool sync` then
relinked the lane to 16 with no confirmation. Now reconcile opens the conflict
and the listener posts one question with a button per spool plus Skip; the
answer fixes whichever side is wrong; `/spool sync` never relinks a slot with
an open conflict. Fakes only: no network, no printer.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from print_handy import listeners as _listeners
from print_handy.runtime import moonraker_event_listener as listener
from print_handy.runtime import print_alert_buttons as pab
from print_handy.runtime import spool_sync
from tests.handler_namespace import plugin
from tests.runtime.test_issue_792_picker_hardening import _custom_ids, _interaction
from tests.runtime.test_lane_data_sync import (WEB_PID as PID, FakeMoonraker, FakeSpoolman, _web_data,
                                               lane, spool)

_REAL_LOAD_STATE = spool_sync.load_state
_REAL_HARDWARE_PATH = spool_sync._hardware_path


def _record(sid, name, material, hex_code):
    return {"spoolman_id": sid, "name": f"{name} {material}", "material": material,
            "color": name.lower(), "hex": hex_code}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """Record and Spoolman: spool 16 in slot 1. The screen's lane 1 names live spool 19."""
    monkeypatch.setattr(pab, "STATE", tmp_path / "alerts.json")
    client = FakeSpoolman([spool(16, "Matte White", "PLA", "FFFFFF", ph_slot=f"{PID}:1"),
                           spool(19, "Bronze", "PLA+", "CD7F32")],
                          fields=[{"key": "ph_slot"}])
    client.spools[16]["location"] = "IFS Slot 1"
    mr = FakeMoonraker(lanes={"lane1": lane(19, slot=1, material="PLA+", color="CD7F32")})
    state = tmp_path / "printers" / PID / "printer_hardware.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"nozzle": {"diameter_mm": 0.4}, "spool": {},
                                 "filament_slots": {"1": _record(16, "Matte White", "PLA", "FFFFFF")}}))
    # Every path without an explicit record (the click handlers, the listener) reads this one.
    monkeypatch.setattr(spool_sync, "_hardware_path",
                        lambda path=None, printer_id=None: _REAL_HARDWARE_PATH(path or state))
    monkeypatch.setattr(spool_sync, "load_state",
                        lambda path=None, *, printer_id=None: _REAL_LOAD_STATE(path or state))
    monkeypatch.setattr(spool_sync, "spoolman", client)
    monkeypatch.setattr(spool_sync, "moonraker", mr)
    monkeypatch.setattr(spool_sync, "moonraker_for", lambda pid: mr)
    monkeypatch.setattr(spool_sync, "_default_printer_id", lambda: PID)
    monkeypatch.setattr(spool_sync, "_toolhead_lane_namespace", lambda pid: False)
    monkeypatch.setattr(spool_sync, "_lane_data_write_refusal", lambda pid: None)
    monkeypatch.setattr(spool_sync, "_printer_adapter", lambda pid: None)
    monkeypatch.setattr(_listeners, "instance_printer_id", lambda: PID)
    return SimpleNamespace(client=client, mr=mr, state=state, tmp_path=tmp_path)


def _reconcile(rig):
    return spool_sync.reconcile(PID, client=rig.client, mr=rig.mr, state_path=rig.state,
                                pending_path=rig.tmp_path / "pending.json")


def _slot1(rig):
    return json.loads(rig.state.read_text())["filament_slots"]["1"]["spoolman_id"]


def _poll(posted):
    with mock.patch.object(listener, "post_lane_conflict",
                           side_effect=lambda entry: posted.append(entry) or True):
        asyncio.run(listener.Listener.poll_lane_conflicts(SimpleNamespace()))


def _open_entry(rig):
    _reconcile(rig)
    return spool_sync.open_lane_conflicts(PID)[1]


# ------------------------------------------------------------------ one question

def test_a_reconcile_conflict_posts_exactly_one_question(rig):
    result = _reconcile(rig)
    assert result["ok"]
    line = "\n".join(result["conflicts"])
    assert "spool #19 (Bronze, PLA+, #CD7F32)" in line
    assert "spool #16 (Matte White, PLA, #FFFFFF)" in line
    assert "actual filament needs operator confirmation" in line
    assert "/spool change 1 <spool#>" in line
    # Background reconcile changes neither side.
    assert rig.mr.lanes["lane1"]["spool_id"] == 19 and _slot1(rig) == 16

    posted = []
    _poll(posted)
    assert [(e["slot"], e["lane_spool_id"], e["recorded_spool_id"]) for e in posted] == [(1, 19, 16)]
    # Restarts and reconnects find the same conflict: nothing is posted again.
    for _ in range(3):
        _reconcile(rig)
        _poll(posted)
    assert len(posted) == 1


def test_a_different_conflict_for_the_slot_is_asked(rig):
    posted = []
    _reconcile(rig)
    _poll(posted)
    rig.client.spools[25] = spool(25, "Gray", "PETG", "808080")
    rig.mr.lanes["lane1"] = lane(25, slot=1, material="PETG", color="808080")
    _reconcile(rig)
    _poll(posted)
    assert [e["lane_spool_id"] for e in posted] == [19, 25]


def test_the_question_names_both_spools_and_carries_one_button_each_plus_skip(rig):
    entry = _open_entry(rig)
    text = spool_sync.lane_conflict_question(entry)
    assert "spool #19 (Bronze, PLA+, #CD7F32)" in text and "spool #16 (Matte White, PLA, #FFFFFF)" in text
    assert "`/spool change 1 16`" in text and "`/spool change 1 19`" in text
    with mock.patch.object(listener, "_buttonless_standalone", return_value=None), \
            mock.patch.object(listener, "_bot_token", return_value="token"), \
            mock.patch.object(listener, "_web_publish"), \
            mock.patch.object(pab, "post_insertion_confirmation", return_value=True) as buttons, \
            mock.patch.object(listener, "post", return_value=True) as plain:
        assert listener.post_lane_conflict(entry) is True
    plain.assert_not_called()
    assert buttons.call_args.args[2] == text and buttons.call_args.args[3] == 1
    assert buttons.call_args.kwargs["lane_conflict"] == entry
    components = pab.lane_conflict_components("a1", entry)[0]["components"]
    assert [b["label"] for b in components] == ["Spool #16: Matte White PLA", "Spool #19: Bronze PLA+",
                                                "Skip"]
    assert [pab.parse_insertion_custom_id(b["custom_id"]) for b in components] == [
        ("record", "a1"), ("screen", "a1"), ("skip", "a1")]


def test_a_buttonless_platform_gets_the_question_as_text(rig):
    entry = _open_entry(rig)
    with mock.patch.object(listener, "_buttonless_standalone", return_value="telegram"), \
            mock.patch.object(pab, "post_insertion_confirmation") as buttons, \
            mock.patch.object(listener, "post", return_value=True) as plain:
        assert listener.post_lane_conflict(entry) is True
    buttons.assert_not_called()
    plain.assert_called_once_with(spool_sync.lane_conflict_question(entry))


# ------------------------------------------------------------------ the answers

def _clicks(rig, entry):
    bot = SimpleNamespace(listeners={})
    bot.add_listener = lambda fn, name: bot.listeners.__setitem__(name, fn)
    plugin.alert_button_handlers(bot, SimpleNamespace())
    aid = pab.record("insertion", "", slot=1, lane_conflict=entry)
    return bot.listeners["on_interaction"], aid


def test_answering_the_recorded_spool_relinks_the_screen_lane(rig):
    on_interaction, aid = _clicks(rig, _open_entry(rig))
    rig.mr.calls.clear()  # reconcile's own screen push is not the answer's
    sink = []
    asyncio.run(on_interaction(_interaction(sink, f"pbinsert:record:{aid}")))
    assert rig.mr.lanes["lane1"]["spool_id"] == 16  # the screen side was wrong
    assert _slot1(rig) == 16  # the record is kept
    assert rig.mr.gcode_scripts() == []  # software only
    assert spool_sync.open_lane_conflicts(PID) == {}
    assert sink[-1][1].startswith("Slot 1: kept spool #16, Print Handy's record.")
    assert sink[-1][1].endswith("The slot question is closed.")


def test_answering_the_screens_spool_binds_it_after_the_confirmation(rig):
    on_interaction, aid = _clicks(rig, _open_entry(rig))
    sink = []
    asyncio.run(on_interaction(_interaction(sink, f"pbinsert:screen:{aid}")))
    _kind, content, view = sink[-1]
    assert content.startswith("Bind spool ") and "#19" in content and "to slot 1?" in content
    assert "Spool #16 goes back on the shelf." in content
    assert _slot1(rig) == 16  # the question alone changes nothing
    confirm = next(cid for cid in _custom_ids(view) if cid.startswith("pbbindconfirm:confirm:"))
    sink.clear()
    asyncio.run(on_interaction(_interaction(sink, confirm)))
    assert _slot1(rig) == 19  # the record side was wrong
    assert spool_sync.spool_ph_slot(rig.client.spools[19]) == (PID, 1)
    assert spool_sync.spool_ph_slot(rig.client.spools[16]) is None
    assert rig.client.spools[16]["location"] == spool_sync.SHELF
    assert rig.mr.lanes["lane1"]["spool_id"] == 19
    assert spool_sync.open_lane_conflicts(PID) == {}
    assert sink[-1][1].startswith("Slot 1 → spool #19")
    assert sink[-1][1].endswith("The slot question is closed.")


def test_skip_leaves_both_sides_unchanged_and_does_not_ask_again(rig):
    on_interaction, aid = _clicks(rig, _open_entry(rig))
    posted = []
    _poll(posted)
    sink = []
    asyncio.run(on_interaction(_interaction(sink, f"pbinsert:skip:{aid}")))
    assert sink[-1][1].startswith("Skipped. Nothing changed for slot 1")
    assert rig.mr.lanes["lane1"]["spool_id"] == 19 and _slot1(rig) == 16
    assert 1 in spool_sync.open_lane_conflicts(PID)  # still open
    _reconcile(rig)
    _poll(posted)
    assert len(posted) == 1  # Skip is not answered by asking again on its own


def test_a_stale_answer_changes_nothing(rig):
    entry = _open_entry(rig)
    on_interaction, aid = _clicks(rig, entry)
    spool_sync.settle_lane_conflict(PID, 1)  # answered elsewhere meanwhile
    sink = []
    asyncio.run(on_interaction(_interaction(sink, f"pbinsert:record:{aid}")))
    assert "already answered" in sink[-1][1]
    assert rig.mr.lanes["lane1"]["spool_id"] == 19


def test_a_lane_change_between_the_post_and_the_confirmation_binds_nothing(rig):
    """Review of #2187: a stale screen-spool answer must not bind over a newer lane."""
    on_interaction, aid = _clicks(rig, _open_entry(rig))
    posted = []
    _poll(posted)
    sink = []
    asyncio.run(on_interaction(_interaction(sink, f"pbinsert:screen:{aid}")))
    confirm = next(cid for cid in _custom_ids(sink[-1][2]) if cid.startswith("pbbindconfirm:confirm:"))
    # The operator loads spool 25 at the screen while the confirmation is open.
    rig.client.spools[25] = spool(25, "Gray", "PETG", "808080")
    rig.mr.lanes["lane1"] = lane(25, slot=1, material="PETG", color="808080")
    rig.mr.calls.clear()
    sink.clear()
    asyncio.run(on_interaction(_interaction(sink, confirm)))
    assert sink[-1][1].startswith("Slot 1 changed after the question was asked: the screen lane "
                                  "now names spool #25, not spool #19. Nothing was changed.")
    assert _slot1(rig) == 16
    assert spool_sync.spool_ph_slot(rig.client.spools[19]) is None
    assert spool_sync.spool_ph_slot(rig.client.spools[16]) == (PID, 1)
    assert rig.mr.lanes["lane1"]["spool_id"] == 25  # the newer lane is kept
    assert not [c for c in rig.mr.calls if c[0] == "POST"]  # no lane write, no screen command
    # The question is asked again for what the lane names now.
    _poll(posted)
    assert [(e["lane_spool_id"], e["recorded_spool_id"]) for e in posted] == [(19, 16), (25, 16)]


def test_a_lane_change_before_the_screen_answer_shows_no_confirmation(rig):
    on_interaction, aid = _clicks(rig, _open_entry(rig))
    rig.mr.lanes["lane1"] = lane(16, slot=1, color="FFFFFF")  # fixed at the screen
    sink = []
    asyncio.run(on_interaction(_interaction(sink, f"pbinsert:screen:{aid}")))
    assert "now names spool #16, not spool #19" in sink[-1][1]
    assert "nothing left to ask" in sink[-1][1]
    assert not any(cid.startswith("pbbindconfirm:") for cid in _custom_ids(sink[-1][2]))
    assert _slot1(rig) == 16 and spool_sync.open_lane_conflicts(PID) == {}


def test_a_lane_change_before_the_recorded_answer_is_not_overwritten(rig):
    on_interaction, aid = _clicks(rig, _open_entry(rig))
    rig.client.spools[25] = spool(25, "Gray", "PETG", "808080")
    rig.mr.lanes["lane1"] = lane(25, slot=1, material="PETG", color="808080")
    sink = []
    asyncio.run(on_interaction(_interaction(sink, f"pbinsert:record:{aid}")))
    assert "now names spool #25, not spool #19. Nothing was changed." in sink[-1][1]
    assert rig.mr.lanes["lane1"]["spool_id"] == 25
    assert spool_sync.open_lane_conflicts(PID)[1]["lane_spool_id"] == 25


def test_an_unreadable_lane_at_answer_time_changes_nothing_and_asks_again(rig):
    entry = _open_entry(rig)
    on_interaction, aid = _clicks(rig, entry)
    spool_sync.mark_lane_conflict_asked(PID, 1, entry)
    rig.mr.lanes = None  # the namespace no longer answers
    sink = []
    asyncio.run(on_interaction(_interaction(sink, f"pbinsert:record:{aid}")))
    assert "could not be read" in sink[-1][1]
    assert _slot1(rig) == 16
    assert [e["lane_spool_id"] for e in spool_sync.lane_conflicts_due(PID)] == [19]


def test_spool_change_answers_the_question(rig):
    _open_entry(rig)
    spool_sync.bind_slot(1, 16, client=rig.client, mr=rig.mr, printer_id=PID)
    assert spool_sync.open_lane_conflicts(PID) == {}
    assert rig.mr.lanes["lane1"]["spool_id"] == 16


# ------------------------------------------------------------------ /spool sync agrees

def test_spool_sync_does_not_relink_an_open_conflict_and_asks_again(rig):
    posted = []
    reconcile_line = next(line for line in _reconcile(rig)["conflicts"]
                          if "operator confirmation" in line)
    _poll(posted)
    # The /spool sync path: the two-way reconcile, then the screen sync.
    synced = spool_sync.sync_external_spoolman(PID, client=rig.client, mr=rig.mr,
                                               state_path=rig.state,
                                               pending_path=rig.tmp_path / "pending.json")
    assert reconcile_line in spool_sync.sync_external_text(synced)
    with mock.patch.object(spool_sync, "push_screen", return_value="pushed"):
        lines = spool_sync.sync_all_screens(mr=rig.mr, state_path=rig.state, printer_id=PID,
                                            pending_path=rig.tmp_path / "pending.json",
                                            client=rig.client)
    assert reconcile_line in lines  # the same wording from both steps
    assert not any("relinked" in line for line in lines)
    assert rig.mr.lanes["lane1"]["spool_id"] == 19 and _slot1(rig) == 16
    # An explicit /spool sync asks the open question again.
    _poll(posted)
    assert len(posted) == 2


def test_spool_sync_still_relinks_a_lane_naming_a_spool_that_cannot_be_loaded(rig):
    rig.mr.lanes["lane1"] = lane(21, slot=1)  # spool 21 is not in Spoolman
    result = _reconcile(rig)
    assert spool_sync.open_lane_conflicts(PID) == {}
    assert any("no longer has live" in line for line in result["conflicts"])
    with mock.patch.object(spool_sync, "push_screen", return_value="pushed"):
        lines = spool_sync.sync_all_screens(mr=rig.mr, state_path=rig.state, printer_id=PID,
                                            pending_path=rig.tmp_path / "pending.json",
                                            client=rig.client)
    assert "Slot 1: screen lane relinked to spool #16" in lines
    assert rig.mr.lanes["lane1"]["spool_id"] == 16


def test_a_lane_that_agrees_again_closes_the_conflict(rig):
    _open_entry(rig)
    rig.mr.lanes["lane1"] = lane(16, slot=1, color="FFFFFF")  # fixed at the screen
    _reconcile(rig)
    assert spool_sync.open_lane_conflicts(PID) == {}


# ------------------------------------------------------------------ Web UI

def test_the_spools_page_lists_the_open_question(rig):
    from print_handy.webui import spools as web_spools
    entry = _open_entry(rig)
    code, view = web_spools.spools_view(_web_data(rig.tmp_path), PID, client=rig.client,
                                        state_path=rig.state)
    assert code == 200, view
    assert spool_sync.lane_conflict_line(entry) in view["conflicts"]
