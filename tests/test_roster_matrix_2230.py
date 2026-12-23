"""P30 (#2230 section 7): every roster shape keeps its printers apart.

U1 alone, AD5X alone, one of each in both orders, two of a model, three and four mixed. Every printer
in a roster has the same display name and prints a file of the same name, so only the id can tell them
apart. Offline: the printers' Moonraker is simulated below urllib or the upload command.
"""
import asyncio
import json
import urllib.request
from types import SimpleNamespace
from unittest import mock

import pytest

from print_handy import printers, settings
from print_handy.bot import routing
from print_handy.bot.handlers import common
from print_handy.core import launch_state, model_job, printer_state
from print_handy.gcode import artifact as gcode_artifact
from print_handy.jobs import common as jobs_common
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import spool_sync
from print_handy.webui import controls, status
from tests import roster_2230 as rosters
from tests.test_per_printer_state import _MR, _make_job, _spool_client, moonraker as moonraker

LOAD_RECORD = printer_state.load  # the moonraker fixture replaces it; these tests want the real records


@pytest.fixture(params=list(rosters.ROSTERS.values()), ids=list(rosters.ROSTERS))
def roster(request, tmp_path, monkeypatch):
    """One roster shape installed as this process's settings, each printer with its seeded record."""
    kinds = request.param
    data = rosters.install(monkeypatch, tmp_path, rosters.entries(kinds))
    for pid in rosters.ids(kinds):
        assert printer_state.seed_hardware_record(pid) is True
    return SimpleNamespace(data=data, kinds=kinds, ids=rosters.ids(kinds))


def test_each_printer_reads_its_own_model_address_and_record(roster):
    paths = set()
    for pid, kind in zip(roster.ids, roster.kinds, strict=True):
        view = settings.view_for(pid)
        assert view["printer"]["model"] == rosters.MODELS[kind]
        assert view["services"]["moonraker_url"] == rosters.url(pid)
        assert printer_state.load(pid)["moonraker_url"] == rosters.url(pid)
        assert printers.get(rosters.MODELS[kind], view).display_name == rosters.NAME
        paths |= {printer_state.state_path(pid), launch_state.db_path(pid)}
        printer_state.update(lambda state, own=pid: state.__setitem__("marker", own), pid)
    assert len(paths) == 2 * len(roster.ids)
    assert [printer_state.load(pid)["marker"] for pid in roster.ids] == roster.ids


def test_the_same_file_uploads_starts_and_is_approved_on_its_own_printer(roster, moonraker):
    jobs = {}
    for pid, kind in zip(roster.ids, roster.kinds, strict=True):
        path, gcode, job = _make_job(moonraker, pid, pid)
        job.update(title="Cube", printer_model=rosters.MODELS[kind])
        path.write_text(json.dumps(job))
        jobs[pid] = (path, gcode)
    remotes = set()
    run, mr = model_job.subprocess.run, jobs_common._mr
    with mock.patch.object(model_job.printer_state, "load", LOAD_RECORD):
        for pid, (path, _gcode) in jobs.items():
            runs, calls = len(run.call_args_list), len(mr.call_args_list)
            assert launch_print_now.print_now(path)["started"] is True
            uploads = [call for call in run.call_args_list[runs:]
                       if len(call.args[0]) >= 2 and call.args[0][1] == "upload"]
            assert {call.kwargs["env"]["MOONRAKER_URL"] for call in uploads} == {rosters.url(pid)}
            assert {call.args[0]["moonraker_url"] for call in mr.call_args_list[calls:]} == {rosters.url(pid)}
            remotes |= {call.args[0][3] for call in uploads}
    assert len(remotes) == 1  # one remote name on every printer
    for pid, (path, gcode) in jobs.items():
        for other in roster.ids:
            with launch_state.transaction(other) as con:
                used = launch_state.consumed(con, str(path.resolve()), gcode_artifact.file_sha256(gcode))
            assert len(used) == (other == pid)


def test_a_held_start_blocks_only_its_own_printer(roster):
    held = launch_state.acquire(roster.ids[0], remote=rosters.FILENAME)
    try:
        for pid in roster.ids[1:]:
            launch_state.acquire(pid, remote=rosters.FILENAME).release()
        with pytest.raises(SystemExit, match="another launch on this printer"):
            launch_state.acquire(roster.ids[0], remote=rosters.FILENAME)
        assert [row["printer"] for row in launch_state.pending()] == [roster.ids[0]]
    finally:
        held.release()


