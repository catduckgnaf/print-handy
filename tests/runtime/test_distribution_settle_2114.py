"""#2114: operators reconcile uncertain distributed starts through the CLI only.

No test contacts a printer. The preparation suite supplies a realistic recorded
split and printer roster; print-now is a test stand-in.
"""
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from print_handy.jobs import cli as jobs_cli
from print_handy.runtime import (distribution_settle, distribution_start, plan_distribution, print_next,
                                 print_records)
from tests.runtime import test_distribution_prepare_2037 as prepare_tests
from tests.runtime import test_distribution_reassign_2037 as reassign_tests
from tests.runtime import test_distribution_start_2037 as start_tests
from tests.runtime.test_distribution_prepare_2037 import ASSIGNED, PLAN_ID, _assigned, _plan, _run
from tests.runtime.test_distribution_start_2037 import _prepared, _sha, _start

world = prepare_tests.world
printer = start_tests.printer
down = reassign_tests.down


def _uncertain(world, printer, monkeypatch, capsys, plate="plate2"):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    printer.says("UNCERTAIN: print-now timed out. Check the printer.", code=1)
    code, _out = _start(monkeypatch, capsys, plate, _sha(plate))
    assert code == 1 and _assigned()[plate]["state"] == "start_uncertain"
    row = _assigned()[plate]
    art = row["artifact"]
    claim = print_next.claim_path({"plan_id": PLAN_ID, "part_id": plate, "copy": 1,
                                   "gcode_sha256": art["gcode_sha256"]}, printer.claims)
    assert claim.is_file()
    return claim


def test_settle_without_answer_reports_current_facts_and_changes_nothing(world, printer, monkeypatch, capsys):
    claim = _uncertain(world, printer, monkeypatch, capsys)
    before = _plan()
    sent = printer.sent()
    out = json.loads(_run(monkeypatch, capsys, "--settle", "plate2", "--json"))
    assert out["state"] == "start_uncertain" and out["printer_id"] == "u1-a"
    assert out["print_now_output"] == "UNCERTAIN: print-now timed out. Check the printer."
    assert _plan() == before and claim.is_file() and printer.sent() == sent
    assert "Reconcile with --settle <plate> after checking the printer" in _run(monkeypatch, capsys, "--recorded")
    pending = _plan()
    part = next(row for row in pending["parts"] if row["id"] == "plate2")
    part[ASSIGNED]["state"] = "starting"
    part[ASSIGNED]["start"].pop("detail", None)
    path = print_records.PLANS_DIR / f"{PLAN_ID}.json"
    path.write_text(json.dumps(pending))
    out = json.loads(_run(monkeypatch, capsys, "--settle", "plate2", "--json"))
    assert out["state"] == "starting" and out["print_now_output"] == "(no print-now output was recorded)"
    assert _plan() == pending and claim.is_file()


def test_not_started_releases_only_this_plate_and_a_new_start_claim_is_possible(
        world, printer, monkeypatch, capsys):
    claim2 = _uncertain(world, printer, monkeypatch, capsys, "plate2")
    printer.says("UNCERTAIN: print-now timed out. Check the printer.", code=1)
    code, _out = _start(monkeypatch, capsys, "plate3", _sha("plate3"))
    assert code == 1
    other = _assigned()["plate3"]["artifact"]
    claim3 = print_next.claim_path({"plan_id": PLAN_ID, "part_id": "plate3", "copy": 1,
                                    "gcode_sha256": other["gcode_sha256"]}, printer.claims)
    assert claim3.is_file()
    before = _plan()

    result = json.loads(_run(monkeypatch, capsys, "--settle", "plate2", "--not-started", "--json"))
    rows = _assigned()
    assert result["state"] == "prepared" and result["approval"] == "pending" and result["claim_released"] is True
    assert rows["plate2"]["state"] == "prepared" and rows["plate2"]["approval"] == "pending"
    assert "start" not in rows["plate2"] and rows["plate2"]["last_start"]["outcome"] == "not-started"
    assert not claim2.exists() and claim3.is_file()
    for plate in ("plate1", "plate3"):
        assert rows[plate] == next(p[ASSIGNED] for p in before["parts"] if p["id"] == plate)
    printer.says(start_tests.OK_LINE)
    code, _out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code is None and _assigned()["plate2"]["state"] == "started"


