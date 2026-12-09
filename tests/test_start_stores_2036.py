"""Two printers start one remote file name: each keeps its own start stores (#2036).

The garage and workshop AD5Xs (same model) start jobs that upload under one
remote name (same title, plate and G-code), each through print-now with the
first start's claim still held. The start context sidecar, the recorded start
card and the start claim are kept per printer, so each printer's listener
reads its own context, edits its own card and settles its own claim. Files
written before the stores were per printer are still read after a restart.

Offline only: Moonraker and chat are fakes; no printer is contacted.
"""
import asyncio
import json
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from print_handy import settings
from print_handy.bot.handlers import common as handlers_common
from print_handy.core import printer_state
from print_handy.gcode import artifact as gcode_artifact
from print_handy.jobs import common as jobs_common
from print_handy.jobs import store as jobs_store
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import moonraker_event_listener as mel
from print_handy.runtime import print_alert_buttons as pab
from print_handy.runtime import print_next, print_records, start_claims
from tests.bound_names import patch_bound, setattr_bound
from tests.test_per_printer_state import moonraker as moonraker, state_root as state_root
from tests.test_printer_scoping_2036 import (GARAGE, SHARED, WORKSHOP, _cube_job, _held_after_first_read,
                                             as_listener as as_listener, fleet as fleet)

CHAT = {GARAGE: "111", WORKSHOP: "222"}
CARD = {GARAGE: "garage-card", WORKSHOP: "workshop-card"}
REAL_LOAD = printer_state.load
REAL_RECORD_START = launch_print_now.record_start


@pytest.fixture
def stores(fleet, state_root, moonraker, monkeypatch):
    """The three start stores in the temp state, and real hardware records for both AD5Xs."""
    paths = SimpleNamespace(claims=moonraker / "claims.json", cards=moonraker / "start_messages.json",
                            context=moonraker / "print_handy_context.json")
    monkeypatch.setattr(mel, "START_CLAIMS", paths.claims)
    monkeypatch.setattr(start_claims, "START_CLAIMS", paths.claims)
    monkeypatch.setattr(print_next, "START_MESSAGES", paths.cards)
    monkeypatch.setenv("PRINT_HANDY_CONTEXT_PATH", str(paths.context))
    setattr_bound(monkeypatch, jobs_store, "CONTEXT", paths.context)
    setattr_bound(monkeypatch, jobs_common, "ARCHIVE", moonraker)  # where _cube_job files the jobs
    monkeypatch.setattr(print_records, "PRINTS_DIR", moonraker / "Prints")
    monkeypatch.setattr(mel, "log", lambda line: None)
    monkeypatch.setattr(mel, "warn", lambda line: None)
    for pid in (GARAGE, WORKSHOP):
        printer_state.seed_hardware_record(pid, settings.view_for(pid, fleet))
    # The real start record, which reads the whole hardware record: the moonraker fixture
    # stands both in. Undone before that fixture stops its own patches.
    with mock.patch.object(printer_state, "load", REAL_LOAD), \
            patch_bound(launch_print_now, "record_start", REAL_RECORD_START):
        yield paths


def _start(root, pid):
    """One AD5X's start through print-now (real start record), then its start card as the bot posts it."""
    jp, g = _cube_job(root, pid)
    assert launch_print_now.print_now(jp)["started"] is True
    remote = jobs_store.remote_name(g, gcode_artifact.file_sha256(g), {"title": "Cube"})

    async def send(message):
        return SimpleNamespace(message_id=CARD[pid])

    detail = print_next.SUBMITTED_MARK + "\n" + json.dumps({"file": remote})
    asyncio.run(handlers_common._announce_command_start(
        send, {"gcode": str(g), "job_json": str(jp)}, detail, job=json.loads(jp.read_text()),
        chat_id=CHAT[pid]))
    return remote, g


def _card_edits(monkeypatch):
    edits = []
    monkeypatch.setattr(pab, "edit_message",
                        lambda token, channel, mid, text: edits.append((mid, channel)) or True)
    monkeypatch.setattr(mel, "_bot_token", lambda: "token")
    monkeypatch.setattr(mel, "_objects_line", lambda filename: "")
    monkeypatch.setattr(mel.print_summary, "format_event",
                        lambda event, filename, **kw: f"{mel.print_summary.VERBS[event]}: {filename}")
    return edits


