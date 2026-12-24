"""Slash-command autocomplete answers inside Discord's 3 seconds, whatever its source is doing.

Discord drops an autocomplete answer after about 3 seconds and shows "Loading options failed". The
sources can take longer: the job list waits 10 s for the print-number registry when another process
holds it, Spoolman gets 8 s and Moonraker 15 s. Each source here is held on an event, so nothing
depends on timing: an answer that arrives while the source is still held did not wait for it.
"""
import asyncio
import contextlib
import json
import threading
import types
from unittest import mock

import pytest

from print_handy import macros
from print_handy.bot import client
from print_handy.runtime import print_control, print_next, print_records, spool_sync

HOLD_S = 5  # ends a held source when the code under test waits for it; never reached when it does not
ANSWER_S = getattr(client, "_AC_ANSWER_S", None)  # the shipped wait, before the fixture below


class Source:
    """One provider's real source function, replaced by one that counts, and waits while held."""

    def __init__(self, value):
        self.value = value
        self.started, self.finished, self.threads = [], [], []
        self.free = threading.Event()
        self.free.set()

    def __call__(self, *args, **kwargs):
        self.started.append(args)
        self.threads.append(threading.get_ident())
        self.free.wait(HOLD_S)
        self.finished.append(args)
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def _install(kind, monkeypatch, tmp_path):
    """(provider, its held source, the choices it offers)."""
    if kind == "job":
        source = Source([{"index": 57, "title": "Benchy"}, {"index": 58, "title": "Gear"}])
        monkeypatch.setattr(print_control, "printed_jobs", source)
        return client._ac_jobs, source, [("#57 Benchy", "57"), ("#58 Gear", "58")]
    if kind == "spool":
        source = Source([{"spool_id": 9, "name": "Sunlu PLA"}])
        monkeypatch.setattr(spool_sync, "shelf_spools", source)
        return client._ac_spools, source, [("#9 Sunlu PLA", "9")]
    if kind == "macro":
        source = Source(types.SimpleNamespace(macros=[types.SimpleNamespace(name="CLEAN_NOZZLE")]))
        monkeypatch.setattr(macros, "discover", source)
        return client._ac_macros, source, [("CLEAN_NOZZLE", "CLEAN_NOZZLE")]
    if kind == "plan":
        source = Source([tmp_path / "gear.json", tmp_path / "benchy.json"])
        monkeypatch.setattr(print_records, "PLANS_DIR", types.SimpleNamespace(glob=source))
        return client._ac_plans, source, [("benchy", "benchy"), ("gear", "gear")]
    source = Source({"parts": [{"id": "plate-1", "quantity": 1}, {"id": "plate-2", "quantity": 1}]})
    monkeypatch.setattr(print_next, "load_plan", source)
    return client._ac_plates, source, [("plate-1", "plate-1"), ("plate-2", "plate-2")]


KINDS = ("job", "plan", "plate", "spool", "macro")


def _interaction(plan_id="benchy"):
    interaction = mock.Mock()
    interaction.namespace.plan_id = plan_id
    return interaction


def _pairs(choices):
    return [(c.name, c.value) for c in choices]


async def _settled():
    """The read left running has finished, and the loop has seen it."""
    others = asyncio.all_tasks() - {asyncio.current_task()}
    if others:
        await asyncio.wait(others)


@pytest.fixture(autouse=True)
def _patient(monkeypatch):
    """A busy test machine never runs into the wait: only a held source does (see _hold)."""
    monkeypatch.setattr(client, "_AC_ANSWER_S", 60, raising=False)


@contextlib.contextmanager
def _hold(source, monkeypatch):
    """Hold the source, with a wait that is short because it is always used up."""
    source.free.clear()
    with monkeypatch.context() as patch:
        patch.setattr(client, "_AC_ANSWER_S", 0.05, raising=False)
        try:
            yield
        finally:
            source.free.set()


def test_the_wait_leaves_room_inside_discords_window():
    assert ANSWER_S is not None and ANSWER_S <= 2.5


@pytest.mark.parametrize("kind", KINDS)
def test_answers_while_the_source_is_held_and_asks_it_once(kind, monkeypatch, tmp_path):
    provider, source, expected = _install(kind, monkeypatch, tmp_path)

    async def scenario():
        with _hold(source, monkeypatch):
            for typed in ("", "x", "xy"):  # three keystrokes during one slow read
                choices = await provider(_interaction(), typed)
                assert source.finished == [], "the answer waited for its source"
                assert choices == []
            assert len(source.started) == 1, "a keystroke started another read beside the slow one"
        await _settled()
        # The slow read is over: the next keystroke reads again and offers the current list.
        assert _pairs(await provider(_interaction(), "")) == expected
        assert len(source.started) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", KINDS)
def test_reads_its_source_off_the_event_loop(kind, monkeypatch, tmp_path):
    provider, source, expected = _install(kind, monkeypatch, tmp_path)
    assert _pairs(asyncio.run(provider(_interaction(), ""))) == expected
    assert source.threads and threading.get_ident() not in source.threads


def test_a_held_source_offers_the_last_list_filtered_by_what_is_typed(monkeypatch, tmp_path):
    provider, source, expected = _install("job", monkeypatch, tmp_path)

    async def scenario():
        assert _pairs(await provider(_interaction(), "")) == expected
        with _hold(source, monkeypatch):
            assert _pairs(await provider(_interaction(), "gea")) == [("#58 Gear", "58")]
            assert len(source.finished) == 1
            monkeypatch.setattr(client, "_AC_KEEP_S", 0)  # too old to offer
            assert await provider(_interaction(), "gea") == []

    asyncio.run(scenario())


def test_a_held_plan_does_not_offer_another_plans_plates(monkeypatch):
    held, other = Source({"parts": [{"id": "a-1", "quantity": 1}]}), Source({"parts": [{"id": "b-1", "quantity": 1}]})
    monkeypatch.setattr(print_next, "load_plan", lambda plan_id: (held if plan_id == "a" else other)())

    async def scenario():
        assert _pairs(await client._ac_plates(_interaction("b"), "")) == [("b-1", "b-1")]
        with _hold(held, monkeypatch):
            assert await client._ac_plates(_interaction("a"), "") == []

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", KINDS)
def test_a_source_that_fails_offers_nothing_and_is_asked_again(kind, monkeypatch, tmp_path):
    provider, source, expected = _install(kind, monkeypatch, tmp_path)
    good, source.value = source.value, OSError("no answer")

    async def scenario():
        assert await provider(_interaction(), "") == []
        source.value = good
        assert _pairs(await provider(_interaction(), "")) == expected

    asyncio.run(scenario())


def test_real_plan_files_keep_their_order_filter_and_cap(monkeypatch, tmp_path):
    for n in range(30, 0, -1):
        (tmp_path / f"Plan-{n:02d}.json").write_text(json.dumps({}))
    (tmp_path / "notes.txt").write_text("not a plan")
    monkeypatch.setattr(print_records, "PLANS_DIR", tmp_path)
    names = [c.value for c in asyncio.run(client._ac_plans(_interaction(), ""))]
    assert names == [f"Plan-{n:02d}" for n in range(1, 26)]
    assert [c.value for c in asyncio.run(client._ac_plans(_interaction(), "plan-3"))] == ["Plan-30"]
