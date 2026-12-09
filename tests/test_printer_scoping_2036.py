"""Four printers, one install: each printer's state stays its own (#2036, criterion 2).

The roster has four printers. Two are the same model (two AD5Xs), and the two
AD5X jobs upload under the same remote file name (same title, plate and
G-code). Each test acts on one printer through a production entry point and
proves another printer's spool claims, files, status, alerts, approvals,
leases and controls are not read, changed, satisfied or cleared by it.

Offline only: Moonraker, Spoolman and chat are fakes; no printer is contacted.
"""
import asyncio
import copy
import json
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

from print_handy import instance, printer_control, settings
from print_handy.core import control_lock, launch_state, model_job, printer_state
from print_handy.gcode import artifact as gcode_artifact
from print_handy.jobs import common as jobs_common
from print_handy.jobs import store as jobs_store
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import _config, klipper_report, print_stop, spool_sync, start_claims
from print_handy.runtime import discord_print_summary as summary
from print_handy.runtime import moonraker_event_listener as mel
from print_handy.runtime import print_alert_buttons as pab
from tests.test_per_printer_state import (_MR, _make_job, _spool_client, moonraker as moonraker,
                                          state_root as state_root)

GARAGE, WORKSHOP, OFFICE, SHED = "garage-ad5x", "workshop-ad5x", "office-k1", "shed-a1"
URL = {GARAGE: "http://garage.test:7125", WORKSHOP: "http://workshop.test:7125",
       OFFICE: "http://office.test:7125"}

FLEET = f"""
discord:
  chat_id: "111"
printers:
  - id: {GARAGE}
    name: Garage AD5X
    model: flashforge.ad5x
    moonraker_url: {URL[GARAGE]}
  - id: {WORKSHOP}
    name: Workshop AD5X
    model: flashforge.ad5x
    chat_id: "222"
    moonraker_url: {URL[WORKSHOP]}
  - id: {OFFICE}
    name: Office K1
    model: creality.k1
    chat_id: "333"
    moonraker_url: {URL[OFFICE]}
  - id: {SHED}
    name: Shed A1
    model: bambulab.a1
    chat_id: "444"
    lan_host: 192.0.2.64
    lan_serial: "00M00A000000000"
"""

SHARED = "Cube_x_" + "ab" * 32 + ".gcode"


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """The four-printer roster as this process's settings; paths stay the suite's temp ones."""
    local = tmp_path / "fleet.yaml"
    local.write_text(FLEET)
    data = settings.load(home=settings.HOME, local=local, environ={})
    data["paths"] = copy.deepcopy(_config.cfg()["paths"])
    assert [entry["id"] for entry in data["printers"]] == [GARAGE, WORKSHOP, OFFICE, SHED]
    monkeypatch.setattr(settings, "_override", data)
    monkeypatch.setattr(_config, "_override", data)
    return data


@pytest.fixture
def as_listener():
    """Run as one printer's listener process (instance identity), reset after the test."""
    yield instance.set_printer_id
    instance.set_printer_id(None)


def _quiet(monkeypatch):
    monkeypatch.setattr(mel, "log", lambda line: None)
    monkeypatch.setattr(mel, "warn", lambda line: None)


# ---------------------------------------------------------------- spool claims

def test_one_spool_is_loaded_on_only_one_of_four_printers(fleet, state_root):
    printer_state.save({"spool": {}, "filament_slots": {"1": {"spoolman_id": 7}}}, GARAGE)
    for pid in (WORKSHOP, OFFICE, SHED):
        printer_state.save({"spool": {}, "filament_slots": {}}, pid)
    for pid in (WORKSHOP, OFFICE, SHED):
        with pytest.raises(spool_sync.SpoolError, match=f"already loaded on {GARAGE}"):
            spool_sync.bind_slot(1, 7, client=_spool_client, mr=_MR, printer_id=pid,
                                 push_screen_update=False)
    out = spool_sync.bind_slot(1, 9, client=_spool_client, mr=_MR, printer_id=WORKSHOP,
                               push_screen_update=False)
    assert out["spool_id"] == 9
    assert printer_state.load(GARAGE)["filament_slots"]["1"]["spoolman_id"] == 7
    assert printer_state.load(WORKSHOP)["filament_slots"]["1"]["spoolman_id"] == 9
    assert printer_state.load(OFFICE)["filament_slots"] == {}
    # The same-model sibling now holds spool 9: the garage AD5X cannot take it either.
    with pytest.raises(spool_sync.SpoolError, match=f"already loaded on {WORKSHOP}"):
        spool_sync.bind_slot(2, 9, client=_spool_client, mr=_MR, printer_id=GARAGE,
                             push_screen_update=False)


