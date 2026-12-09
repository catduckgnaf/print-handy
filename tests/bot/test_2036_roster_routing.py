"""Rosters of one to four printers, offline (#2036, criterion 1).

Each roster is loaded by the real settings loader and served by the real
BotCore, Router and plugin handlers, with the printer calls stubbed: no
test reaches a printer. The rosters mix adapters (Moonraker, Bambu LAN,
OctoPrint), bed sizes and channel claims, and two of them hold two
printers of the same model. The properties pinned:

- every printer loads with its own adapter, bed and state folder;
- a dedicated channel decides its printer and never asks;
- a shared channel asks which printer before any printer state loads,
  each candidate can be picked, and no answer means nothing is loaded;
- web chat is one chat for every printer, so a roster of two or more asks
  there too, and a single printer is served without a question;
- adding printers from the Web UI grows the roster one at a time,
  refuses a claimed channel, and names the channel the new printer joins.
"""
import asyncio
import copy
import time
from pathlib import Path
from types import SimpleNamespace as S
from urllib.parse import unquote

import pytest

from corpus import fake_discord
from print_handy import printers, settings
from print_handy.bot import routing, runtime, web
from print_handy.bot.router import Router
from print_handy.runtime import _config, print_stop

OPERATOR = "200000000000000002"
HOME = "100000000000000001"
CHAT_B = "100000000000000777"
CHAT_C = "100000000000000888"
CHAT_X = "100000000000000999"  # claimed by nobody
LINK = "https://www.printables.com/model/123456-roster-routing-test"

GARAGE, WORKSHOP, LAB, BENCH = "garage-ad5x", "workshop-ad5x", "lab-a1", "bench-octo"

# (id, model, name or None, chat_id, extra keys). A None name leaves the
# model's own display name, so two same-model printers share a name.
_PRINTER = {
    GARAGE: ("flashforge.ad5x", {"moonraker_url": "http://192.0.2.10:7125"}),
    WORKSHOP: ("flashforge.ad5x", {"moonraker_url": "http://192.0.2.11:7125"}),
    LAB: ("bambulab.a1", {"lan_host": "192.0.2.12", "lan_serial": "00M00A000000000"}),
    BENCH: ("octoprint.marlin", {"octoprint_url": "http://192.0.2.13:5000"}),
}

ROSTERS = {
    "one": [(GARAGE, "Garage AD5X", "", {})],
    "two-same-model": [(GARAGE, None, "", {}),
                       (WORKSHOP, None, "", {"bed_mm": [200, 200]})],  # both on the home fallback
    "three": [(GARAGE, "Garage AD5X", "", {}), (WORKSHOP, "Workshop AD5X", CHAT_B, {}),
              (LAB, "Lab A1", HOME, {})],
    "four-split": [(GARAGE, "Garage AD5X", "", {}), (WORKSHOP, "Workshop AD5X", CHAT_B, {}),
                   (LAB, "Lab A1", CHAT_C, {}),
                   (BENCH, "Bench Marlin", CHAT_C, {"bed_mm": [235, 235]})],
    "four-crowded": [(GARAGE, "Garage AD5X", "", {}), (WORKSHOP, "Workshop AD5X", CHAT_B, {}),
                     (LAB, "Lab A1", HOME, {}),
                     (BENCH, "Bench Marlin", HOME, {"bed_mm": [235, 235]})],
}

# What each roster's Discord claims must come to: dedicated chats, shared chats.
EXPECTED = {
    "one": ({HOME: GARAGE}, {}),
    "two-same-model": ({}, {HOME: [GARAGE, WORKSHOP]}),
    "three": ({CHAT_B: WORKSHOP}, {HOME: [GARAGE, LAB]}),
    "four-split": ({HOME: GARAGE, CHAT_B: WORKSHOP}, {CHAT_C: [LAB, BENCH]}),
    "four-crowded": ({CHAT_B: WORKSHOP}, {HOME: [GARAGE, LAB, BENCH]}),
}

MULTI = [name for name in ROSTERS if len(ROSTERS[name]) > 1]


def run(coro):
    return asyncio.run(coro)


def _yaml_value(value):
    if isinstance(value, list):
        return "[" + ", ".join(str(item) for item in value) + "]"
    return f'"{value}"'


