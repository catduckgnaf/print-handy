"""A listener's real printing transition must only settle its own start."""
import asyncio

import pytest

from print_handy import instance
from print_handy.core import launch_state
from print_handy.launch import print_now
from print_handy.runtime import moonraker_event_listener as mel
from print_handy.runtime import print_alert_buttons as pab
from print_handy.runtime import print_next, start_claims

FILE = "Part_plate_1_" + "ab" * 32 + ".gcode"
AD5X, U1 = "flashforge-ad5x", "snapmaker-u1"


@pytest.mark.parametrize("owner,sibling", [(AD5X, U1), (U1, AD5X)])
def test_printing_transition_only_settles_own_start(monkeypatch, tmp_path, owner, sibling):
    claims = tmp_path / "claims.json"
    monkeypatch.setattr(mel, "START_CLAIMS", claims)
    monkeypatch.setattr(print_now, "START_CLAIMS", claims)
    monkeypatch.setattr(mel, "START_CLAIM_TTL_S", 600)
    monkeypatch.setattr(mel.settings, "default_printer_id", lambda: AD5X)
    print_now.claim_start_announcement(FILE, printer_id=owner)
    monkeypatch.setattr(print_next, "START_MESSAGES", tmp_path / "messages.json")
    print_next.record_start_message(FILE, "owner-card", chat_id="chan-1", printer_id=owner)
    card_before = print_next.START_MESSAGES.read_text()
    lease = launch_state.acquire(owner, job_json="/archive/a/JOB.json", gcode_sha256="a" * 64, remote=FILE)
    lease.submitting()
    lease.uncertain("start response lost")

    edits = []
    monkeypatch.setattr(pab, "edit_message", lambda token, channel, mid, text: edits.append((channel, mid, text)) or True)
    monkeypatch.setattr(pab, "note_active_print", lambda *a, **kw: None)
    monkeypatch.setattr(mel, "_bot_token", lambda: "token")
    monkeypatch.setattr(mel, "_objects_line", lambda filename: "")
    monkeypatch.setattr(mel.print_summary, "find_job", lambda *a, **kw: (None, None))
    monkeypatch.setattr(mel, "_claim_notification", lambda *a: True)
    monkeypatch.setattr(mel, "_record_transition_markers", lambda *a: None)
    monkeypatch.setattr(mel, "log", lambda *a: None)
    monkeypatch.setattr(mel, "warn", lambda *a: None)
    monkeypatch.setattr(mel, "post", lambda *a, **kw: True)
    monkeypatch.setattr(mel, "post_exclude_objects", lambda *a: None)
    monkeypatch.setattr(mel, "_live_auto_on_print_start", lambda: None)

    async def noop(*args, **kwargs):
        pass

    def listener():
        result = mel.Listener()
        result.state = "standby"
        result._bind_start_correlation = lambda: None
        result._apply_watch_mode = lambda: "normal"
        result.settle_spool_question = noop
        for name in ("_apply_fresh_start", "_apply_reconnect_effects", "_apply_visual_due_check",
                     "_apply_ended_bookkeeping", "_run_announcer_guarded"):
            setattr(result, name, noop)
        return result

    async def transition(who):
        monkeypatch.setattr(instance, "_printer_id", who)
        subject = listener()
        await subject.on_status({"state": "printing", "filename": FILE}, "test")
        assert subject.state == "printing"

    asyncio.run(transition(sibling))
    assert start_claims.claimed_start_filenames(path=claims, printer_id=owner) == [FILE]
    assert launch_state.pending(owner)[0]["phase"] == "uncertain"
    assert edits == []
    assert print_next.START_MESSAGES.read_text() == card_before

    asyncio.run(transition(owner))
    assert launch_state.pending(owner) == []
    assert len(edits) == 1
    assert edits[0][:2] == ("chan-1", "owner-card")
    assert edits[0][2].startswith("Print started: ")
