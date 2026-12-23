"""#2230 P33: what a print finished, cost and used is booked once, on the printer that ran it.

An AD5X and a U1 start one model (one file name), and the service restarts while both print.
Real start records, announcer, print records, cost and spool ledger; simulated printers.
"""
import json
import time

import pytest

from print_handy import settings
from print_handy.core import print_stats
from print_handy.runtime import moonraker_discord_announcements as announcer
from print_handy.runtime import multislot_usage, print_records, stop_capture
from print_handy.webui import status
from tests.two_printers_2230 import AD5X, NAME, PAIRS, U1, listener_process, make_job, start, two as two

both_ways = pytest.mark.parametrize("hit, other", PAIRS, ids=["ad5x", "u1"])


def _print(two, pid, **changes):
    """Start one approved print and let the printer log it in its own history."""
    ok, detail = start(two.fleet, two.disk, {**make_job(two.archive, pid, **changes)})
    assert ok, detail
    name = two.fleet.starts[-1][1]
    two.fleet.begin(pid, name, at=time.time() - 1)
    return name


def _listen(two, pid, capsys):
    """One pass of this printer's announcer, in a new process each time; what it would post."""
    with listener_process(two, pid):
        announcer.main()
        said = capsys.readouterr().out
        state = announcer.load_state()
        announcer.clear_pending_completion_message(state)  # delivered
        announcer.save_state(state)
    return said


def _records(pid=None):
    rows = [json.loads(path.read_text()) for path in sorted(print_records.PRINTS_DIR.glob("*.json"))]
    return [row for row in rows if pid is None or row.get("printer_id") == pid]


def test_two_prints_of_one_file_are_booked_once_each_on_their_own_printer(two, capsys):
    two.data["cost_printers"] = {AD5X: {"watts": 100}, U1: {"watts": 300}}
    for pid in (AD5X, U1):
        _print(two, pid)
        _listen(two, pid, capsys)
    two.disk.restart()
    two.fleet.end(AD5X, at=time.time(), mm=1000.0, seconds=3600.0)
    two.fleet.end(U1, at=time.time(), mm=3000.0, seconds=7200.0)
    posts = {pid: _listen(two, pid, capsys) for pid in (AD5X, U1)}
    for pid, other in PAIRS:
        assert f"Printer: {NAME[pid]}" in posts[pid] and NAME[other] not in posts[pid]
    for pid in (AD5X, U1, AD5X, U1):  # later passes, each a new process
        assert _listen(two, pid, capsys) == ""

    assert len(_records()) == 2
    ad5x, = _records(AD5X)
    u1, = _records(U1)
    assert (ad5x["printer"], u1["printer"]) == (NAME[AD5X], NAME[U1])
    assert {row["status"] for row in (ad5x, u1)} == {"completed"}
    assert (ad5x["filament_used_mm"], u1["filament_used_mm"]) == (1000.0, 3000.0)
    assert (ad5x["print_duration_seconds"], u1["print_duration_seconds"]) == (3600.0, 7200.0)
    assert ad5x["print_number"] != u1["print_number"]
    # Each at its own printer's rate: the U1 draws three times the power for twice as long.
    assert ad5x["cost"]["provenance"]["printer_profile"] == AD5X
    assert u1["cost"]["provenance"]["printer_profile"] == U1

    rows, _skipped = print_stats.load_records(print_records.PRINTS_DIR.parent)
    counted = {row["printer"]: row["prints"] for row in print_stats.aggregate(rows)["printers"]}
    assert counted == {NAME[AD5X]: 1, NAME[U1]: 1}


@both_ways
def test_a_cancel_and_its_retry_are_counted_on_that_printer_alone(two, hit, other, capsys):
    for pid in (hit, other):
        _print(two, pid)
        _listen(two, pid, capsys)
    two.fleet.end(hit, "cancelled", at=time.time(), mm=200.0, seconds=60.0)
    two.disk.restart()
    for pid in (hit, other, hit):
        _listen(two, pid, capsys)
    assert [row["status"] for row in _records(hit)] == ["cancelled"]
    assert [row["status"] for row in _records(other)] == ["printing"]

    _print(two, hit, name="retry")
    _listen(two, hit, capsys)
    two.fleet.end(hit, at=time.time())
    two.fleet.end(other, at=time.time())
    for pid in (hit, other, hit, other):
        _listen(two, pid, capsys)
    assert sorted(row["status"] for row in _records(hit)) == ["cancelled", "completed"]
    assert [row["status"] for row in _records(other)] == ["completed"]
    assert len({row["print_number"] for row in _records()}) == 3
    entry = settings.by_id(other, two.data)
    assert status.last_job(two.data, entry, settings.view_for(other, two.data))["status"] == "completed"


