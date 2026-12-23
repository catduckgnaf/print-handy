"""#2230 section 7: a distribution over three printers recovers without losing or repeating a plate.

The plan, the claims and the prepared jobs on disk are the only state between two commands, so
every step here also stands for a restart. The threads run the real commands against the real plan
and claim locks and are ordered by events, never by time. No printer is contacted.
"""
import functools
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from print_handy.runtime import distribution_prepare, distribution_start, plan_distribution, print_next, print_records
from tests.runtime import test_distribution_prepare_2037 as prepare_tests
from tests.runtime import test_distribution_reassign_2037 as reassign_tests
from tests.runtime import test_distribution_start_2037 as start_tests
from tests.runtime.test_distribution_manifest_2230 import ALL, _change, _ended, _part, _refused
from tests.runtime.test_distribution_prepare_2037 import ASSIGNED, PLAN_ID, _assigned, _plan, _run
from tests.runtime.test_distribution_reassign_2037 import _move
from tests.runtime.test_distribution_start_2037 import _prepared, _sha, _start

world = prepare_tests.world
printer = start_tests.printer
down = reassign_tests.down
WAIT = 30


def _claim(printer, plate, sha):
    return print_next.claim_path({"plan_id": PLAN_ID, "part_id": plate, "copy": 1, "gcode_sha256": sha}, printer.claims)


def _go(monkeypatch, capsys, plate):
    code, out = _start(monkeypatch, capsys, plate, _sha(plate))
    assert code is None, (code, out)


def test_one_finished_one_canceled_and_one_unknown_plate_recover_to_completion_without_a_repeat(
        world, printer, down, monkeypatch, capsys, tmp_path):
    _prepared(world, monkeypatch, capsys, *ALL)
    _go(monkeypatch, capsys, "plate1")
    _go(monkeypatch, capsys, "plate2")
    # print-now hands plate 3 over and then never answers: a real timeout after the submission.
    hung = tmp_path / "hung-print-now"
    log = tmp_path / "hung-calls"
    hung.write_text(f'#!/bin/sh\necho "$2" >> "{log}"\nexec tail -f /dev/null\n')
    hung.chmod(0o755)
    answering = print_next.start
    monkeypatch.setattr(print_next, "start", functools.partial(answering, model_job=hung, timeout=3))
    code, out = _start(monkeypatch, capsys, "plate3", _sha("plate3"))
    assert code == 1 and "print-now timed out" in json.loads(out)["detail"]
    monkeypatch.setattr(print_next, "start", answering)
    assert log.read_text().splitlines() == [_assigned()["plate3"]["artifact"]["gcode"]]
    first = _assigned()
    _ended("plate1")
    _ended("plate2", success=False, printer_id="u1-a")
    down["u1-a"] = "offline"

    # Neither the finished nor the unknown plate can be started or moved; --prepare leaves both alone.
    for plate, words in (("plate1", "already complete"), ("plate3", "already sent to start")):
        assert words in _refused(monkeypatch, capsys, "--start", plate, "--bed-clear-sha256", _sha(plate))
        assert words in _refused(monkeypatch, capsys, "--reassign", plate)
    assert _move(monkeypatch, capsys, "plate2")[0] is None
    world.slices.clear()
    out = json.loads(_run(monkeypatch, capsys, "--prepare", "--json"))
    assert out["prepared"] == ["plate2"] and "plate3" in out["started"]
    after = _assigned()
    for plate in ("plate1", "plate3"):  # the receipts of the plates that did not move
        assert after[plate]["start"] == first[plate]["start"]
        assert after[plate]["artifact"]["gcode_sha256"] == first[plate]["artifact"]["gcode_sha256"]
    # The old confirmation belongs to the plate's old printer.
    assert "bed-clear confirmation does not name" in _refused(
        monkeypatch, capsys, "--start", "plate2", "--bed-clear-sha256", first["plate2"]["artifact"]["gcode_sha256"])
    # The unknown start waits for the operator's answer, and only then can its plate start again.
    _run(monkeypatch, capsys, "--settle", "plate3", "--not-started")
    for plate in ("plate2", "plate3"):
        _go(monkeypatch, capsys, plate)
        _ended(plate)
    assert print_records.plan_is_complete(PLAN_ID)
    assert "Copies finished: 3 of 3." in _run(monkeypatch, capsys, "--recorded")
    assert len(printer.sent()) == 4  # plate 1 once, plate 2 on both printers, plate 3 once more
    for args in (("--prepare",), ("--record",)):
        try:
            _run(monkeypatch, capsys, *args)
        except SystemExit:
            capsys.readouterr()
    for plate in ("plate1", "plate2", "plate3"):
        assert _start(monkeypatch, capsys, plate, _sha(plate))[0] is not None
        with pytest.raises(print_next.NextPlateError):
            print_next.resolve_next(_plan(), world.tmp / "archive", plate)
    assert len(printer.sent()) == 4