def roster_yaml(name, tmp_path):
    lines = ["discord:", f'  chat_id: "{HOME}"', "paths:", f"  state_home: {tmp_path / 'home'}",
             "printers:"]
    for pid, display, chat, extra in ROSTERS[name]:
        model, connection = _PRINTER[pid]
        lines += [f"  - id: {pid}", f"    model: {model}"]
        if display:
            lines.append(f'    name: "{display}"')
        if chat:
            lines.append(f'    chat_id: "{chat}"')
        for key, value in {**connection, **extra}.items():
            lines.append(f"    {key}: {_yaml_value(value)}")
    path = tmp_path / "local.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def load_roster(name, tmp_path):
    return settings.load(local=roster_yaml(name, tmp_path), environ={})


@pytest.fixture
def bot_cfg(cfg, tmp_path, monkeypatch):
    """The bot cfg fixture carrying one of the rosters, as the process config."""
    def make(name):
        data = copy.deepcopy(cfg)
        data["printers"] = copy.deepcopy(settings.printers(load_roster(name, tmp_path)))
        monkeypatch.setattr(_config, "_override", data)
        return data
    return make


def label(data, pid):
    """The picker label: the display name, with the id when two printers share it."""
    names = [entry.get("name") for entry in settings.printers(data)]
    name = settings.by_id(pid, data).get("name")
    return f"{name} ({pid})" if names.count(name) > 1 else name


def intake_stubs(monkeypatch, calls):
    from print_handy.core import prepared_intake, printer_state

    def fake_load(**kwargs):
        calls.append(("load", kwargs))
        return S()

    async def fake_prepare(event, adapter, state, root, **kwargs):
        calls.append(("prepare", kwargs))
        return {"action": "skip", "reason": "recorded intake"}

    monkeypatch.setattr(printer_state, "load", fake_load)
    monkeypatch.setattr(prepared_intake, "prepare_link", fake_prepare)
    monkeypatch.setattr("print_handy.runtime.print_control.status",
                        lambda **kwargs: {"state": "standby"})


def routed_calls(pid, default):
    """The intake calls for a decided printer: the default keeps the legacy shapes."""
    if pid == default:
        return [("load", {}), ("prepare", {"reuse": None})]
    return [("load", {"printer_id": pid}), ("prepare", {"reuse": None, "printer_id": pid})]


def discord_for(data, clicks=()):
    discord = fake_discord.FakeDiscord(clicks=clicks, chat_id=int(HOME), operator_id=int(OPERATOR))
    for chat in (CHAT_B, CHAT_C, CHAT_X):
        discord.add_channel(int(chat))
    return discord


class RecordingRouter:
    def __init__(self):
        self.events = []
        self.platform_handlers = {}
        self.dispatch_hooks = []

    def attach_platform(self, platform_name, client, adapter):
        pass

    async def dispatch(self, event, gateway):
        self.events.append(event)
        return {"action": "skip", "reason": "recorded"}


# ---------------------------------------------------------------------- loading


@pytest.mark.parametrize("name", list(ROSTERS))
def test_each_printer_loads_its_own_adapter_bed_and_state_folder(name, tmp_path):
    data = load_roster(name, tmp_path)
    entries = settings.printers(data)
    assert [entry["id"] for entry in entries] == [row[0] for row in ROSTERS[name]]
    assert settings.default_printer_id(data) == GARAGE
    folders = set()
    for pid, _display, _chat, extra in ROSTERS[name]:
        model, _connection = _PRINTER[pid]
        view = settings.view_for(pid, data)
        adapter = printers.current(view)
        assert view["printer"]["model"] == model
        assert adapter.connection == printers.MODELS[model].vendor.connection
        bed = extra.get("bed_mm") or printers.MODELS[model].defaults()["printer"]["bed_mm"]
        assert list(adapter.build_volume().bed_mm) == [float(v) for v in bed]
        folders.add(Path(settings.printer_state_dir(pid, data)).name)
    assert folders == {row[0] for row in ROSTERS[name]}
    dedicated, shared = EXPECTED[name]
    assert routing.channel_map(data, "discord") == dedicated
    assert routing.shared_channel_map(data, "discord") == shared


# ---------------------------------------------------------------------- BotCore routing


