"""A loaded-filament question that names its printer (#2363), on every chat transport.

Each case sends the typed question through the real BotCore, Router and
handlers of a platform. Only the network edge is faked: the platform's API,
the two printers' hardware records and Spoolman's spool list. No model is
configured and any Spoolman write fails the test.
"""
import asyncio
import functools

import pytest

from corpus import fake_discord
from print_handy.bot import runtime
from print_handy.runtime import _config, spool_sync

from . import test_command_webui_parity as web_tests
from . import test_matrix as mx_tests
from . import test_telegram as tg_tests

QUESTION = "What colors are in the U1 printer?"
HOME = "100000000000000001"
ELSEWHERE = "100000000000000777"
PLATFORMS = ["discord", "telegram", "matrix", "webui"]
RECORDS = {
    "snap": {"filament_slots": {"1": {"spoolman_id": 12, "name": "Blue PLA", "material": "PLA"}}},
    "bench": {"filament_slots": {"1": {"spoolman_id": 7, "name": "Red PETG", "material": "PETG"}}},
}
SPOOLS = [
    {"id": 12, "remaining_weight": 640.0, "initial_weight": 1000.0,
     "filament": {"name": "Blue", "material": "PLA", "vendor": {"name": "Sunlu"}}},
    {"id": 7, "remaining_weight": 400.0,
     "filament": {"name": "Red", "material": "PETG", "vendor": {"name": "Sunlu"}}},
    {"id": 30, "remaining_weight": 900.0,
     "filament": {"name": "Shelf Green", "material": "PLA", "vendor": {"name": "Sunlu"}}},
]


@pytest.fixture
def two_printers(cfg, tmp_path, monkeypatch):
    base = cfg["printers"][0]
    cfg["printers"] = [{**base, "id": "snap", "name": "Snapmaker U1", "chat_id": ""},
                       {**base, "id": "bench", "name": "Office Printer", "chat_id": ""}]
    cfg["paths"]["state_home"] = tmp_path / "home"
    cfg.setdefault("firmware", {})["update_alerts"] = False
    monkeypatch.setattr(_config, "_override", cfg)
    read = []

    def load_state(path=None, *, printer_id=None):
        read.append(printer_id)
        return RECORDS[printer_id]

    def read_only(method, path, body=None):
        assert method == "GET", "a loaded question must not write to Spoolman"
        return [dict(spool) for spool in SPOOLS]

    monkeypatch.setattr(spool_sync, "load_state", load_state)
    monkeypatch.setattr(spool_sync, "loaded_text",
                        functools.partial(spool_sync.loaded_text, client=read_only))
    cfg["read"] = read
    return cfg


def ask(cfg, tmp_path, text, platform="discord"):
    """Send one message on a platform; the replies as one text."""
    if platform == "discord":
        discord = fake_discord.FakeDiscord(
            auto=False, chat_id=int(cfg["discord"]["chat_id"]),
            operator_id=int(cfg["discord"]["allowed_user_ids"]))
        core = runtime.BotCore(discord.client, cfg)
        asyncio.run(core.handle_message(discord.message(text)))
        return "\n".join(discord.sent)
    if platform == "webui":
        _, replies = web_tests._WebDriver(cfg).outcome(text)
        return "\n".join(replies)
    cfg["bot"].update(platform=platform)
    if platform == "telegram":
        cfg["telegram"].update(chat_id=tg_tests.CHAT, allowed_user_ids=tg_tests.USER, approval_user_id="")
        stub = tg_tests.BotApiStub()
        _, core = tg_tests.make_core(cfg, stub)
        source = runtime.make_source(tg_tests.USER, tg_tests.CHAT, platform_name=platform)
        asyncio.run(core.process(runtime.make_event(source, text, 9)))
        return "\n".join(fields["text"] for fields in stub.payloads("sendMessage"))
    cfg["matrix"].update(homeserver_url=mx_tests.HOMESERVER, room_id=mx_tests.ROOM,
                         allowed_user_ids=mx_tests.USER, approval_user_id="", bot_user_id=mx_tests.BOT)
    stub = mx_tests.HomeserverStub()
    _, core = mx_tests.make_core(cfg, stub, tmp_path)
    source = runtime.make_source(mx_tests.USER, mx_tests.ROOM, platform_name=platform)
    asyncio.run(core.process(runtime.make_event(source, text, "$e9")))
    return "\n".join(stub.sent_bodies())