@pytest.mark.parametrize("retried_first", [False, True])
@pytest.mark.parametrize("step", ["--reassign", "--record"])
def test_a_failed_plate_from_its_own_printer_can_start_on_another(world, printer, down, monkeypatch, capsys,
                                                                 retried_first, step):
    # Regression: the failed start's claim read as a next-plate start once the plate had a new
    # assignment, so the plate could not be started on any printer and the project could not finish.
    _prepared(world, monkeypatch, capsys, *ALL)
    _go(monkeypatch, capsys, "plate1")
    claim = _claim(printer, "plate1", _sha("plate1"))
    _ended("plate1", success=False, printer_id="ad5x-a")
    if retried_first:  # the same printer refuses the used claim, and the plate can still be moved
        _run(monkeypatch, capsys, "--prepare")
        code, out = _start(monkeypatch, capsys, "plate1", _sha("plate1"))
        assert code == 1 and "already started from a button" in json.loads(out)["detail"]
    assert claim.is_file()
    down["ad5x-a"] = "offline"
    _run(monkeypatch, capsys, *((step, "plate1") if step == "--reassign" else (step,)))
    assert _assigned()["plate1"]["printer_id"] != "ad5x-a"
    _run(monkeypatch, capsys, "--prepare")
    _go(monkeypatch, capsys, "plate1")
    assert printer.checked[-1] == _assigned()["plate1"]["printer_id"]
    _ended("plate1")
    assert _part(_plan(), "plate1")["status"] == "completed" and len(printer.sent()) == 2


def test_a_plate_restarted_from_a_next_plate_button_after_its_failure_is_not_moved(
        world, printer, monkeypatch, capsys):
    # Regression: the newer claim names the same G-code, so it was taken for the failed start's own.
    _prepared(world, monkeypatch, capsys, *ALL)
    _go(monkeypatch, capsys, "plate1")
    _ended("plate1", success=False, printer_id="ad5x-a")
    _run(monkeypatch, capsys, "--prepare")
    claim = _claim(printer, "plate1", _sha("plate1"))
    claim.unlink()  # what the refusal tells the operator to do for one new try
    target = print_next.resolve_next(_plan(), world.tmp / "archive", "plate1")
    assert print_next._take_claim(claim, target) is None
    # Both claims can carry the same whole second: the start's id tells them apart, not the time.
    failed = _assigned()["plate1"]["failed_start"]
    claim.write_text(json.dumps({**json.loads(claim.read_text()), "claimed_at": failed["outcome_at"]}))
    assert "already started from a next-plate button" in _refused(monkeypatch, capsys, "--reassign", "plate1")
    assert "already started from a next-plate button" in _refused(
        monkeypatch, capsys, "--start", "plate1", "--bed-clear-sha256", _sha("plate1"))
    assert claim.is_file() and len(printer.sent()) == 1


def test_a_start_cut_off_before_its_outcome_whose_print_failed_can_move(world, printer, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, *ALL)
    _go(monkeypatch, capsys, "plate1")

    def cut_off(plan):  # what a crash between print-now and the outcome leaves on the plan
        row = _part(plan, "plate1")[ASSIGNED]
        row["state"] = "starting"
        for key in ("outcome", "outcome_at", "detail"):
            row["start"].pop(key)

    _change(cut_off)
    _ended("plate1", success=False, printer_id="ad5x-a")
    assert _move(monkeypatch, capsys, "plate1")[0] is None
    _run(monkeypatch, capsys, "--prepare")
    _go(monkeypatch, capsys, "plate1")


