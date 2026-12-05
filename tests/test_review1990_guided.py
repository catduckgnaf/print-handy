"""Guided onboarding rejects malformed or already-claimed dedicated routes."""
from pathlib import Path

import pytest

from print_handy import roster_write, second_printer
from print_handy.bot import guided
from print_handy.core import printer_state, thermal_probe


@pytest.fixture
def onboarding(monkeypatch):
    config = {
        "discord": {"chat_id": "111"},
        "printers": [{"id": "existing", "chat_id": "222"}],
    }
    writes = []
    monkeypatch.setattr(guided.settings, "load", lambda: config)
    monkeypatch.setattr(guided.settings, "view_for", lambda *_: {})
    monkeypatch.setattr(printer_state, "seed_hardware_record", lambda *_: False)
    monkeypatch.setattr(thermal_probe, "record_confirmed", lambda *_: 0)
    monkeypatch.setattr(second_printer, "record_activation", lambda *a, **k: None)

    def add(entry):
        writes.append(entry.copy())
        return {"path": Path("local.yaml"), "backup": Path("local.bak"),
                "converted": False}

    monkeypatch.setattr(roster_write, "add_printer", add)
    session = {"status": "onboard_review", "ob_answers": {
        "printer_id": "bench", "model": "flashforge.ad5x", "name": "Bench"}}
    class Store:
        def save(self, session):
            pass
    return session, Store(), writes


@pytest.mark.parametrize("channel", ["111", "222", "bad/channel", "x" * 81])
def test_review_rejects_invalid_dedicated_before_write(onboarding, channel):
    session, store, writes = onboarding
    reply = guided._onboard_review_answer(session, f"apply dedicated {channel}",
                                           store=store, now=1)
    assert "was not added" in reply
    assert "Nothing was written" in reply
    assert session["status"] == "onboard_review"
    assert not writes


@pytest.mark.parametrize("command, expected", [
    ("apply shared", None), ("apply dedicated 333", "333"),
])
def test_review_accepts_valid_routes(onboarding, command, expected):
    session, store, writes = onboarding
    reply = guided._onboard_review_answer(session, command, store=store, now=1,
                                           verified_channel=expected)
    assert "onboarding complete" in reply
    assert session["status"] == "complete"
    assert len(writes) == 1
    assert writes[0].get("chat_id") == expected