@pytest.mark.parametrize("name", list(ROSTERS))
def test_every_claimed_channel_is_served_and_an_unclaimed_one_is_silent(name, bot_cfg):
    data = bot_cfg(name)
    dedicated, shared = EXPECTED[name]
    discord = discord_for(data)
    router = RecordingRouter()
    core = runtime.BotCore(discord.client, data, router=router)
    assert (core.channel_printers, core.shared_printers) == (dedicated, shared)
    for chat in [*dedicated, *shared]:
        channel = discord.client.get_channel(int(chat))
        assert run(core.handle_message(discord.message("hello", channel=channel))) is not None
        source = router.events[-1].source
        assert source.printer_id == dedicated.get(chat)
        assert (list(source.shared_printer_ids) if source.shared_printer_ids else None) == shared.get(chat)
        interaction = fake_discord.FakeInteraction(discord, discord.operator, channel=channel)
        assert run(core.run_slash(interaction, "print-help", {})) is not None
        assert router.events[-1].source.printer_id == dedicated.get(chat)
    served = len(router.events)
    channel = discord.client.get_channel(int(CHAT_X))
    assert run(core.handle_message(discord.message("hello", channel=channel))) is None
    interaction = fake_discord.FakeInteraction(discord, discord.operator, channel=channel)
    assert run(core.run_slash(interaction, "print-help", {})) is None
    assert len(router.events) == served


def _shared_cases():
    for name in MULTI:
        for chat, ids in EXPECTED[name][1].items():
            for pid in ids:
                yield pytest.param(name, chat, pid, id=f"{name}-{pid}")


@pytest.mark.parametrize("name,chat,pick", list(_shared_cases()))
def test_a_link_in_a_shared_channel_asks_and_routes_to_the_picked_printer(name, chat, pick, bot_cfg,
                                                                         monkeypatch):
    data = bot_cfg(name)
    candidates = EXPECTED[name][1][chat]
    calls = []
    intake_stubs(monkeypatch, calls)
    discord = discord_for(data, clicks=[{"question": "Which printer", "button": label(data, pick)}])
    core = runtime.BotCore(discord.client, data, router=Router())
    channel = discord.client.get_channel(int(chat))
    out = run(core.handle_message(discord.message(LINK, channel=channel)))
    assert out == {"action": "skip", "reason": "recorded intake"}
    asked = [q for q in discord.questions if "Which printer" in q["question"]]
    assert len(asked) == 1
    assert [c for c in asked[0]["choices"] if "cancel" not in c.casefold()] == \
        [label(data, pid) for pid in candidates]
    assert asked[0]["picked"] == label(data, pick)
    assert calls == routed_calls(pick, GARAGE)


@pytest.mark.parametrize("name,chat", [(n, c) for n in MULTI for c in EXPECTED[n][1]])
def test_an_unanswered_picker_refuses_and_loads_nothing(name, chat, bot_cfg, monkeypatch):
    data = bot_cfg(name)
    data["discord"]["question_timeout_s"] = 1
    calls = []
    intake_stubs(monkeypatch, calls)
    discord = discord_for(data)
    discord.auto = False  # nobody answers: the picker times out
    core = runtime.BotCore(discord.client, data, router=Router())
    channel = discord.client.get_channel(int(chat))
    out = run(core.handle_message(discord.message(LINK, channel=channel)))
    assert out["reason"] == "shared channel: no printer chosen for intake"
    assert calls == []  # never the default printer
    assert any("No printer chosen" in text for text in discord.sent)


@pytest.mark.parametrize("name,chat", [(n, c) for n in ROSTERS for c in EXPECTED[n][0]])
def test_a_link_in_a_dedicated_channel_never_asks(name, chat, bot_cfg, monkeypatch):
    data = bot_cfg(name)
    calls = []
    intake_stubs(monkeypatch, calls)
    discord = discord_for(data)
    core = runtime.BotCore(discord.client, data, router=Router())
    channel = discord.client.get_channel(int(chat))
    out = run(core.handle_message(discord.message(LINK, channel=channel)))
    assert out == {"action": "skip", "reason": "recorded intake"}
    assert not [q for q in discord.questions if "Which printer" in q["question"]]
    assert calls == routed_calls(EXPECTED[name][0][chat], GARAGE)


def test_two_unnamed_printers_of_one_model_are_told_apart_by_id(bot_cfg, monkeypatch):
    data = bot_cfg("two-same-model")
    entries = settings.printers(data)
    assert entries[0]["name"] == entries[1]["name"]
    calls = []
    intake_stubs(monkeypatch, calls)
    discord = discord_for(data, clicks=[{"question": "Which printer", "button": f"({WORKSHOP})"}])
    core = runtime.BotCore(discord.client, data, router=Router())
    run(core.handle_message(discord.message(LINK)))
    choices = [q for q in discord.questions if "Which printer" in q["question"]][0]["choices"]
    name = entries[0]["name"]
    assert f"{name} ({GARAGE})" in choices and f"{name} ({WORKSHOP})" in choices
    assert calls == routed_calls(WORKSHOP, GARAGE)


def _printing(state="printing", filename="a.gcode"):
    return {"state": state, "filename": filename, "layer": None, "total_layer": None,
            "progress": None, "print_duration": None}