def test_a_late_failure_does_not_reopen_a_finished_plate_or_block_the_rest(world, printer, monkeypatch, capsys):
    # Regression: the finished plate turned to print_failed, and no other plate could be prepared or moved.
    _prepared(world, monkeypatch, capsys, *ALL)
    _go(monkeypatch, capsys, "plate2")
    _ended("plate2")
    done = _part(_plan(), "plate2")
    _ended("plate2", success=False, printer_id="u1-a")
    assert _part(_plan(), "plate2") == done
    assert _move(monkeypatch, capsys, "plate3")[0] is None
    assert json.loads(_run(monkeypatch, capsys, "--prepare", "--json"))["prepared"] == ["plate3"]


def test_a_print_that_ended_in_an_unknown_state_is_not_free_to_start_elsewhere(world, printer, monkeypatch, capsys):
    # Regression: an unknown end was recorded as a failed print, which frees the plate for a new start.
    _prepared(world, monkeypatch, capsys, *ALL)
    _go(monkeypatch, capsys, "plate2")
    _ended("plate2", success=None, printer_id="u1-a")
    assert _assigned()["plate2"]["state"] == "started"
    assert "never moved" in _refused(monkeypatch, capsys, "--reassign", "plate2")
    _run(monkeypatch, capsys, "--settle", "plate2", "--failed")
    assert _move(monkeypatch, capsys, "plate2")[0] is None


def _identical_move(world, monkeypatch, capsys, down):
    """Move plate 3 from U1 B to AD5X A, where its slice comes out byte for byte the same."""
    before = _sha("plate3")
    down["u1-b"] = "offline"
    plan_distribution.reassign(PLAN_ID, "plate3")
    distribution_prepare.prepare(PLAN_ID)
    assert _assigned()["plate3"]["printer_id"] == "ad5x-a" and _sha("plate3") == before
    return before


def test_a_named_bed_does_not_follow_a_plate_to_a_printer_with_identical_g_code(
        world, printer, down, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, *ALL)
    assert "--bed-clear-printer u1-b" in _run(monkeypatch, capsys, "--recorded")
    sha = _identical_move(world, monkeypatch, capsys, down)
    assert "confirmed clear on U1 B, but plate3 is prepared for AD5X A" in _refused(
        monkeypatch, capsys, "--start", "plate3", "--bed-clear-sha256", sha, "--bed-clear-printer", "u1-b")
    assert printer.sent() == []
    _run(monkeypatch, capsys, "--start", "plate3", "--bed-clear-sha256", sha, "--bed-clear-printer", "ad5x-a")
    assert printer.sent()[-1][-1] == "ad5x-a"


def _hold_first_check(monkeypatch):
    """Pause the first start after it checked its plate and before it takes the plan lock."""
    real, checked, go_on, first = distribution_start._startable, threading.Event(), threading.Event(), []

    def startable(*args):
        found = real(*args)
        if not first:
            first.append(True)
            checked.set()
            assert go_on.wait(WAIT)
        return found

    monkeypatch.setattr(distribution_start, "_startable", startable)
    return checked, go_on


@pytest.mark.parametrize("identical", [True, False])
def test_a_plate_moved_while_its_start_is_approved_is_not_started(world, printer, down, monkeypatch, capsys,
                                                                 identical):
    # Regression (identical G-code): the start went to the printer the plate had left, while the
    # plan recorded it as started on the new one.
    _prepared(world, monkeypatch, capsys, *ALL)
    sha = _sha("plate3")
    checked, go_on = _hold_first_check(monkeypatch)
    with ThreadPoolExecutor(1) as pool:
        start = pool.submit(distribution_start.start, PLAN_ID, "plate3", sha)
        try:
            assert checked.wait(WAIT)
            if identical:
                _identical_move(world, monkeypatch, capsys, down)
            else:
                plan_distribution.reassign(PLAN_ID, "plate3")
        finally:
            go_on.set()
        with pytest.raises(plan_distribution.DistributionError,
                           match="confirmed clear on U1 B" if identical else "not prepared"):
            start.result(WAIT)
    row = _assigned()["plate3"]
    assert printer.sent() == [] and row["approval"] != "approved" and "start" not in row
    assert not list(printer.claims.glob("*.json"))