# ---------------------------------------------------------------- files, approvals, leases

def _cube_job(root, pid):
    jp, g, job = _make_job(root, pid, pid)
    job["title"] = "Cube"  # both AD5X jobs upload under one remote name
    jp.write_text(json.dumps(job))
    return jp, g


def test_same_remote_name_on_two_ad5x_uploads_starts_and_approves_per_printer(
        fleet, state_root, moonraker, monkeypatch):
    monkeypatch.setenv("MOONRAKER_URL", "http://global-default.test:7125")
    jobs = {pid: _cube_job(moonraker, pid) for pid in (GARAGE, WORKSHOP)}
    held = launch_state.acquire(OFFICE, remote="office.gcode")
    run, mr = model_job.subprocess.run, jobs_common._mr
    remotes = {}
    try:
        with mock.patch.object(model_job.printer_state, "load",
                               side_effect=lambda printer_id=None: {"moonraker_url": URL[printer_id or GARAGE]}):
            for pid, (jp, _g) in jobs.items():
                runs, mrs = len(run.call_args_list), len(mr.call_args_list)
                assert launch_print_now.print_now(jp)["started"] is True
                uploads = [c for c in run.call_args_list[runs:]
                           if len(c.args[0]) >= 2 and c.args[0][1] == "upload"]
                assert uploads and {c.kwargs["env"]["MOONRAKER_URL"] for c in uploads} == {URL[pid]}
                remotes[pid] = {c.args[0][3] for c in uploads}
                calls = mr.call_args_list[mrs:]
                assert calls and {c.args[0]["moonraker_url"] for c in calls} == {URL[pid]}
        assert [row["remote"] for row in launch_state.pending(OFFICE)] == ["office.gcode"]
    finally:
        held.release()
    assert remotes[GARAGE] == remotes[WORKSHOP]  # the shared file name this test is about
    for pid, (jp, g) in jobs.items():
        sha = gcode_artifact.file_sha256(g)
        for other in (GARAGE, WORKSHOP, OFFICE):
            with launch_state.transaction(other) as con:
                assert len(launch_state.consumed(con, str(jp.resolve()), sha)) == (other == pid)


# ---------------------------------------------------------------- status and controls