def test_two_ad5x_starts_of_one_remote_name_keep_their_own_context_card_and_claim(
        stores, as_listener, monkeypatch):
    garage_remote, garage_g = _start(stores.claims.parent, GARAGE)
    remote, workshop_g = _start(stores.claims.parent, WORKSHOP)  # the garage claim is still held
    assert remote == garage_remote
    assert start_claims.claimed_start_filenames(path=stores.claims) == [remote]
    edits = _card_edits(monkeypatch)
    for pid, g in ((GARAGE, garage_g), (WORKSHOP, workshop_g)):
        as_listener(pid)
        context = print_records.load_context(remote)
        assert context["slicer_settings"]["local_gcode"] == str(g.resolve()), pid
        assert mel.start_claimed(remote)
    as_listener(GARAGE)
    assert mel.announce_warmup_done(remote)
    as_listener(WORKSHOP)
    assert mel.announce_warmup_done(remote)
    assert edits == [(CARD[GARAGE], CHAT[GARAGE]), (CARD[WORKSHOP], CHAT[WORKSHOP])]
    # The garage printer settles its claim; the workshop's claim of the same name stays.
    as_listener(GARAGE)
    mel.release_start_claim(remote)
    assert not mel.start_claimed(remote)
    as_listener(WORKSHOP)
    assert mel.start_claimed(remote)


def test_first_ad5x_abandoned_start_is_reported_after_the_second_claims_its_name(
        stores, as_listener, monkeypatch):
    _start(stores.claims.parent, GARAGE)
    remote, _g = _start(stores.claims.parent, WORKSHOP)
    edits = _card_edits(monkeypatch)
    as_listener(GARAGE)
    listener = mel.Listener()
    # The garage AD5X went back to standby cold two minutes ago without printing its start.
    listener.abandoned_watch.observe(remote, "standby", 0.0, 0.0, now=time.time() - 120,
                                     claimed_at=mel.start_claim_time(remote))
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})
    leases = []
    monkeypatch.setattr(listener, "_release_abandoned_lease", leases.append)
    asyncio.run(listener.poll_abandoned_starts())
    assert edits == [(CARD[GARAGE], CHAT[GARAGE])] and leases == [remote]
    assert not mel.start_claimed(remote)
    # The workshop's start of the same name keeps its claim and its card.
    as_listener(WORKSHOP)
    assert mel.start_claimed(remote)
    assert mel.announce_warmup_done(remote)
    assert edits[-1] == (CARD[WORKSHOP], CHAT[WORKSHOP])


def test_old_shape_start_stores_on_disk_are_read_after_a_second_printer_starts_the_name(
        stores, as_listener, monkeypatch):
    # The garage AD5X started before the upgrade: its claim, card and context are on disk in
    # the old shapes, keyed by remote name only. After a restart the workshop AD5X starts the
    # same name; each printer still finds its own entries.
    _jp, garage_g = _cube_job(stores.claims.parent, GARAGE)
    remote = jobs_store.remote_name(garage_g, gcode_artifact.file_sha256(garage_g), {"title": "Cube"})
    claimed_at = time.time() - 30
    stores.claims.write_text(json.dumps({remote: claimed_at, start_claims.PRINTERS_KEY: {remote: GARAGE}}))
    stores.cards.write_text(json.dumps({remote: {"message_id": CARD[GARAGE], "ts": claimed_at,
                                                 "channel_id": CHAT[GARAGE]}}))
    stores.context.write_text(json.dumps({"jobs": {remote: {
        "job_key": remote, "title": "Cube", "slicer_settings": {"local_gcode": str(garage_g.resolve())}}}}))
    as_listener(GARAGE)
    assert mel.start_claim_time(remote) == claimed_at
    as_listener(None)
    workshop_remote, workshop_g = _start(stores.claims.parent, WORKSHOP)
    assert workshop_remote == remote
    edits = _card_edits(monkeypatch)
    as_listener(GARAGE)
    assert mel.start_claim_time(remote) == claimed_at
    assert print_records.load_context(remote)["slicer_settings"]["local_gcode"] == str(garage_g.resolve())
    assert mel.announce_warmup_done(remote)
    as_listener(WORKSHOP)
    assert mel.start_claim_time(remote) > claimed_at
    assert print_records.load_context(remote)["slicer_settings"]["local_gcode"] == str(workshop_g.resolve())
    assert mel.announce_warmup_done(remote)
    assert edits == [(CARD[GARAGE], CHAT[GARAGE]), (CARD[WORKSHOP], CHAT[WORKSHOP])]