def test_a_plate_started_while_a_move_reads_the_printers_is_not_moved(world, printer, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, *ALL)
    reading, started = threading.Event(), threading.Event()

    def read(printer_id):
        reading.set()
        assert started.wait(WAIT)
        return {"ready": True, "problems": [], "busy": False}

    with ThreadPoolExecutor(1) as pool:
        move = pool.submit(plan_distribution.reassign, PLAN_ID, "plate3", read=read)
        try:
            assert reading.wait(WAIT)
            _go(monkeypatch, capsys, "plate3")
        finally:
            started.set()
        with pytest.raises(plan_distribution.DistributionError, match="never moved"):
            move.result(WAIT)
    assert (_assigned()["plate3"]["printer_id"], _assigned()["plate3"]["state"]) == ("u1-b", "started")
    assert len(printer.sent()) == 1


def test_two_moves_at_once_take_effect_one_after_the_other(world, printer, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, *ALL)
    before = _plan()
    both_read = threading.Barrier(2, timeout=WAIT)

    def move(plate):
        seen = []

        def read(printer_id):
            if not seen:
                seen.append(printer_id)
                both_read.wait()
            return {"ready": True, "problems": [], "busy": False}

        try:
            return plan_distribution.reassign(PLAN_ID, plate, read=read) and None
        except plan_distribution.DistributionError as exc:
            return str(exc)

    with ThreadPoolExecutor(2) as pool:
        outcomes = dict(zip(("plate2", "plate3"), pool.map(move, ("plate2", "plate3")), strict=True))
    lost = [plate for plate, words in outcomes.items() if words]
    assert len(lost) == 1 and "nothing was moved" in outcomes[lost[0]]
    after = _plan()
    kept, old = _part(after, lost[0])[ASSIGNED], _part(before, lost[0])[ASSIGNED]
    assert (kept["printer_id"], kept["state"]) == (old["printer_id"], "prepared")
    assert kept["artifact"]["gcode_sha256"] == old["artifact"]["gcode_sha256"]
    assert after["distribution"]["manifest"] == before["distribution"]["manifest"]
    assert _move(monkeypatch, capsys, lost[0])[0] is None


def test_two_starts_of_one_plate_at_once_reach_print_now_once(world, printer, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, *ALL)
    sha, both_checked, seen = _sha("plate2"), threading.Barrier(2, timeout=WAIT), threading.local()
    real = distribution_start._startable

    def startable(*args):
        found = real(*args)
        if not getattr(seen, "once", False):
            seen.once = True
            both_checked.wait()
        return found

    monkeypatch.setattr(distribution_start, "_startable", startable)

    def start(_n):
        try:
            return distribution_start.start(PLAN_ID, "plate2", sha)[0]
        except plan_distribution.DistributionError as exc:
            return str(exc)

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(start, range(2)))
    assert outcomes.count(True) == 1 and len(printer.sent()) == 1, outcomes
    assert "already sent to start" in next(o for o in outcomes if o is not True)
    assert _assigned()["plate2"]["state"] == "started"


def test_a_failed_copy_moved_to_another_printer_keeps_the_copies_already_finished(
        world, printer, monkeypatch, capsys):
    world.roster(*ALL)
    prepare_tests._sliced_split(world, "ad5x-a")
    _change(lambda plan: _part(plan, "plate2").update(quantity=2))
    _run(monkeypatch, capsys, "--record")
    _run(monkeypatch, capsys, "--prepare")
    _go(monkeypatch, capsys, "plate2")
    _ended("plate2", started_at="2026-12-23T10:00:00Z")
    _go(monkeypatch, capsys, "plate2")
    _ended("plate2", success=False, printer_id="u1-a")
    assert _move(monkeypatch, capsys, "plate2")[0] is None
    _run(monkeypatch, capsys, "--prepare")
    part = _part(_plan(), "plate2")
    assert part["completed_quantity"] == 1 and part[ASSIGNED]["approval"] == "fresh_required"
    _go(monkeypatch, capsys, "plate2")
    assert Path(printer.sent()[-1][1]) == Path(_assigned()["plate2"]["artifact"]["gcode"])
    _ended("plate2", started_at="2026-12-23T14:00:00Z")
    part = _part(_plan(), "plate2")
    assert (part["completed_quantity"], part["status"]) == (2, "completed") and len(printer.sent()) == 3