def test_a_spool_is_loaded_on_one_printer_at_a_time(roster):
    owner = roster.ids[-1]
    spool_sync.bind_slot(1, 7, client=_spool_client, mr=_MR, printer_id=owner, push_screen_update=False)
    for pid in roster.ids[:-1]:
        with pytest.raises(spool_sync.SpoolError, match=f"already loaded on {owner}"):
            spool_sync.bind_slot(1, 7, client=_spool_client, mr=_MR, printer_id=pid, push_screen_update=False)
        assert not printer_state.load(pid)["filament_slots"]
    assert printer_state.load(owner)["filament_slots"]["1"]["spoolman_id"] == 7


def test_status_and_controls_reach_one_printer(roster, monkeypatch):
    fleet = rosters.Fleet(roster.ids)
    monkeypatch.setattr(urllib.request, "urlopen", fleet)
    for index, pid in enumerate(roster.ids, 1):
        code, body = status.printer_status(roster.data, pid)
        assert code == 200 and body["status"]["filename"] == rosters.FILENAME
        assert body["status"]["progress"] == pytest.approx(index / 10)
    target = roster.ids[-1]
    code, body = controls.control(roster.data, target, "cancel", {"confirm": True})
    assert code == 200, body
    assert fleet.commands == [(rosters.host(target), "/printer/print/cancel")]
    assert [fleet.state[rosters.host(pid)] for pid in roster.ids] == \
        ["printing"] * (len(roster.ids) - 1) + ["cancelled"]


def test_an_offline_printer_leaves_the_others_reporting(roster, monkeypatch):
    fleet = rosters.Fleet(roster.ids)
    fleet.offline.add(rosters.host(roster.ids[0]))
    monkeypatch.setattr(urllib.request, "urlopen", fleet)
    states = [status.printer_status(roster.data, pid)[1]["status"]["state"] for pid in roster.ids]
    assert states == ["unavailable"] + ["printing"] * (len(roster.ids) - 1)
    code, body = controls.control(roster.data, roster.ids[0], "cancel", {"confirm": True})
    assert code == 502 and "Nothing sent" in body["reason"]
    assert fleet.commands == []


def test_one_shared_channel_never_decides_between_printers(roster):
    claims = routing.channel_claims(roster.data, "discord")
    assert claims == {"100": roster.ids}
    decided = routing.printer_for_chat(roster.data, "discord", "100")
    assert decided == (roster.ids[0] if len(roster.ids) == 1 else None)


def test_the_printer_question_tells_same_named_printers_apart(roster, monkeypatch):
    asked = {}

    async def confirm(_adapter, _source, _metadata, _kind, _question, choices, **_kwargs):
        asked["choices"] = choices
        return choices[-1]
    monkeypatch.setattr(common, "_confirm", confirm)
    monkeypatch.setattr(common, "_live_key_for", lambda *_a, **_k: "key")
    chosen = asyncio.run(common._ask_which_printer(None, None, None, roster.ids))
    assert chosen == roster.ids[-1]
    assert len(set(asked["choices"])) == len(roster.ids)
    if len(roster.ids) > 1:
        assert asked["choices"] == [f"{rosters.NAME} ({pid})" for pid in roster.ids]


def test_a_dedicated_channel_belongs_to_one_printer(tmp_path, monkeypatch):
    for kinds in rosters.ROSTERS.values():
        entries = [{**entry, "chat_id": str(200 + index)} for index, entry in enumerate(rosters.entries(kinds))]
        data = rosters.install(monkeypatch, tmp_path, entries)
        for index, pid in enumerate(rosters.ids(kinds)):
            assert routing.printer_for_chat(data, "discord", str(200 + index)) == pid
            assert routing.chat_for_printer(data, "discord", pid) == str(200 + index)


def test_the_last_print_of_a_same_named_printer_is_not_shown_as_this_ones(roster, monkeypatch):
    from print_handy.webui import data as data_page
    records = [{"printer": rosters.NAME, "printer_id": roster.ids[-1], "status": "completed", "title": "Cube",
                "completed_at": "2026-12-20T10:00:00+00:00"},
               {"printer": rosters.NAME, "status": "completed", "title": "Unsigned",
                "completed_at": "2026-12-21T10:00:00+00:00"}]
    monkeypatch.setattr(data_page, "_load", lambda *_a, **_k: (records, 0))
    last = {entry["id"]: status.last_job(roster.data, entry, settings.view_for(entry["id"]))
            for entry in roster.data["printers"]}
    if len(roster.ids) == 1:  # the only printer with that name: a record without an id is its own
        assert last[roster.ids[0]]["title"] == "Unsigned"
        return
    assert last.pop(roster.ids[-1])["title"] == "Cube"
    assert set(last.values()) == {None}