# ---------------------------------------------------------------- concurrent starts
# Two printers start at the same moment: the garage's read of a shared store is held until
# the workshop's read runs. Unlocked, both writers merge into the same old copy and the
# later write drops the other printer's entry; locked, the workshop waits for the garage.

def _race(store, use_store, garage, workshop):
    """Run garage() in a thread and workshop() here, with the garage's first read of store held."""
    first_read, second_read = threading.Event(), threading.Event()
    use_store(_held_after_first_read(store, first_read, second_read))
    thread = threading.Thread(target=garage)
    thread.start()
    assert first_read.wait(5)
    workshop()
    thread.join(5)
    assert not thread.is_alive()


def _use_claims(monkeypatch):
    def use(held):
        monkeypatch.setattr(launch_print_now, "START_CLAIMS", held)
        monkeypatch.setattr(start_claims, "START_CLAIMS", held)
    return use


def test_two_printers_claiming_at_once_both_keep_their_claim(stores, as_listener, monkeypatch):
    _race(stores.claims, _use_claims(monkeypatch),
          lambda: launch_print_now.claim_start_announcement(SHARED, printer_id=GARAGE),
          lambda: launch_print_now.claim_start_announcement(SHARED, printer_id=WORKSHOP))
    for pid in (GARAGE, WORKSHOP):
        as_listener(pid)
        assert mel.start_claimed(SHARED), pid


def test_a_release_racing_another_printers_claim_keeps_that_claim(stores, as_listener, monkeypatch):
    launch_print_now.claim_start_announcement(SHARED, printer_id=GARAGE)
    _race(stores.claims, _use_claims(monkeypatch),
          lambda: start_claims.release_start_claim(SHARED, printer_id=GARAGE),
          lambda: launch_print_now.claim_start_announcement(SHARED, printer_id=WORKSHOP))
    as_listener(GARAGE)
    assert not mel.start_claimed(SHARED)  # released, and not brought back by a stale copy
    as_listener(WORKSHOP)
    assert mel.start_claimed(SHARED)


def test_two_printers_recording_start_cards_at_once_both_keep_their_card(stores, monkeypatch):
    _race(stores.cards, lambda held: monkeypatch.setattr(print_next, "START_MESSAGES", held),
          lambda: print_next.record_start_message(SHARED, CARD[GARAGE], chat_id=CHAT[GARAGE],
                                                  printer_id=GARAGE),
          lambda: print_next.record_start_message(SHARED, CARD[WORKSHOP], chat_id=CHAT[WORKSHOP],
                                                  printer_id=WORKSHOP))
    for pid in (GARAGE, WORKSHOP):
        assert print_next.take_start_message_target(SHARED, printer_id=pid) == (CARD[pid], CHAT[pid]), pid


def test_two_printers_recording_start_context_at_once_both_keep_their_context(
        stores, as_listener, monkeypatch):
    gcode = {pid: _cube_job(stores.claims.parent, pid)[1] for pid in (GARAGE, WORKSHOP)}
    remote = jobs_store.remote_name(gcode[GARAGE], gcode_artifact.file_sha256(gcode[GARAGE]), {"title": "Cube"})
    _race(stores.context, lambda held: setattr_bound(monkeypatch, launch_print_now, "CONTEXT", held),
          lambda: launch_print_now.record_start(gcode[GARAGE], remote),
          lambda: launch_print_now.record_start(gcode[WORKSHOP], remote))
    for pid in (GARAGE, WORKSHOP):
        as_listener(pid)
        context = print_records.load_context(remote)
        assert context["slicer_settings"]["local_gcode"] == str(gcode[pid].resolve()), pid