@both_ways
def test_a_print_started_at_the_printer_is_booked_on_that_printer(two, hit, other, capsys):
    """No start record names it, and both printers can run a file of this name."""
    began = time.time() - 5
    for pid in (hit, other):
        two.fleet.begin(pid, "vase.gcode", at=began)
        _listen(two, pid, capsys)
    for pid in (hit, other):
        assert [row["printer_id"] for row in _records()] == ([] if pid == hit else [hit])
        two.fleet.end(pid, at=time.time())
        _listen(two, pid, capsys)
    for pid in (hit, other):  # even when both started in the same second
        record, = _records(pid)
        assert (record["printer"], record["status"]) == (NAME[pid], "completed")


@both_ways
def test_a_stop_reason_is_filed_on_the_stopped_printers_record(two, hit, other, capsys):
    for pid in (hit, other):
        name = _print(two, pid)
    with listener_process(two, hit):
        stop_capture.capture(name, "error", fetch=lambda path, *_args: {"result": {
            "state": "shutdown", "state_message": "MCU 'mcu' shutdown: Timer too close"}})
    assert "Timer too close" in _records(hit)[0]["stop_reason"]
    assert "stop_reason" not in _records(other)[0]


@pytest.mark.parametrize("older, prints", [
    ({}, 2), ({"printer": "Klipper 3D Printer"}, 2), ({"print_number": 7}, 2),
    ({"print_number": 8}, 1), ({"printer": NAME[U1]}, 1)])
def test_an_older_record_joins_a_named_one_only_when_something_proves_one_print(two, older, prints):
    """The file and the start second alone can be two printers' prints."""
    shared = {"record_id": "abcd1234", "gcode_file": "vase.gcode", "job_key": "vase.gcode",
              "started_at": "2026-12-01T10:00:00Z"}
    folder = print_records.PRINTS_DIR
    folder.mkdir(parents=True)
    (folder / "a.json").write_text(json.dumps({**shared, "status": "printing", **older}))
    (folder / "b.json").write_text(json.dumps({**shared, "status": "completed", "print_number": 8, "printer_id": U1,
                                               "printer": NAME[U1], "completed_at": "2026-12-01T11:00:00Z"}))
    assert len(print_stats.load_records(folder.parent)[0]) == prints


@pytest.mark.parametrize("job_kept", [True, False], ids=["job-kept", "job-gone"])
@both_ways
def test_a_start_recorded_before_records_named_printers_is_finished_only_by_its_own(
        two, hit, other, job_kept, capsys):
    """An upgrade lands mid-print; the other printer finishes a file of the same name."""
    name = _print(two, hit)
    path, = print_records.PRINTS_DIR.glob("*.json")
    old = json.loads(path.read_text())
    del old["printer_id"], old["printer"]
    path.write_text(json.dumps(old))
    (two.state / "context.json").unlink()
    if not job_kept:
        (two.archive / f"job-{hit}" / "JOB.json").unlink()
    two.fleet.begin(other, name, at=time.time() - 1)
    for pid in (other, hit):
        _listen(two, pid, capsys)
        two.fleet.end(pid, at=time.time())
        _listen(two, pid, capsys)
        if pid == other:
            assert json.loads(path.read_text()) == old  # still the first printer's running print
    assert [row["status"] for row in _records(other)] == ["completed"]
    finished, = _records(hit)
    assert finished["status"] == "completed"
    assert (finished["print_number"] == old["print_number"]) is job_kept


def test_records_of_a_one_printer_install_are_unchanged(two):
    two.data["printers"] = two.data["printers"][:1]
    _print(two, AD5X)
    record, = _records()
    assert "printer_id" not in record and record["printer"] == "Klipper 3D Printer"


# ---------------------------------------------------------------- spool usage

PLAN = {"tool_to_physical_slot": {"0": 1, "1": 2}, "started_at": "2026-12-01T10:00:00Z", "job_key": "two.gcode",
        "slicer_settings": {"filament_used_g_list": [5.0, 7.0],
                            "mapped_materials": {"0": {"spoolman_id": 11}, "1": {"spoolman_id": 12}}}}


def _charge(two, pid, charged, job_id="000001"):
    def request(method, path, *_args, **kwargs):
        if method != "GET":
            charged.append((pid, path))
        return {"id": int(path.split("/")[4]), "used_weight": 0.0}
    with listener_process(two, pid):
        return multislot_usage.charge_finished_print({**PLAN, "printer_id": pid}, "complete", request=request,
                                                     job_id=job_id)


@both_ways
def test_each_printers_usage_is_charged_once_across_restarts(two, hit, other):
    charged = []
    for pid in (hit, hit, other, hit, other):
        assert _charge(two, pid, charged)["status"] == "charged"
        two.disk.restart()
    assert len(charged) == 4 and len(set(charged)) == 4  # two slots on each printer, once


@both_ways
def test_a_print_confirmed_by_hand_on_one_printer_does_not_cancel_the_others_charge(two, hit, other):
    """Both Moonrakers count jobs from 000001, so the id alone does not say which print it was."""
    multislot_usage.claim_external_print("000001", printer_id=other, identity="by-hand")
    charged = []
    assert _charge(two, hit, charged)["status"] == "charged" and len(charged) == 2
    assert _charge(two, other, charged)["status"] == "skipped" and len(charged) == 2
