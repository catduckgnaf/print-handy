"""/print-again and the command start post read whole plates of G-code off the bot's event loop.

A 57 MB plate read on the loop held every chat, button and heartbeat after the Start tap, and the
start post's job lookup reads every plate of the job. These tests check which thread does the reading
and what can happen on the loop meanwhile: a second command, a second tap, a shutdown. Temp files
only; print_next.start is a fake, so nothing starts.
"""
import asyncio
import json
import threading
from types import SimpleNamespace as S

import pytest

from print_handy.bot.handlers import common as handlers_common
from print_handy.runtime import discord_print_summary as summary
from print_handy.runtime import print_control as pc
from print_handy.runtime import print_next
from tests.bot.test_reprint_reslice_offer_2234 import _archive, _plugin, plugin_cfg as plugin_cfg
from tests.bot.test_shared_channel import (GARAGE, HOME, WORKSHOP, PickingAdapter, SharedGateway,
                                           shared_event)
from tests.runtime.test_print_next import Interaction, plate_clicks

FACTS = "; total filament used [g] = 12.5\n; estimated printing time (normal mode) = 1h 0m 0s\n"
WAIT_S = 5  # only ever reached when the loop is held


@pytest.fixture
def again(plugin_cfg, monkeypatch, tmp_path):
    """One printed two-plate job, a chat that taps Start, a recorded fake start, and who read what where."""
    job_json, plate = _archive(tmp_path, monkeypatch, ran_on=WORKSHOP)
    second = plate.with_name("plate_2.gcode")
    for path in (plate, second):
        path.write_text(path.read_text() + FACTS if path.exists() else FACTS)
    job = json.loads(job_json.read_text())
    job["derived_plates"] = [{"gcode": str(plate), "plate_id": 1}, {"gcode": str(second), "plate_id": 2}]
    job_json.write_text(json.dumps(job))
    monkeypatch.setattr(summary, "ARCHIVE", tmp_path)
    monkeypatch.setattr(print_next, "START_MESSAGES", tmp_path / "start_messages.json")
    target = {"title": "Wall Hook", "gcode": str(plate.resolve()), "job_json": str(job_json.resolve()),
              "printer_id": WORKSHOP, "index": 1}
    monkeypatch.setattr(pc, "resolve_print", lambda query: dict(target))
    monkeypatch.setattr(pc, "target_project_info", lambda target: None)
    monkeypatch.setattr(pc, "queue_copies", lambda target, **kw: None)
    monkeypatch.setattr(pc, "arm_reprint_run", lambda target: None)
    rig = S(target=target, starts=[], reads=[], detail="started")

    async def start(target):
        rig.starts.append(target["gcode"])
        return True, rig.detail
    monkeypatch.setattr(print_next, "start", start)
    for owner, name in ((summary, "gcode_metadata"), (summary, "find_job")):
        monkeypatch.setattr(owner, name, _spy(rig.reads, name, getattr(owner, name)))
    rig.adapter = PickingAdapter(pick=lambda question, choices: rig.pick(choices))
    rig.pick = lambda choices: pc.AGAIN_LABEL
    rig.gateway = SharedGateway(rig.adapter, shared={HOME: [GARAGE, WORKSHOP]})
    rig.say = lambda text: _plugin().print_again_dispatch(shared_event(text), rig.gateway)
    rig.texts = lambda: [text for _chat, text in rig.adapter.sent]
    return rig


def _spy(reads, name, real):
    def spied(*args, **kwargs):
        reads.append((name, threading.current_thread() is threading.main_thread()))
        return real(*args, **kwargs)
    return spied


def _hold(monkeypatch, name):
    """Make the first ``name`` call wait until the loop lets it go; ``held.loop_ran`` says whether it did."""
    held = S(entered=threading.Event(), go=threading.Event(), loop_ran=None, finished=False)
    real = getattr(summary, name)

    def waiting(*args, **kwargs):
        first = not held.entered.is_set()
        held.entered.set()
        if first:
            held.loop_ran = held.go.wait(WAIT_S)
        result = real(*args, **kwargs)
        held.finished = True
        return result
    monkeypatch.setattr(summary, name, waiting)
    return held


async def _entered(held):
    assert await asyncio.to_thread(held.entered.wait, 2 * WAIT_S)


def _on_loop(rig):
    return [name for name, main in rig.reads if main]


def test_a_reprint_of_several_copies_reads_no_gcode_on_the_loop(again):
    asyncio.run(again.say("/print-again 1 x3"))
    assert again.starts == [again.target["gcode"]]
    assert {name for name, _main in again.reads} == {"gcode_metadata", "find_job"}
    assert _on_loop(again) == []
    question, _choices = again.adapter.questions[0]
    assert "Each copy: ~1h 0m printing, ~12.5 g filament" in question
    preparing, started = again.texts()
    assert preparing.startswith("Preparing to start Wall Hook")
    assert "estimated print time ~1h 0m" in preparing.casefold()
    job, plate = summary.find_job(again.target["gcode"])
    assert started.splitlines()[:4] == summary.format_started(job, plate).splitlines()[:4]
    assert started.startswith("Print started: Wall Hook") and "Plate 1 of 2" in started