def test_not_started_interrupted_before_plan_write_can_be_repeated(world, printer, monkeypatch, capsys):
    claim = _uncertain(world, printer, monkeypatch, capsys)
    before = _plan()
    real_write = distribution_settle._write

    def interrupted(*_args, **_kwargs):
        raise RuntimeError("interrupted before the plan write")

    monkeypatch.setattr(distribution_settle, "_write", interrupted)
    with pytest.raises(RuntimeError, match="interrupted before the plan write"):
        distribution_settle.command(PLAN_ID, "plate2", "not-started")
    # Never prepared-with-a-claim: the plate is still unresolved and can be settled again.
    assert _plan() == before and _assigned()["plate2"]["state"] == "start_uncertain"
    assert not claim.exists()

    monkeypatch.setattr(distribution_settle, "_write", real_write)
    result = json.loads(distribution_settle.command(PLAN_ID, "plate2", "not-started", as_json=True))
    assert result["state"] == "prepared" and result["claim_released"] is False
    assert _assigned()["plate2"]["state"] == "prepared" and not claim.exists()
    printer.says(start_tests.OK_LINE)
    code, _out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code is None and _assigned()["plate2"]["state"] == "started"


@pytest.mark.parametrize("content", ["null", "[]", "\"text\"", "7"])
def test_a_claim_that_is_not_a_record_is_refused_and_left_in_place(
        world, printer, monkeypatch, capsys, content):
    claim = _uncertain(world, printer, monkeypatch, capsys)
    claim.write_text(content, encoding="utf-8")
    before = _plan()
    with pytest.raises(distribution_settle.DistributionError, match="not a claim record"):
        distribution_settle.command(PLAN_ID, "plate2", "not-started")
    assert _plan() == before and claim.read_text(encoding="utf-8") == content


def test_started_keeps_claim_and_later_print_record_credits_plate_once(world, printer, monkeypatch, capsys):
    claim = _uncertain(world, printer, monkeypatch, capsys)
    before = _assigned()
    _run(monkeypatch, capsys, "--settle", "plate2", "--started")
    rows = _assigned()
    assert rows["plate2"]["state"] == "started" and rows["plate2"]["approval"] == "approved"
    assert claim.is_file()
    for plate in ("plate1", "plate3"):
        assert rows[plate] == before[plate]
    code, _out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert "already sent to start" in code
    done = {"multipart_plan_id": PLAN_ID, "part_id": "plate2", "success": True,
            "started_at": "2026-12-12T21:00:00Z", "completed_at": "2026-12-12T22:00:00Z"}
    print_records.update_multipart_plan(done)
    print_records.update_multipart_plan(done)
    part = next(p for p in _plan()["parts"] if p["id"] == "plate2")
    assert part["status"] == "completed" and part["completed_quantity"] == 1


def test_late_answer_after_print_record_is_refused_by_name(world, printer, monkeypatch, capsys):
    _uncertain(world, printer, monkeypatch, capsys)
    print_records.update_multipart_plan({"multipart_plan_id": PLAN_ID, "part_id": "plate2", "success": True,
                                         "started_at": "2026-12-12T21:00:00Z", "completed_at": "2026-12-12T22:00:00Z"})
    with pytest.raises(SystemExit, match="plate plate2 is already settled by its print record"):
        _run(monkeypatch, capsys, "--settle", "plate2", "--started")


def test_failed_record_after_operator_saw_start_returns_to_pending(world, printer, monkeypatch, capsys):
    _uncertain(world, printer, monkeypatch, capsys)
    _run(monkeypatch, capsys, "--settle", "plate2", "--started")
    print_records.update_multipart_plan({"multipart_plan_id": PLAN_ID, "part_id": "plate2", "printer_id": "u1-a", "success": False,
                                         "started_at": print_records.utc_now(),
                                         "completed_at": print_records.utc_now()})
    row = _assigned()["plate2"]
    assert row["state"] == "print_failed" and row["approval"] == "pending"