def _stop_stubs(monkeypatch, states, calls):
    def fake_status(**kwargs):
        calls.append(("status", kwargs))
        return dict(states[kwargs.get("printer_id") or GARAGE])

    def fake_cancel(filename, **kwargs):
        calls.append(("cancel", filename, kwargs))
        return True, "Stopped."

    monkeypatch.setattr(print_stop, "status", fake_status)
    monkeypatch.setattr(print_stop, "cancel", fake_cancel)
    monkeypatch.setattr(print_stop, "start_in_flight", lambda *args, **kwargs: None)
    monkeypatch.setattr("print_handy.runtime.discord_print_summary.format_event",
                        lambda kind, filename, **kw: f"Print started: {filename}")


@pytest.mark.parametrize("printing_ids,expect", [
    ((), "refuse"),
    ((BENCH,), BENCH),
    ((LAB, BENCH), "ask"),
    ((GARAGE, LAB, BENCH), "ask"),
])
def test_stop_in_a_channel_three_printers_share(printing_ids, expect, bot_cfg, monkeypatch):
    data = bot_cfg("four-crowded")
    candidates = EXPECTED["four-crowded"][1][HOME]
    states = {pid: _printing("printing" if pid in printing_ids else "standby", f"{pid}.gcode")
              for pid in candidates}
    states[WORKSHOP] = _printing("printing", "workshop.gcode")  # its own channel: never a candidate
    calls = []
    _stop_stubs(monkeypatch, states, calls)
    clicks = [{"question": "Stop which", "button": "Lab A1"},
              {"question": "", "button": print_stop.STOP_LABEL}]
    discord = discord_for(data, clicks=clicks)
    core = runtime.BotCore(discord.client, data, router=Router())
    run(core.handle_message(discord.message("/print-stop")))
    asked = [q for q in discord.questions if "Stop which" in q["question"]]
    cancels = [c for c in calls if c[0] == "cancel"]
    assert all(c[2].get("printer_id") != WORKSHOP for c in cancels)
    if expect == "refuse":
        assert cancels == [] and asked == []
        text = discord.sent[-1]
        assert "Nothing to stop" in text and all(label(data, pid) in text for pid in candidates)
    elif expect == "ask":
        assert len(asked) == 1
        offered = [c for c in asked[0]["choices"] if "cancel" not in c.casefold()]
        assert len(offered) == len(printing_ids)
        assert cancels == [("cancel", f"{LAB}.gcode", {"printer_id": LAB})]
    else:
        assert asked == []
        assert cancels == [("cancel", f"{expect}.gcode", {"printer_id": expect})]


# ---------------------------------------------------------------------- web chat