def test_the_next_copy_question_reads_no_gcode_on_the_loop(again, monkeypatch):
    monkeypatch.setattr(pc, "next_copy_target",
                        lambda **kw: {**again.target, "copy_number": 2, "copies": 3})
    monkeypatch.setattr(pc, "mark_copy_started", lambda **kw: None)
    asyncio.run(again.say("/print-again next"))
    assert again.adapter.questions[0][0].startswith("Print copy 2 of 3 of Wall Hook?\nThis copy: ~1h 0m printing")
    assert again.starts == [again.target["gcode"]] and _on_loop(again) == []


def test_the_project_scope_question_is_built_off_the_loop(again, monkeypatch):
    info = {"plates": [{"completed_quantity": 1, "quantity": 1}]}
    monkeypatch.setattr(pc, "target_project_info", lambda target: info)
    monkeypatch.setattr(pc, "scope_question", lambda target, info: "Which plates?")
    monkeypatch.setattr(pc, "project_scope_targets", lambda target, scope: [{**target, "copies": 2}])
    monkeypatch.setattr(pc, "queue_project_sequence", lambda targets, **kw: None)
    again.pick = lambda choices: "Entire project" if "Entire project" in choices else pc.AGAIN_LABEL
    asyncio.run(again.say("/print-again 1"))
    assert "Copy 1 of 2" in again.adapter.questions[-1][0]
    assert again.starts == [again.target["gcode"]] and _on_loop(again) == []


@pytest.mark.parametrize("name, starts_so_far", [("gcode_metadata", 0), ("find_job", 1)])
def test_a_second_command_during_a_read_starts_and_announces_nothing(again, monkeypatch, name, starts_so_far):
    """The estimate is read before the start and the lookup after it: both now leave the loop free."""
    held = _hold(monkeypatch, name)

    async def scenario():
        first = asyncio.ensure_future(again.say("/print-again 1"))
        await _entered(held)
        assert held.loop_ran is None, "the read held the loop"
        assert len(again.starts) == starts_so_far
        out = await again.say("/print-again 1")
        assert out["reason"] == "print again prompt already active"
        held.go.set()
        await first
    asyncio.run(scenario())
    assert held.loop_ran is True
    assert again.starts == [again.target["gcode"]]
    assert len(again.adapter.questions) == 1
    assert sum(text.startswith("Print started") for text in again.texts()) == 1


@pytest.mark.parametrize("name, starts", [("gcode_metadata", 0), ("find_job", 1)])
def test_a_shutdown_during_a_read_waits_for_it_and_starts_nothing_more(again, monkeypatch, name, starts):
    held = _hold(monkeypatch, name)

    async def scenario():
        first = asyncio.ensure_future(again.say("/print-again 1"))
        await _entered(held)
        assert held.loop_ran is None, "the read held the loop"
        first.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not first.done(), "the thread is still reading"
        held.go.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert held.finished
        again.pick = lambda choices: pc.AGAIN_CANCEL_LABEL
        await again.say("/print-again 1")  # the chat's prompt guard was released
    asyncio.run(scenario())
    assert len(again.starts) == starts
    assert not any(text.startswith("Print started") for text in again.texts())
    assert len(again.adapter.questions) == 2


def test_a_preparing_start_is_registered_once_for_the_listeners_edit(again):
    remote = "Wall-Hook.gcode"
    sent = []

    async def send(text):
        sent.append(text)
        return S(message_id="card-1")
    detail = print_next.SUBMITTED_MARK + "\n" + json.dumps({"file": remote})
    asyncio.run(handlers_common._announce_command_start(send, again.target, detail, chat_id="111"))
    assert _on_loop(again) == []
    assert len(sent) == 1 and sent[0].startswith("Start accepted, waiting for the printer: Wall Hook")
    assert print_next.take_start_message_target(remote, printer_id=WORKSHOP) == ("card-1", "111")


def test_a_failed_lookup_still_posts_the_start(again, monkeypatch):
    def broken(filename):
        raise ValueError("bad record")
    monkeypatch.setattr(summary, "find_job", broken)
    sent = []

    async def send(text):
        sent.append(text)
    asyncio.run(handlers_common._announce_command_start(send, again.target, "started"))
    assert len(sent) == 1 and sent[0].startswith("Print started")


def test_a_second_tap_on_a_plate_button_during_the_lookup_starts_nothing(tmp_path, monkeypatch):
    starts = []
    on_interaction, picker, _ = plate_clicks(tmp_path, monkeypatch, starts)
    pick = Interaction(f"pbplate:pick:{picker}", ["plate3"])
    asyncio.run(on_interaction(pick))
    go_id = pick.out[0][2].items[0].custom_id
    held = _hold(monkeypatch, "find_job")
    first, second = Interaction(go_id), Interaction(go_id)

    async def scenario():
        tap = asyncio.ensure_future(on_interaction(first))
        await _entered(held)
        assert held.loop_ran is None, "the lookup held the loop"
        await on_interaction(second)
        held.go.set()
        await tap
    asyncio.run(scenario())
    assert len(starts) == 1
    assert "already used" in str(second.out)
    assert str(first.out).count("Print started") == 1 and "Print started" not in str(second.out)
