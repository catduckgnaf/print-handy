"""Tranche 4: inventory answers live in the real pipeline (#1524).

An unmentioned plain-language inventory question gets the deterministic
Spoolman aggregate — no model call, no writes — with unknown weights
kept unknown and Spoolman failures answered as unavailable.
"""
import asyncio

import pytest

from corpus import fake_discord
from print_handy.bot import natural_language as nl, runtime

RAW = [
    {"id": 1, "filament": {"name": "Purple", "material": "PLA",
                           "vendor": {"name": "Polymaker"}}, "remaining_weight": 800},
    {"id": 2, "filament": {"name": "Purple", "material": "PLA",
                           "vendor": {"name": "Generic"}}, "remaining_weight": 450},
    {"id": 3, "filament": {"name": "Purple", "material": "PLA",
                           "vendor": {"name": "Generic"}}, "remaining_weight": None},
    {"id": 7, "filament": {"name": "Black", "material": "PLA",
                           "vendor": {"name": "Generic"}}, "remaining_weight": 620,
     "extra": {"ph_slot": "ad5x:2"}},
]
RECORDS = [nl.normalize_spool(r, {7}) for r in RAW]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def core(cfg, monkeypatch):
    monkeypatch.setattr(nl, "_fetch_spool_records", lambda c: (RECORDS, {7}))
    discord = fake_discord.FakeDiscord(
        auto=False, chat_id=int(cfg["discord"]["chat_id"]),
        operator_id=int(cfg["discord"]["allowed_user_ids"]))

    def forbidden_opener(req, timeout=None):  # pragma: no cover - must never run
        raise AssertionError("the conversational lane was called for a plain question")

    return discord, runtime.BotCore(discord.client, cfg, llm_opener=forbidden_opener)


@pytest.mark.parametrize("phrase", [
    "What colors are in the U1 printer?",
    "Which colours are loaded on the Snapmaker U1?",
    "what spools are on the u1!",
])
def test_named_loaded_colors_through_discord(core, monkeypatch, phrase):
    from print_handy import settings
    from print_handy.bot.handlers import loaded_spools
    from print_handy.runtime import spool_sync

    discord, bot = core
    roster = [{"id": "u1", "name": "Snapmaker U1"}, {"id": "other", "name": "Other printer"}]
    monkeypatch.setattr(settings, "printers", lambda *args: roster)
    monkeypatch.setattr(loaded_spools, "_undecided_printer_ids", lambda *args: ["u1", "other"])
    monkeypatch.setattr(loaded_spools, "_routed_printer_id", lambda *args: None)
    calls = []

    def read_loaded(*, printer_id):
        calls.append(printer_id)
        return "Toolhead 1: blue PLA" if printer_id == "u1" else "Slot 1: red PETG"

    monkeypatch.setattr(spool_sync, "loaded_text", read_loaded)
    run(bot.handle_message(discord.message(phrase)))
    assert calls == ["u1"]
    assert any("Snapmaker U1" in text and "blue PLA" in text for text in discord.sent), discord.sent
    assert not any("red PETG" in text or "/print-help" in text for text in discord.sent)


def test_shelf_question_is_not_taken_for_a_printer_name(core):
    discord, bot = core
    run(bot.handle_message(discord.message("Which spools are on the shelf?")))
    text = "\n".join(discord.sent)
    assert "Polymaker" in text and "(shelf)" in text, discord.sent
    assert "uniquely identify" not in text and "#7 " not in text


def test_unmentioned_inventory_question_gets_the_verified_aggregate(core):
    discord, bot = core
    run(bot.handle_message(discord.message("How much purple PLA do I have?")))
    assert any("1250 g" in text and "incomplete" in text for text in discord.sent), discord.sent


@pytest.mark.parametrize("phrase", [
    "What number spool is on 3",
    "What spool number is in slot 3?",
    "Which spool is on 3?",
    "What's loaded in slot three?",
    "What is the Spoolman ID for slot 3?",
    "Which filament is in IFS slot 3?",
    "WHICH SPOOL IS ON AMS SLOT 3!",
    "What's in slot 3?",
])
def test_slot_question_resolves_the_loaded_spool(core, monkeypatch, phrase):
    from print_handy import settings
    from print_handy.runtime import spool_sync

    discord, bot = core
    pid = settings.default_printer_id(bot.cfg)
    spool = {**RAW[-1], "extra": {"ph_slot": f"{pid}:3"}}
    monkeypatch.setattr(spool_sync, "load_state",
                        lambda *a, **k: {"filament_slots": {"3": {"spoolman_id": 7}}})

    def read_only(method, path, body=None):
        assert method == "GET"
        return [spool]

    monkeypatch.setattr(spool_sync, "spoolman", read_only)
    parsed = nl.parse(phrase)
    assert parsed.capability_id == "loaded_spools"
    assert parsed.slots["slot"] == 3 and "spool_id" not in parsed.slots
    run(bot.handle_message(discord.message(phrase)))
    assert any("Slot 3" in text and "#7" in text and "620 g" in text
               for text in discord.sent), discord.sent
    assert not any("/print-help" in text or "Did you mean" in text for text in discord.sent)


@pytest.mark.parametrize("phrase", ["print 3 copies", "show spool 3", "hello there",
                                    "https://example.org/model.stl", "load spool 3 into slot 2"])
def test_non_slot_requests_are_not_captured(phrase):
    assert nl.slot_query(phrase) is None
    if phrase == "show spool 3":
        parsed = nl.parse(phrase)
        assert parsed.capability_id == "spool_detail" and parsed.slots["spool_id"] == 3


def test_spool_detail_has_only_real_fields(core):
    discord, bot = core
    run(bot.handle_message(discord.message("Tell me about spool #7")))
    text = next(t for t in discord.sent if "#7" in t)
    assert "620 g" in text and "slot 2" in text
    assert "$" not in text and "bought" not in text


def test_spoolman_failure_says_unavailable(core, monkeypatch):
    discord, bot = core

    def boom(c):
        raise RuntimeError("spoolman down")
    monkeypatch.setattr(nl, "_fetch_spool_records", boom)
    run(bot.handle_message(discord.message("How much purple PLA do I have?")))
    assert any("unavailable" in text for text in discord.sent), discord.sent


def test_followup_narrows_without_a_new_question(core):
    discord, bot = core
    run(bot.handle_message(discord.message("How much purple PLA do I have?")))
    run(bot.handle_message(discord.message("Only Polymaker")))
    assert any("800 g" in text for text in discord.sent[1:]), discord.sent