def _wait(predicate, what, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.mark.parametrize("name", MULTI)
def test_web_chat_on_a_multi_printer_roster_asks_which_printer(name, bot_cfg, monkeypatch):
    data = bot_cfg(name)
    ids = [entry["id"] for entry in settings.printers(data)]
    calls = []
    intake_stubs(monkeypatch, calls)
    service = web.WebChatService(data)
    assert service.submit(LINK) is True

    def picker():
        prompt = service.open_prompt()
        return prompt if prompt and prompt["question"].startswith("Which printer") else None

    try:
        prompt = _wait(picker, "a which-printer question")
    except AssertionError:
        outcome = f"chose without asking: {calls}" if calls else "never served the link"
        raise AssertionError(f"web chat {outcome}; entries {service.entries()}") from None
    assert calls == []  # nothing loaded before the answer
    choices = [c for c in prompt["choices"] if "cancel" not in c.casefold()]
    assert choices == [label(data, pid) for pid in ids]
    service.answer(prompt["clarify_id"], prompt["choices"].index(label(data, ids[-1])))
    _wait(lambda: len(calls) >= 2, "the intake")
    assert calls == routed_calls(ids[-1], GARAGE)


def test_web_chat_on_one_printer_is_served_without_a_question(bot_cfg, monkeypatch):
    data = bot_cfg("one")
    data["printers"][0]["chat_id"] = CHAT_B  # a dedicated chat channel elsewhere changes nothing here
    calls = []
    intake_stubs(monkeypatch, calls)
    service = web.WebChatService(data)
    assert service.submit(LINK) is True
    _wait(lambda: len(calls) >= 2, f"the intake; entries {service.entries()}")
    assert calls == routed_calls(GARAGE, GARAGE)
    assert service.open_prompt() is None


# ---------------------------------------------------------------------- Web UI onboarding


class AddHandler:
    """The handler surface printers_post uses, reading settings fresh each time."""

    def __init__(self, environ):
        self.server = S(webui_environ=environ)
        self.environ = environ
        self.pages = []
        self.redirects = []

    def _walkthrough_data(self):
        return settings.load(environ=self.environ)

    def _printers_page(self, **kwargs):
        self.pages.append(kwargs)

    def _redirect(self, location):
        self.redirects.append(unquote(location))


def _post(handler, stage, **fields):
    from print_handy.webui import printer_handlers
    form = {key: [value] for key, value in fields.items()}
    form["stage"] = [stage]
    printer_handlers.printers_post(handler, form)


def _start_roster(tmp_path, entries):
    lines = ["discord:", f'  chat_id: "{HOME}"', "paths:", f"  state_home: {tmp_path / 'home'}",
             "printers:"]
    for pid, display, chat in entries:
        model, connection = _PRINTER[pid]
        lines += [f"  - id: {pid}", f"    model: {model}", f'    name: "{display}"']
        if chat:
            lines.append(f'    chat_id: "{chat}"')
        lines += [f"    {key}: {_yaml_value(value)}" for key, value in connection.items()]
    path = tmp_path / "local.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"PRINT_HANDY_CONFIG": str(path)}


def test_web_ui_grows_one_printer_to_four_with_shared_and_dedicated_channels(tmp_path):
    environ = _start_roster(tmp_path, [(GARAGE, "Garage AD5X", "")])
    handler = AddHandler(environ)
    adds = [
        dict(name="Workshop AD5X", model="flashforge.ad5x", address="http://192.0.2.11:7125",
             routing="shared"),
        dict(name="Lab A1", model="bambulab.a1", address="192.0.2.12", serial="00M00A000000000",
             routing="dedicated", channel=CHAT_B),
        dict(name="Bench Marlin", model="octoprint.marlin", address="http://192.0.2.13:5000",
             routing="shared"),
    ]
    for form in adds:
        before = [e["id"] for e in settings.printers(settings.load(environ=environ))]
        _post(handler, "preview", **form)
        notice = handler.pages[-1].get("notice") or ""
        assert "Nothing has been written yet." in notice, handler.pages[-1]
        _post(handler, "apply", **form)
        assert handler.redirects, handler.pages[-1]
        after = [e["id"] for e in settings.printers(settings.load(environ=environ))]
        assert after[:-1] == before and len(after) == len(before) + 1  # nobody dropped or moved
    data = settings.load(environ=environ)
    ids = [e["id"] for e in settings.printers(data)]
    assert ids == [GARAGE, "workshop-ad5x", "lab-a1", "bench-marlin"]
    assert routing.channel_map(data, "discord") == {CHAT_B: "lab-a1"}
    assert routing.shared_channel_map(data, "discord") == {HOME: [GARAGE, "workshop-ad5x", "bench-marlin"]}
    assert f"Channel {HOME} will be claimed by {GARAGE}, workshop-ad5x, bench-marlin" in handler.redirects[-1]

    # A fifth printer may not take a channel another printer already claims.
    text = Path(environ["PRINT_HANDY_CONFIG"]).read_text(encoding="utf-8")
    _post(handler, "apply", name="Spare AD5X", model="flashforge.ad5x",
          address="http://192.0.2.14:7125", routing="dedicated", channel=CHAT_B)
    assert "already claimed" in handler.pages[-1]["error"]
    assert Path(environ["PRINT_HANDY_CONFIG"]).read_text(encoding="utf-8") == text


def test_web_ui_shared_add_names_the_channel_the_new_printer_joins(tmp_path):
    # A hand-written roster that already shares another channel: the
    # preview must name the channel the new printer joins, not the first
    # shared channel in the file.
    environ = _start_roster(tmp_path, [(LAB, "Lab A1", CHAT_C), (BENCH, "Bench Marlin", CHAT_C),
                                       (GARAGE, "Garage AD5X", "")])
    handler = AddHandler(environ)
    form = dict(name="Workshop AD5X", model="flashforge.ad5x", address="http://192.0.2.11:7125",
                routing="shared")
    _post(handler, "preview", **form)
    notice = handler.pages[-1].get("notice") or ""
    assert f"Channel {HOME} will be claimed by {GARAGE}, workshop-ad5x." in notice, notice
    _post(handler, "apply", **form)
    assert f"Channel {HOME} will be claimed by {GARAGE}, workshop-ad5x." in handler.redirects[-1]
    data = settings.load(environ=environ)
    assert routing.shared_channel_map(data, "discord") == {CHAT_C: [LAB, BENCH],
                                                           HOME: [GARAGE, "workshop-ad5x"]}