def test_completion_only_failure_after_start_window_does_not_fail_active_plate(world, printer, monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone

    _uncertain(world, printer, monkeypatch, capsys)
    _run(monkeypatch, capsys, "--settle", "plate2", "--started")
    row = _assigned()["plate2"]
    approved = print_records._timestamp(row["start"]["approved_at"])
    assert approved is not None
    later = datetime.fromtimestamp(approved, timezone.utc) + timedelta(seconds=distribution_start._START_WINDOW_S + 1)
    completed_at = later.strftime("%Y-%m-%dT%H:%M:%SZ")

    print_records.update_multipart_plan({"multipart_plan_id": PLAN_ID, "part_id": "plate2", "printer_id": "u1-a",
                                         "success": False, "completed_at": completed_at})
    assert _assigned()["plate2"]["state"] == "started"


def test_settled_not_started_plate_can_be_reassigned(world, printer, down, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    printer.says("UNCERTAIN: print-now timed out. Check the printer.", code=1)
    code, _out = _start(monkeypatch, capsys, "plate3", _sha("plate3"))
    assert code == 1
    claim = print_next.claim_path({"plan_id": PLAN_ID, "part_id": "plate3", "copy": 1,
                                   "gcode_sha256": _assigned()["plate3"]["artifact"]["gcode_sha256"]}, printer.claims)
    assert claim.is_file()
    _run(monkeypatch, capsys, "--settle", "plate3", "--not-started")
    assert _assigned()["plate3"]["state"] == "prepared" and not claim.exists()
    down["u1-b"] = "offline"
    code, _out = reassign_tests._move(monkeypatch, capsys, "plate3")
    assert code is None
    moved = _assigned()["plate3"]
    assert moved["state"] == "proposed" and moved["approval"] == "fresh_required"
    assert moved["printer_id"] == "ad5x-a" and moved["reassigned_from"] == "u1-b"
    assert "artifact" not in moved and "start" not in moved


def test_two_answers_at_once_leave_one_outcome(world, printer, monkeypatch, capsys):
    _uncertain(world, printer, monkeypatch, capsys)
    def answer(value):
        try:
            return distribution_settle.command(PLAN_ID, "plate2", value)
        except plan_distribution.DistributionError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(answer, ("started", "not-started")))
    successful = [result for result in results if "Recorded as started" in result
                  or "Recorded as not started" in result]
    assert len(successful) == 1
    assert sum("not starting or start_uncertain" in result for result in results) == 1
    assert _assigned()["plate2"]["state"] in ("started", "prepared")


def test_unknown_plan_plate_and_resolved_state_are_refused_by_name(world, printer, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    with pytest.raises(SystemExit, match="no plan named missing-plan"):
        monkeypatch.setattr(sys, "argv", ["model_job", "distribution-plan", "missing-plan", "--settle", "plate2"])
        jobs_cli.main()
    with pytest.raises(SystemExit, match="plate plate9 is not part of plan"):
        _run(monkeypatch, capsys, "--settle", "plate9")
    with pytest.raises(SystemExit, match="plate plate2 is prepared, not starting or start_uncertain"):
        _run(monkeypatch, capsys, "--settle", "plate2")
    with pytest.raises(SystemExit, match="--started and --not-started require --settle"):
        monkeypatch.setattr(sys, "argv", ["model_job", "distribution-plan", PLAN_ID, "--started"])
        jobs_cli.main()
    stale = _plan()
    stale["parts"][0][ASSIGNED]["printer_id"] = "no-such-printer"
    (print_records.PLANS_DIR / f"{PLAN_ID}.json").write_text(json.dumps(stale))
    with pytest.raises(SystemExit, match=f"plan {PLAN_ID} changed since the proposal was recorded"):
        _run(monkeypatch, capsys, "--settle", "plate2")


def test_a_start_that_may_still_be_running_cannot_be_settled(world, printer, monkeypatch, capsys):
    # Regression: --settle --not-started was accepted while print-now was still running, released its
    # claim and put the plate back to prepared, so a second --start ran print-now for the same copy.
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    sha = _sha("plate2")
    answers = []

    async def live_start(target):
        # What print_next.start holds while print-now runs: the plate's pending claim.
        claim = print_next.claim_path(target)
        assert print_next._take_claim(claim, target) is None
        for answer in ("not-started", "started"):
            try:
                answers.append(distribution_settle.command(PLAN_ID, "plate2", answer))
            except plan_distribution.DistributionError as exc:
                answers.append(str(exc))
        print_next._settle_claim(claim, "started", release=False)
        return True, start_tests.OK_LINE

    ok, _detail, _plan_now = distribution_start.start(PLAN_ID, "plate2", sha, starter=live_start)
    assert ok and len(answers) == 2
    assert all("may still be running" in answer for answer in answers), answers
    assert _assigned()["plate2"]["state"] == "started"
    code, _out = _start(monkeypatch, capsys, "plate2", sha)
    assert "already sent to start" in code


def test_a_start_whose_claim_says_started_is_never_settled_as_not_started(world, printer, monkeypatch, capsys):
    # A restart after print-now reported the start but before the plan recorded it leaves "starting".
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    sha = _sha("plate2")
    assert _start(monkeypatch, capsys, "plate2", sha)[0] is None
    claim = print_next.claim_path({"plan_id": PLAN_ID, "part_id": "plate2", "copy": 1, "gcode_sha256": sha},
                                  printer.claims)
    assert json.loads(claim.read_text())["outcome"] == "started"
    path = print_records.PLANS_DIR / f"{PLAN_ID}.json"
    plan = _plan()
    row = next(p for p in plan["parts"] if p["id"] == "plate2")[ASSIGNED]
    row["state"] = "starting"
    row["start"] = {k: v for k, v in row["start"].items() if k not in ("outcome", "outcome_at", "detail")}
    row["start"]["approved_at"] = "2026-12-12T20:00:00Z"  # long past any live print-now
    path.write_text(json.dumps(plan))
    with pytest.raises(SystemExit, match="print-now reported that it started"):
        _run(monkeypatch, capsys, "--settle", "plate2", "--not-started")
    assert _assigned()["plate2"]["state"] == "starting" and claim.is_file()
    _run(monkeypatch, capsys, "--settle", "plate2", "--started")
    assert _assigned()["plate2"]["state"] == "started"


def test_an_abandoned_start_past_the_start_window_can_still_be_settled(world, printer, monkeypatch, capsys):
    # A crash mid-start leaves a pending claim behind; once no print-now can still be running, the
    # operator's answer is taken.
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    sha = _sha("plate2")
    art = _assigned()["plate2"]["artifact"]
    target = {"plan_id": PLAN_ID, "part_id": "plate2", "copy": 1, "gcode": art["gcode"], "gcode_sha256": sha}
    claim = print_next.claim_path(target)
    assert print_next._take_claim(claim, target) is None
    old = 1_000_000_000
    os.utime(claim, (old, old))
    path = print_records.PLANS_DIR / f"{PLAN_ID}.json"
    plan = _plan()
    part = next(p for p in plan["parts"] if p["id"] == "plate2")
    part[ASSIGNED].update(state="starting", approval="approved",
                          start={"requested": "operator", "approved_at": "2026-12-12T20:00:00Z",
                                 "printer_id": "u1-a", "gcode_sha256": sha})
    path.write_text(json.dumps(plan))
    result = json.loads(distribution_settle.command(PLAN_ID, "plate2", "not-started", as_json=True))
    assert result["state"] == "prepared" and result["claim_released"] is True and not claim.exists()


def test_a_completion_during_a_settlement_is_not_lost(world, printer, monkeypatch, capsys):
    # Regression: the completion path read and wrote the plan without its lock, so a completion that
    # landed while --settle held the lock was overwritten by the settlement's write.
    _uncertain(world, printer, monkeypatch, capsys)
    real_write = distribution_settle._write
    finished = []

    def completion():
        print_records.update_multipart_plan({
            "multipart_plan_id": PLAN_ID, "part_id": "plate3", "success": True,
            "started_at": "2026-12-12T21:00:00Z", "completed_at": "2026-12-12T22:00:00Z"})
        finished.append(True)

    thread = threading.Thread(target=completion)

    def write_while_a_completion_lands(path, plan):
        thread.start()
        thread.join(1.0)  # without the plan lock the completion finishes here, before this write
        real_write(path, plan)

    monkeypatch.setattr(distribution_settle, "_write", write_while_a_completion_lands)
    distribution_settle.command(PLAN_ID, "plate2", "started")
    thread.join(10)
    assert finished
    parts = {p["id"]: p for p in _plan()["parts"]}
    assert parts["plate3"]["status"] == "completed"
    assert parts["plate2"][ASSIGNED]["state"] == "started"


def test_stuck_started_plate_can_be_cleared_with_settle_failed_and_claim_safety(
        world, printer, down, monkeypatch, capsys):
    claim2 = _uncertain(world, printer, monkeypatch, capsys, plate="plate2")
    _run(monkeypatch, capsys, "--settle", "plate2", "--started")
    assert _assigned()["plate2"]["state"] == "started" and claim2.is_file()

    # Start plate3 cleanly too so we keep a sibling claim and verify --failed on interruption + reassign.
    printer.says(start_tests.OK_LINE, code=0)
    assert _start(monkeypatch, capsys, "plate3", _sha("plate3"))[0] is None
    claim3 = print_next.claim_path({"plan_id": PLAN_ID, "part_id": "plate3", "copy": 1,
                                    "gcode_sha256": _sha("plate3")}, printer.claims)
    assert claim3.is_file()

    assert "--settle plate2 --failed" in _run(monkeypatch, capsys, "--settle", "plate2")
    with pytest.raises(SystemExit, match="--failed requires --settle"):
        monkeypatch.setattr(sys, "argv", ["model_job", "distribution-plan", PLAN_ID, "--failed"])
        jobs_cli.main()
    with pytest.raises(SystemExit, match="plate plate1 is prepared, not started"):
        _run(monkeypatch, capsys, "--settle", "plate1", "--failed")

    # A corrupt claim is refused and leaves both the plan and the claim untouched.
    original_claim2 = claim2.read_text(encoding="utf-8")
    claim2.write_text("not json", encoding="utf-8")
    with pytest.raises(distribution_settle.DistributionError, match="could not verify the start claim"):
        distribution_settle.command(PLAN_ID, "plate2", "failed")
    assert _assigned()["plate2"]["state"] == "started" and claim2.read_text(encoding="utf-8") == "not json"
    claim2.write_text(original_claim2, encoding="utf-8")

    # Settling plate2 --failed moves it to print_failed, releases only claim2, and allows --prepare + --start.
    result = json.loads(_run(monkeypatch, capsys, "--settle", "plate2", "--failed", "--json"))
    assert result["state"] == "print_failed" and result["approval"] == "pending" and result["claim_released"] is True
    row2 = _assigned()["plate2"]
    assert row2["state"] == "print_failed" and row2["approval"] == "pending"
    assert row2["last_start"]["outcome"] == "failed" and row2["print_failure"]["settled_by"] == "operator"
    assert not claim2.exists() and claim3.is_file()

    _run(monkeypatch, capsys, "--prepare")
    assert _assigned()["plate2"]["state"] == "prepared"
    assert _start(monkeypatch, capsys, "plate2", _sha("plate2"))[0] is None

    # Interruption before plan write on plate3 releases claim3 and stays idempotently repeatable, then allows --reassign.
    real_write = distribution_settle._write

    def interrupted(_path, _plan):
        raise RuntimeError("interrupted before the plan write")

    monkeypatch.setattr(distribution_settle, "_write", interrupted)
    with pytest.raises(RuntimeError, match="interrupted before the plan write"):
        distribution_settle.command(PLAN_ID, "plate3", "failed")
    assert _assigned()["plate3"]["state"] == "started" and not claim3.exists()

    monkeypatch.setattr(distribution_settle, "_write", real_write)
    again = json.loads(distribution_settle.command(PLAN_ID, "plate3", "failed", as_json=True))
    assert again["state"] == "print_failed" and again["claim_released"] is False
    down.update({"u1-a": "busy", "u1-b": "offline"})
    assert reassign_tests._move(monkeypatch, capsys, "plate3")[0] is None
    assert _assigned()["plate3"]["printer_id"] == "ad5x-a" and _assigned()["plate3"]["state"] == "proposed"