@pytest.mark.parametrize("platform", PLATFORMS)
def test_named_printer_answers_from_its_own_record(platform, two_printers, tmp_path):
    reply = ask(two_printers, tmp_path, QUESTION, platform)
    assert "Snapmaker U1" in reply and "Blue" in reply and "640 g left" in reply
    assert "Red" not in reply and "Shelf Green" not in reply
    assert two_printers["read"] == ["snap"]


@pytest.mark.parametrize("platform", PLATFORMS)
def test_unknown_printer_is_clarified_without_reading_any(platform, two_printers, tmp_path):
    reply = ask(two_printers, tmp_path, "What colors are in the Garage printer?", platform)
    assert "could not uniquely identify" in reply and "Garage" in reply
    assert "Snapmaker U1" in reply and "Office Printer" in reply
    assert two_printers["read"] == []


@pytest.mark.parametrize("platform", PLATFORMS)
def test_unreadable_record_is_said_plainly(platform, two_printers, tmp_path, monkeypatch):
    def broken(path=None, *, printer_id=None):
        raise FileNotFoundError("no record")

    monkeypatch.setattr(spool_sync, "load_state", broken)
    reply = ask(two_printers, tmp_path, QUESTION, platform)
    assert "cannot say what is loaded" in reply and "Nothing was changed" in reply
    assert "Blue" not in reply and "Red" not in reply


@pytest.mark.parametrize("question", [
    "What colors are in the Office Printer?",
    "Which filaments are loaded in the Office Printer",
    "what color is on the office?",
])
def test_a_configured_name_ending_in_printer_resolves(question, two_printers, tmp_path):
    reply = ask(two_printers, tmp_path, question)
    assert "Office Printer" in reply and "Red" in reply and "Blue" not in reply
    assert two_printers["read"] == ["bench"]


@pytest.mark.parametrize("names,question,expected", [
    (("Workshop", "Workshop Printer"), "What colors are in the Workshop Printer?", "bench"),
    (("Workshop", "Workshop Printer"), "What colors are in the Workshop?", "snap"),
    (("U1", "Second U1"), "What colors are in the U1?", "snap"),
    (("Prusa MK3.5 (left)", "Other"), "What colors are in the Prusa MK3.5 (left)?", "snap"),
])
def test_a_complete_name_beats_a_partial_one(names, question, expected, two_printers, tmp_path):
    for entry, name in zip(two_printers["printers"], names, strict=True):
        entry["name"] = name
    ask(two_printers, tmp_path, question)
    assert two_printers["read"] == [expected]


def test_printers_sharing_a_name_are_told_apart_by_id(two_printers, tmp_path):
    for entry in two_printers["printers"]:
        entry["name"] = "Snapmaker U1"
    reply = ask(two_printers, tmp_path, QUESTION)
    assert "could not uniquely identify" in reply and "`snap`" in reply and "`bench`" in reply
    assert two_printers["read"] == []


def test_a_question_naming_no_printer_gets_the_ordinary_view(two_printers, tmp_path):
    reply = ask(two_printers, tmp_path, "What colors are in the printer?")
    assert "Blue" in reply and "Red" in reply
    assert two_printers["read"] == ["snap", "bench"]


@pytest.mark.parametrize("home", ["snap", "bench"])
def test_a_routed_channel_answers_only_for_its_own_printer(home, two_printers, tmp_path):
    """One printer per channel, the default printer and the other one alike."""
    questions = {"snap": QUESTION, "bench": "What colors are in the Office Printer?"}
    for entry in two_printers["printers"]:
        entry["chat_id"] = HOME if entry["id"] == home else ELSEWHERE
    other = "bench" if home == "snap" else "snap"
    reply = ask(two_printers, tmp_path, questions[other])
    assert "could not uniquely identify" in reply
    assert two_printers["read"] == []
    ask(two_printers, tmp_path, questions[home])
    assert two_printers["read"] == [home]


def test_a_name_another_channel_owns_is_not_swapped_for_a_similar_one(two_printers, tmp_path):
    here, elsewhere = two_printers["printers"]
    here.update(chat_id=HOME)
    elsewhere.update(name="U1", chat_id=ELSEWHERE)
    reply = ask(two_printers, tmp_path, "What colors are in the U1?")
    assert "could not uniquely identify" in reply
    assert two_printers["read"] == []


def test_an_empty_printer_says_so(two_printers, tmp_path, monkeypatch):
    monkeypatch.setattr(spool_sync, "load_state", lambda path=None, *, printer_id=None: {})
    reply = ask(two_printers, tmp_path, QUESTION)
    assert "Snapmaker U1" in reply and "Nothing is recorded as loaded" in reply