class FakeMoonraker:
    """Moonraker for three printers, keyed by base URL; an unknown base raises."""

    def __init__(self, states):
        self.states = states
        self.posts = []

    def __call__(self, base, path, method="GET", data=None, timeout=10):
        st = self.states[base.rstrip("/")]
        if method == "POST":
            self.posts.append((base.rstrip("/"), path))
            if path == "/printer/print/cancel":
                st["state"] = "cancelled"
            return {"result": "ok"}
        if path.startswith("/printer/objects/query?print_stats"):
            return {"result": {"status": {
                "print_stats": {"state": st["state"], "filename": st["filename"], "info": {},
                                "print_duration": 60.0},
                "virtual_sdcard": {"progress": 0.5}}}}
        if "extruder=target" in path:
            return {"result": {"status": {"extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}}
        return {"result": {}}


@pytest.fixture
def printers_on(fleet, monkeypatch):
    fake = FakeMoonraker({URL[GARAGE]: {"state": "printing", "filename": SHARED},
                          URL[WORKSHOP]: {"state": "printing", "filename": SHARED},
                          URL[OFFICE]: {"state": "standby", "filename": ""}})
    monkeypatch.setattr(print_stop.moonraker, "moonraker_json", fake)
    monkeypatch.setattr(print_stop, "BASE", URL[GARAGE])  # the default printer's configured URL
    return fake


def test_status_reads_each_printer_from_its_own_moonraker(printers_on):
    printers_on.states[URL[WORKSHOP]]["state"] = "paused"
    assert printer_control.for_printer().status()["state"] == "printing"
    assert printer_control.for_printer(GARAGE).status()["state"] == "printing"
    assert printer_control.for_printer(WORKSHOP).status()["state"] == "paused"
    assert printer_control.for_printer(OFFICE).status()["state"] == "standby"
    assert printers_on.posts == []


def test_cancel_on_one_ad5x_stops_only_that_ad5x(printers_on, tmp_path, monkeypatch):
    monkeypatch.setattr(klipper_report, "BOT_CANCEL", tmp_path / "bot_cancel.json")
    sent, text = printer_control.for_printer(WORKSHOP).cancel(SHARED, wait_s=1, poll_s=0.01)
    assert sent and "cancelled" in text
    assert printers_on.posts == [(URL[WORKSHOP], "/printer/print/cancel")]
    assert printers_on.states[URL[GARAGE]]["state"] == "printing"  # same model, same file, untouched


def test_each_printers_bot_cancel_stays_the_bots(printers_on, tmp_path, monkeypatch, as_listener):
    # A cancel the bot sent is never a screen cancel: a screen cancel force restarts the printer.
    # The default printer's cancel goes out unnamed (printer_control's call shape), then the
    # workshop's within the window; neither may turn the other's into a screen cancel.
    monkeypatch.setattr(klipper_report, "BOT_CANCEL", tmp_path / "bot_cancel.json")
    assert printer_control.for_printer().cancel(SHARED, wait_s=1, poll_s=0.01)[0]
    assert printer_control.for_printer(WORKSHOP).cancel(SHARED, wait_s=1, poll_s=0.01)[0]
    for pid in (GARAGE, WORKSHOP):
        as_listener(pid)
        assert klipper_report.cancelled_by_bot() is True, pid
    as_listener(OFFICE)  # cancelled at its own screen: the bot's cancels of the others are not its
    assert klipper_report.cancelled_by_bot() is False


def _held_after_first_read(path, first_read, second_read):
    """``path`` whose first read waits (up to 1 s) for a second reader before returning."""
    class HeldPath(type(path)):
        calls = 0

        def read_text(self, *args, **kwargs):
            try:
                return super().read_text(*args, **kwargs)
            finally:  # a missing file is a read too
                HeldPath.calls += 1
                if HeldPath.calls == 1:
                    first_read.set()
                    second_read.wait(1.0)  # unlocked, the second writer reads the same old file here
                else:
                    second_read.set()

    return HeldPath(path)


def test_two_printers_cancelled_at_once_both_keep_their_marker(fleet, tmp_path, monkeypatch, as_listener):
    # The garage and workshop cancels race on the shared marker: the garage's read is held until
    # the workshop's runs. Both times must survive, or one printer reads as a screen cancel.
    first_read, second_read = threading.Event(), threading.Event()
    monkeypatch.setattr(klipper_report, "BOT_CANCEL",
                        _held_after_first_read(tmp_path / "bot_cancel.json", first_read, second_read))
    garage = threading.Thread(target=klipper_report.mark_bot_cancel, kwargs={"printer_id": GARAGE})
    garage.start()
    assert first_read.wait(5)
    klipper_report.mark_bot_cancel(printer_id=WORKSHOP)
    garage.join(5)
    for pid in (GARAGE, WORKSHOP):  # a lost entry, or a marker torn by two writes, reads False
        as_listener(pid)
        assert klipper_report.cancelled_by_bot() is True, pid
    assert set(json.loads((tmp_path / "bot_cancel.json").read_text())["printers"]) == {GARAGE, WORKSHOP}


def test_control_locks_never_block_across_printers(fleet, tmp_path):
    locks = {pid: control_lock.control_lock(pid, state_dir=tmp_path)
             for pid in (GARAGE, WORKSHOP, OFFICE, SHED)}
    assert len({lock.path() for lock in locks.values()}) == 4
    assert control_lock.control_lock(None, state_dir=tmp_path).path() == locks[GARAGE].path()
    with locks[WORKSHOP]:
        assert locks[WORKSHOP].acquire(blocking=False) is False
        for pid in (GARAGE, OFFICE, SHED):
            assert locks[pid].acquire(blocking=False) is True
            locks[pid].release()


# ---------------------------------------------------------------- alerts and start cards

def test_abandoned_start_poll_leaves_another_printers_start_alone(fleet, as_listener, monkeypatch, tmp_path):
    # The garage AD5X is idle and cold while the workshop AD5X warms up for its own claimed
    # start. The garage listener must not call the workshop start abandoned, edit its start
    # card or drop its claim; its own claimed start is still reported.
    claims = tmp_path / "claims.json"
    monkeypatch.setattr(mel, "START_CLAIMS", claims)
    monkeypatch.setattr(launch_print_now, "START_CLAIMS", claims)
    theirs, mine = "Workshop_x_" + "cd" * 32 + ".gcode", "Garage_x_" + "ef" * 32 + ".gcode"
    claimed_at = time.time() - 300
    launch_print_now.claim_start_announcement(theirs, now=claimed_at, printer_id=WORKSHOP)
    launch_print_now.claim_start_announcement(mine, now=claimed_at, printer_id=GARAGE)
    as_listener(GARAGE)
    listener = mel.Listener()
    for name in (theirs, mine):  # both read cold on this printer for two minutes already
        listener.abandoned_watch.observe(name, "standby", 0.0, 0.0, now=time.time() - 120,
                                         claimed_at=claimed_at)
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})
    announced, leases = [], []
    monkeypatch.setattr(mel, "announce_start_abandoned", lambda filename: announced.append(filename) or True)
    monkeypatch.setattr(listener, "_release_abandoned_lease", lambda filename: leases.append(filename))
    _quiet(monkeypatch)
    asyncio.run(listener.poll_abandoned_starts())
    assert announced == [mine] and leases == [mine]
    assert start_claims.claimed_start_filenames(path=claims) == [theirs]
    assert start_claims.claim_printer(theirs, path=claims) == WORKSHOP


def _alert(kind, pid, message_id, channel_id, now):
    return pab.record(kind, SHARED, now=now, **pab.alert_fields(printer_id=pid),
                      message_id=message_id, channel_id=channel_id)


def _alert_owners(kind):
    return sorted(row.get("printer_id") for row in pab._load().values()
                  if isinstance(row, dict) and row.get("kind") == kind)


def test_runout_rearm_finds_this_printers_alert_not_the_newest(fleet, as_listener, monkeypatch):
    for name in ("_buttonless_standalone", "_telegram_standalone", "_matrix_standalone"):
        monkeypatch.setattr(mel, name, lambda: None)
    now = time.time()
    _alert("paused", GARAGE, "1", "111", now)
    _alert("paused", WORKSHOP, "2", "222", now + 1)  # the newer one, in the workshop's channel
    listener = mel.Listener()
    listener.filename = SHARED
    as_listener(GARAGE)
    assert listener._alert_message("paused") == ("111", "1")
    as_listener(WORKSHOP)
    assert listener._alert_message("paused") == ("222", "2")


def test_print_end_retires_only_this_printers_paused_prompt(fleet, as_listener, monkeypatch):
    monkeypatch.setattr(mel, "_buttonless_standalone", lambda: None)
    monkeypatch.setattr(mel, "_bot_token", lambda: "")  # no chat edit; the record is what is checked
    _quiet(monkeypatch)
    now = time.time()
    _alert("paused", GARAGE, "1", "111", now)
    _alert("paused", WORKSHOP, "2", "222", now)
    as_listener(GARAGE)
    listener = mel.Listener()
    listener.filename = SHARED
    asyncio.run(listener._retire_paused_prompt("complete"))
    assert _alert_owners("paused") == [WORKSHOP]  # the workshop's Resume/Cancel stay live


def test_screen_cancel_restart_retires_only_this_printers_alerts(fleet, as_listener, monkeypatch):
    monkeypatch.setattr(mel, "_buttonless_standalone", lambda: None)
    monkeypatch.setattr(mel, "_bot_token", lambda: "")
    monkeypatch.setattr(printer_control, "for_printer", lambda *a, **k: SimpleNamespace(
        force_reboot=lambda: (True, "Printer restarted.")))
    _quiet(monkeypatch)
    now = time.time()
    _alert("pause", GARAGE, "1", "111", now)
    _alert("pause", WORKSHOP, "2", "222", now)
    as_listener(GARAGE)
    ok, _msg = mel.screen_cancel_reboot(SHARED, status_reader=lambda: {"state": "cancelled", "klippy": "ready"},
                                        poster=lambda text: True)
    assert ok
    assert _alert_owners("pause") == [WORKSHOP]


def test_completion_names_the_printer_that_ran_a_shared_remote_name(fleet, as_listener, tmp_path):
    archive = tmp_path / "archive"
    for pid in (GARAGE, WORKSHOP):  # the garage job sorts first in the archive
        _jp, g = _cube_job(archive, pid)
    job = json.loads((archive / WORKSHOP / "JOB.json").read_text())
    remote = jobs_store.remote_name(g, gcode_artifact.file_sha256(g), job)
    no_context = tmp_path / "no_context.json"
    for pid, name in ((WORKSHOP, "Workshop AD5X"), (GARAGE, "Garage AD5X")):
        as_listener(pid)
        found, _plate = summary.find_job(remote, archive=archive, context_path=no_context)
        assert found["printer_id"] == pid
        text = summary.format_event("complete", remote, archive=archive, context_path=no_context, emit=False)
        assert text.splitlines()[-1] == f"Printer: {name}"
