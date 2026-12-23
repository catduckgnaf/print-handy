"""#2037 slice 5: each prepared plate of a recorded distribution started on its own printer.

Every start goes through the operator entry point, ``model_job distribution-plan
<plan> --start <plate> --bed-clear-sha256 <sha>``, and through the real
print_next.start: its G-code hash check, its idle check of the plate's own
printer, its durable one-start claim and its print-now command line. Only
print-now itself is a stand-in script that records the command it was given and
answers as the test asks, so no printer is contacted.

The split, the plan, the proposal and the prepared plates are the real ones
from the slice 4 tests (test_distribution_prepare_2037).
"""
import functools
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

from print_handy.jobs import store as jobs_store
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import print_next, print_records
from tests.bound_names import patch_bound
from tests.runtime import test_distribution_prepare_2037 as prepare_tests
from tests.runtime.test_distribution_prepare_2037 import ASSIGNED, PLAN_ID, _assigned, _plan, _run, _sliced_split

# The slice 4 tests' roster, hardware records, faked Orca and plan vault.
world = prepare_tests.world

OK_LINE = 'START READBACK {"phase": "printing", "started": true, "outcome": "printing"}'


@pytest.fixture
def printer(world, tmp_path, monkeypatch):
    """A stand-in print-now, the claims folder and a record of every idle check."""
    calls = tmp_path / "print-now-calls.jsonl"
    script = tmp_path / "fake-print-now"
    script.write_text(f"#!{sys.executable}\n" + """import json, os, sys
with open(os.environ["FAKE_PRINT_NOW_CALLS"], "a") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\\n")
print(os.environ.get("FAKE_PRINT_NOW_SAYS", ""))
sys.exit(int(os.environ.get("FAKE_PRINT_NOW_EXIT", "0")))
""")
    script.chmod(0o755)
    monkeypatch.setenv("FAKE_PRINT_NOW_CALLS", str(calls))
    monkeypatch.setenv("FAKE_PRINT_NOW_SAYS", OK_LINE)
    monkeypatch.setenv("FAKE_PRINT_NOW_EXIT", "0")
    claims = tmp_path / "claims"
    monkeypatch.setattr(print_next, "CLAIMS_DIR", claims)
    monkeypatch.setattr(print_next, "start", functools.partial(print_next.start, model_job=script))
    checked = []
    monkeypatch.setattr(print_next, "live_idle_check", lambda printer_id=None: checked.append(printer_id))

    def says(text, code=0):
        monkeypatch.setenv("FAKE_PRINT_NOW_SAYS", text)
        monkeypatch.setenv("FAKE_PRINT_NOW_EXIT", str(code))

    def sent():
        if not calls.is_file():
            return []
        return [json.loads(line) for line in calls.read_text().splitlines()]

    return type("Printer", (), {"sent": staticmethod(sent), "says": staticmethod(says),
                                "checked": checked, "claims": claims})


def _prepared(world, monkeypatch, capsys, *ids):
    world.roster(*ids)
    job_path = _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    _run(monkeypatch, capsys, "--prepare")
    assert {row["state"] for row in _assigned().values()} == {"prepared"}
    return job_path


def _start(monkeypatch, capsys, plate, sha):
    """Run --start; returns (exit code or None, stdout)."""
    try:
        out = _run(monkeypatch, capsys, "--start", plate, "--bed-clear-sha256", sha, "--json")
    except SystemExit as exc:
        return exc.code, capsys.readouterr().out
    return None, out


def _sha(plate):
    return _assigned()[plate]["artifact"]["gcode_sha256"]


@pytest.mark.parametrize("ids, expected", [
    (("ad5x-a", "u1-a"), {"plate1": "ad5x-a", "plate2": "u1-a", "plate3": "ad5x-a"}),
    (("ad5x-a", "u1-a", "u1-b"), {"plate1": "ad5x-a", "plate2": "u1-a", "plate3": "u1-b"}),
])
def test_each_approved_plate_starts_on_its_own_printer_and_approvals_stay_isolated(
        world, printer, monkeypatch, capsys, ids, expected):
    _prepared(world, monkeypatch, capsys, *ids)
    order = ["plate2", "plate1", "plate3"]
    for n, plate in enumerate(order, 1):
        before = _assigned()
        art = before[plate]["artifact"]
        code, out = _start(monkeypatch, capsys, plate, art["gcode_sha256"])
        assert code is None, out
        assert json.loads(out)["started"] is True
        # print-now ran once more, for this plate's prepared G-code with its own bed-clear SHA.
        argv = printer.sent()[-1]
        assert len(printer.sent()) == n
        assert argv == ["print-now", art["gcode"], "--bed-clear-sha256", art["gcode_sha256"],
                        "--bed-clear-printer", expected[plate]]
        # The idle check read the plate's own printer, the one its prepared job names.
        assert printer.checked[-1] == expected[plate]
        assert json.loads(Path(art["job_json"]).read_text())["printer_id"] == expected[plate]
        after = _assigned()
        assert after[plate]["state"] == "started" and after[plate]["approval"] == "approved"
        assert after[plate]["start"]["printer_id"] == expected[plate]
        assert after[plate]["start"]["gcode_sha256"] == art["gcode_sha256"]
        # Approving and starting this plate changed no other plate.
        for other in set(after) - {plate}:
            assert after[other] == before[other]
    # Scale and part membership are the recorded ones on every started plate.
    for part in _plan()["parts"]:
        row = part[ASSIGNED]
        assert row["scale"] == 100 and row["part_keys"] == part["component_keys"]


def test_a_confirmation_for_another_plate_or_file_is_refused_and_nothing_starts(world, printer, monkeypatch,
                                                                                capsys):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    before = _plan()
    printer.checked.clear()  # the proposal read every printer; no start may read one
    for plate, sha in (("plate2", _sha("plate3")), ("plate2", "0" * 64), ("plate2", "not-a-sha"),
                       ("plate9", _sha("plate2"))):
        code, _out = _start(monkeypatch, capsys, plate, sha)
        assert str(code).startswith("REFUSED:") and "Nothing recorded on the plan, uploaded or started" in code
    monkeypatch.setattr(sys, "argv", ["model_job", "distribution-plan", PLAN_ID, "--start", "plate2"])
    with pytest.raises(SystemExit, match="needs --bed-clear-sha256"):
        from print_handy.jobs import cli as jobs_cli
        jobs_cli.main()
    assert printer.sent() == [] and printer.checked == [] and _plan() == before


def test_a_sent_plate_is_never_started_twice_by_any_route(world, printer, monkeypatch, capsys):
    job_path = _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    code, out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code is None, out
    started = _plan()
    # The same command again (a double tap or a replayed event) is refused before print-now runs.
    code, _out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert "already sent to start on U1 A" in code and len(printer.sent()) == 1
    # A next-plate start of the same plate on the printer it was laid out for is refused.
    with pytest.raises(print_next.NextPlateError, match="already sent to start"):
        print_next.resolve_next(_plan(), archive=world.tmp / "archive", part_id="plate2")
    # A new proposal would drop its start record, and --prepare leaves it alone.
    with pytest.raises(SystemExit, match="plate2 was already sent to start"):
        _run(monkeypatch, capsys, "--record")
    out = json.loads(_run(monkeypatch, capsys, "--prepare", "--json"))
    assert out["started"] == ["plate2"] and out["prepared"] == [] and out["failed"] == []
    assert _plan()["parts"][1] == started["parts"][1]
    # A plate started from a next-plate button is not started on its distribution printer.
    target = print_next.resolve_next(_plan(), archive=world.tmp / "archive", part_id="plate1")
    print_next._take_claim(print_next.claim_path(target), target)
    code, _out = _start(monkeypatch, capsys, "plate1", _sha("plate1"))
    assert "already started from a next-plate button" in code and len(printer.sent()) == 1
    assert json.loads(job_path.read_text())["printer_id"] == "ad5x-a"


def test_a_refused_start_goes_back_to_pending_and_needs_a_new_confirmation(world, printer, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    printer.says("REFUSED: printer slot 2 is empty. Nothing uploaded or started.", code=1)
    code, out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code == 1 and json.loads(out)["started"] is False
    row = _assigned()["plate2"]
    assert row["state"] == "prepared" and row["approval"] == "pending" and "start" not in row
    assert row["last_start"]["outcome"] == "refused" and "slot 2 is empty" in row["last_start"]["detail"]
    assert "Last start refused" in _run(monkeypatch, capsys, "--recorded")
    # The clean refusal released the claim, so a new confirmation can start it.
    printer.says(OK_LINE)
    code, out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code is None and _assigned()["plate2"]["state"] == "started" and len(printer.sent()) == 2


def test_an_uncertain_start_and_a_restart_mid_start_are_shown_and_never_retried(world, printer, monkeypatch,
                                                                                capsys):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    printer.says("UNCERTAIN: print-now timed out. Check the printer.", code=1)
    code, _out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code == 1 and _assigned()["plate2"]["state"] == "start_uncertain"
    code, _out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert "already sent to start" in code and len(printer.sent()) == 1
    # A restart in the middle of a start leaves the plate "starting": it is treated as possibly started.
    path = print_records.PLANS_DIR / f"{PLAN_ID}.json"
    plan = _plan()
    plan["parts"][2][ASSIGNED].update(state="starting", approval="approved",
                                      start={"approved_at": "2026-12-12T20:00:00Z"})
    path.write_text(json.dumps(plan))
    code, _out = _start(monkeypatch, capsys, "plate3", _sha("plate3"))
    assert "already sent to start" in code and len(printer.sent()) == 1
    shown = _run(monkeypatch, capsys, "--recorded")
    assert "May have started: check the printer" in shown
    assert "its outcome was not recorded. It may have started" in shown
    assert "plate1" in shown and "Start it with --start plate1" in shown


def test_a_moved_plate_credits_only_its_own_plate_once_and_a_failed_print_needs_a_new_approval(
        world, printer, monkeypatch, capsys, tmp_path):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    code, _out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code is None
    art = _assigned()["plate2"]["artifact"]
    gcode = Path(art["gcode"])
    job = json.loads(Path(art["job_json"]).read_text())
    # The start record of the moved plate's own job names the plan and the plate.
    context = tmp_path / "context.json"
    monkeypatch.setattr(print_records, "PRINTS_DIR", tmp_path / "Prints")
    state = {**world.records["u1-a"], "printer": "U1 A", "moonraker_url": "http://192.0.2.11:7125",
             "temps_c": {"nozzle": 210, "bed": 60}}
    with patch_bound(jobs_store, "_job_for_gcode", return_value=job), patch_bound(jobs_store, "CONTEXT", context), \
            mock.patch.object(launch_print_now.printer_state, "load", return_value=state):
        launch_print_now._record_start_with_context(str(gcode), gcode.name, started_at="2026-12-12T21:00:00Z")
    side = json.loads(context.read_text())
    started = ((side.get("printers") or {}).get("u1-a") or side["jobs"])[gcode.name]
    assert (started["multipart_plan_id"], started["part_id"]) == (PLAN_ID, "plate2")
    # Every plate's G-code is named plate_1.gcode; the completion still credits plate2 alone.
    assert {p["gcode_file"] for p in _plan()["parts"]} == {gcode.name}
    done = {"multipart_plan_id": PLAN_ID, "part_id": "plate2", "gcode_file": gcode.name, "success": True,
            "started_at": "2026-12-12T21:00:00Z", "completed_at": "2026-12-12T22:00:00Z"}
    for _ in range(2):  # the listener can deliver the same completion twice
        print_records.update_multipart_plan(done)
    status = {p["id"]: (p["status"], p["completed_quantity"]) for p in _plan()["parts"]}
    assert status == {"plate1": ("planned", 0), "plate2": ("completed", 1), "plate3": ("planned", 0)}
    # Partial success: plate3 starts, then its print fails. It shows as failed and needs a new approval.
    code, _out = _start(monkeypatch, capsys, "plate3", _sha("plate3"))
    assert code is None
    print_records.update_multipart_plan({**done, "part_id": "plate3", "printer_id": "u1-b", "success": False,
                                         "started_at": print_records.utc_now(),
                                         "completed_at": print_records.utc_now()})
    row = _assigned()["plate3"]
    assert row["state"] == "print_failed" and row["approval"] == "pending"
    code, _out = _start(monkeypatch, capsys, "plate3", _sha("plate3"))
    assert "print on U1 B failed" in code and len(printer.sent()) == 2
    shown = _run(monkeypatch, capsys, "--recorded")
    assert "Print failed" in shown and "Plate completed" in shown
    # The project is not complete: plate1 and plate3 are left.
    assert {p["id"] for p, _d in print_next.remaining_parts(_plan())} == {"plate1", "plate3"}
    assert os.environ["FAKE_PRINT_NOW_EXIT"] == "0"


def test_a_failed_print_on_its_own_printer_gets_one_new_try_only_after_its_start_claim_is_cleared(
        world, printer, monkeypatch, capsys):
    # Plate 1 was laid out for AD5X A and stays there, so its distribution start used its own G-code.
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a")
    sha = _sha("plate1")
    code, _out = _start(monkeypatch, capsys, "plate1", sha)
    assert code is None
    print_records.update_multipart_plan({"multipart_plan_id": PLAN_ID, "part_id": "plate1", "printer_id": "ad5x-a", "success": False,
                                         "started_at": print_records.utc_now()})
    assert _assigned()["plate1"]["state"] == "print_failed"
    # Regression: the next-plate path offered the failed plate and started its old G-code without
    # --prepare or a new approval. It is neither offered, named nor picked bare until --prepare passes.
    plan, archive = _plan(), world.tmp / "archive"
    assert "plate1" not in [p["id"] for p in print_records.remaining_plate_choices(plan)]
    with pytest.raises(print_next.NextPlateError, match="print on AD5X A failed.*--prepare again"):
        print_next.resolve_next(plan, archive=archive, part_id="plate1")
    try:
        bare = print_next.resolve_next(plan, archive=archive)
    except print_next.NextPlateError:
        bare = None
    assert bare is None or bare["part_id"] != "plate1"
    _run(monkeypatch, capsys, "--prepare")
    assert "plate1" in [p["id"] for p in print_records.remaining_plate_choices(_plan())]
    assert _sha("plate1") == sha and _assigned()["plate1"]["state"] == "prepared"
    # Its own start claim is not mistaken for a next-plate button; print-next's one-try claim answers.
    code, out = _start(monkeypatch, capsys, "plate1", sha)
    detail = json.loads(out)["detail"]
    assert code == 1 and "already started from a button" in detail and "to allow one new try" in detail
    assert _assigned()["plate1"]["state"] == "prepared" and len(printer.sent()) == 1
    for claim in printer.claims.glob("*.json"):
        claim.unlink()
    code, _out = _start(monkeypatch, capsys, "plate1", sha)
    assert code is None and _assigned()["plate1"]["state"] == "started" and len(printer.sent()) == 2


def test_a_completion_that_names_its_plate_credits_that_plate_alone(world, monkeypatch, capsys):
    # Regression: every plate of a full-size split is named plate_1.gcode in its own folder, and a
    # completion that named plate2 also credited plate1 and plate3 through the shared file name.
    world.roster("ad5x-a", "u1-a")
    _sliced_split(world, "ad5x-a")
    assert {p["gcode_file"] for p in _plan()["parts"]} == {"plate_1.gcode"}
    print_records.update_multipart_plan({
        "multipart_plan_id": PLAN_ID, "part_id": "plate2", "gcode_file": "plate_1.gcode", "success": True,
        "started_at": "2026-12-12T21:00:00Z", "completed_at": "2026-12-12T22:00:00Z"})
    assert {p["id"]: p["status"] for p in _plan()["parts"]} == {
        "plate1": "planned", "plate2": "completed", "plate3": "planned"}


def test_the_next_plate_picker_never_starts_a_plate_its_distribution_assigned_to_another_printer(
        world, printer, monkeypatch, capsys):
    # Regression: after plate2 completed on U1 A, U1 A's "Which plate is next?" picker offered plate3,
    # which the recorded distribution prepared for U1 B, and resolved it to its own G-code, so the
    # bed-clear button would have started it on the AD5X it was laid out for, without naming a printer.
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    assert _start(monkeypatch, capsys, "plate2", _sha("plate2"))[0] is None
    print_records.update_multipart_plan({"multipart_plan_id": PLAN_ID, "part_id": "plate2", "success": True,
                                         "started_at": "2026-12-12T21:00:00Z",
                                         "completed_at": "2026-12-12T22:00:00Z"})
    plan, archive = _plan(), world.tmp / "archive"
    assert {pid: row["printer_id"] for pid, row in _assigned().items()} == {
        "plate1": "ad5x-a", "plate2": "u1-a", "plate3": "u1-b"}
    # Only the plate that stays on its own printer is offered; one plate left means no picker question.
    assert [p["id"] for p in print_records.remaining_plate_choices(plan)] == ["plate1"]
    assert print_next.plate_question(plan) is None
    with pytest.raises(print_next.NextPlateError, match="assigned to U1 B by its recorded distribution"):
        print_next.resolve_next(plan, archive=archive, part_id="plate3")
    # plate1 starts on the AD5X it was laid out for, and its confirmation says so.
    target = print_next.resolve_next(plan, archive=archive, part_id="plate1")
    assert print_next._target_printer_id(target) == "ad5x-a"
    assert "on AD5X A" in print_next.question_text(target)
    # A bare next-plate request never falls through to a plate assigned elsewhere either.
    print_records.update_multipart_plan({"multipart_plan_id": PLAN_ID, "part_id": "plate1", "success": True,
                                         "started_at": "2026-12-12T23:00:00Z",
                                         "completed_at": "2026-12-13T00:00:00Z"})
    assert print_records.remaining_plate_choices(_plan()) == []
    with pytest.raises(print_next.NextPlateError, match="--start plate3"):
        print_next.resolve_next(_plan(), archive=archive)
    assert len(printer.sent()) == 1


def test_each_copy_of_a_distributed_plate_with_quantity_two_gets_its_own_start(world, printer, monkeypatch, capsys):
    # Regression: the first copy's completion left the assignment "started", so every route refused copy 2.
    world.roster("ad5x-a", "u1-a", "u1-b")
    _sliced_split(world, "ad5x-a")
    path = print_records.PLANS_DIR / f"{PLAN_ID}.json"
    plan = _plan()
    next(p for p in plan["parts"] if p["id"] == "plate2")["quantity"] = 2
    path.write_text(json.dumps(plan))
    _run(monkeypatch, capsys, "--record")
    _run(monkeypatch, capsys, "--prepare")
    sha = _sha("plate2")
    assert _start(monkeypatch, capsys, "plate2", sha)[0] is None
    done = {"multipart_plan_id": PLAN_ID, "part_id": "plate2", "success": True,
            "started_at": "2026-12-12T21:00:00Z", "completed_at": "2026-12-12T22:00:00Z"}
    for _ in range(2):  # a repeated delivery of the same completion changes nothing more
        print_records.update_multipart_plan(done)
    part = next(p for p in _plan()["parts"] if p["id"] == "plate2")
    assert (part["completed_quantity"], part["status"]) == (1, "planned")
    row = _assigned()["plate2"]
    assert row["state"] == "prepared" and row["approval"] == "pending" and "start" not in row
    assert row["last_start"]["outcome"] == "copy_completed" and row["last_start"]["copy"] == 1
    assert "Copy 1 of 2 completed" in _run(monkeypatch, capsys, "--recorded")
    # Copy 2 needs its own bed-clear confirmation and takes its own claim.
    code, out = _start(monkeypatch, capsys, "plate2", sha)
    assert code is None, out
    assert _assigned()["plate2"]["state"] == "started" and len(printer.sent()) == 2
    # print-now is told this is a deliberate second print of the same G-code, as a next-plate copy is.
    assert "--reprint" not in printer.sent()[0] and "--reprint" in printer.sent()[1]
    claims = sorted(p.name for p in printer.claims.glob("*.json"))
    assert [name.split("--")[2] for name in claims] == ["copy1", "copy2"]
    print_records.update_multipart_plan({**done, "started_at": "2026-12-12T23:00:00Z",
                                         "completed_at": "2026-12-13T00:00:00Z"})
    part = next(p for p in _plan()["parts"] if p["id"] == "plate2")
    assert (part["completed_quantity"], part["status"]) == (2, "completed")
    assert _assigned()["plate2"]["state"] == "started"
    code, _out = _start(monkeypatch, capsys, "plate2", sha)
    assert "already complete" in code and len(printer.sent()) == 2


def test_failed_copy_retry_passes_reprint_when_approval_was_used(world, printer, monkeypatch, capsys, tmp_path):
    from print_handy.launch import gates as launch_gates

    monkeypatch.setenv("PRINT_HANDY_LAUNCH_DB", str(tmp_path / "launch.db"))
    monkeypatch.setattr(launch_gates, "_recipe_changed", lambda *a, **k: False)
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a")
    sha = _sha("plate1")
    code, _out = _start(monkeypatch, capsys, "plate1", sha)
    assert code is None and "--reprint" not in printer.sent()[0]
    art = _assigned()["plate1"]["artifact"]
    job_path = Path(art["job_json"])
    gcode = Path(art["gcode"])
    job = json.loads(job_path.read_text(encoding="utf-8"))
    launch_gates._consume_approval(job_path, job, gcode, reprint=False)
    print_records.update_multipart_plan({
        "multipart_plan_id": PLAN_ID, "part_id": "plate1", "printer_id": "ad5x-a",
        "success": False, "started_at": print_records.utc_now(),
    })
    assert _assigned()["plate1"]["state"] == "print_failed"
    _run(monkeypatch, capsys, "--prepare")
    for claim in printer.claims.glob("*.json"):
        claim.unlink()

    archive = world.tmp / "archive"
    assert print_next.resolve_next(_plan(), archive=archive, part_id="plate1")["reprint"] is True
    with pytest.raises(SystemExit, match="already used"):
        launch_gates._check_bed_clear_unused(job_path, job, gcode, reprint=False)
    launch_gates._check_bed_clear_unused(job_path, job, gcode, reprint=True)

    # Even if JOB.json lost its approvals list, the launch_state DB consumption still triggers --reprint.
    no_json_approvals = {k: v for k, v in job.items() if k != "approvals"}
    job_path.write_text(json.dumps(no_json_approvals), encoding="utf-8")
    assert print_next.resolve_next(_plan(), archive=archive, part_id="plate1")["reprint"] is True

    code, _out = _start(monkeypatch, capsys, "plate1", sha)
    assert code is None and len(printer.sent()) == 2
    assert "--reprint" in printer.sent()[1]


def test_stale_or_foreign_failure_record_does_not_fail_current_start(world, printer, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    code, _out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code is None and _assigned()["plate2"]["state"] == "started"

    for stale in (
        {"multipart_plan_id": PLAN_ID, "part_id": "plate2", "printer_id": "u1-a",
         "success": False, "started_at": "2020-01-01T00:00:00Z"},
        {"multipart_plan_id": PLAN_ID, "part_id": "plate2", "printer_id": "ad5x-a",
         "success": False, "started_at": print_records.utc_now()},
        {"multipart_plan_id": PLAN_ID, "part_id": "plate2", "printer": "U1 B",
         "success": False, "started_at": print_records.utc_now()},
        {"multipart_plan_id": PLAN_ID, "part_id": "plate2", "printer_id": "u1-a",
         "success": False},
        {"multipart_plan_id": PLAN_ID, "part_id": "plate2",
         "success": False, "started_at": print_records.utc_now()},
    ):
        print_records.update_multipart_plan(stale)
        assert _assigned()["plate2"]["state"] == "started"

    # A later print on the same printer, started well after this start's window, is not this start.
    later = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    print_records.update_multipart_plan({
        "multipart_plan_id": PLAN_ID, "part_id": "plate2", "printer_id": "u1-a",
        "success": False, "started_at": later, "completed_at": later,
    })
    assert _assigned()["plate2"]["state"] == "started"

    # A completion-only record (no started_at) is placed by its duration: one that began after
    # the start window, or has no usable duration, is not this start.
    for orphan in (
        {"completed_at": later, "print_duration_seconds": 600},
        {"completed_at": later},
        {"completed_at": print_records.utc_now(), "print_duration_seconds": 0},
        {"completed_at": print_records.utc_now(), "print_duration_seconds": 10 ** 7},
    ):
        print_records.update_multipart_plan({
            "multipart_plan_id": PLAN_ID, "part_id": "plate2", "printer_id": "u1-a",
            "success": False, **orphan,
        })
        assert _assigned()["plate2"]["state"] == "started"

    # A long print that began inside the window and failed hours later, with no started_at,
    # is still this start's failure (see the next test).

    print_records.update_multipart_plan({
        "multipart_plan_id": PLAN_ID, "part_id": "plate2", "printer_id": "u1-a",
        "success": False, "started_at": print_records.utc_now(),
    })
    assert _assigned()["plate2"]["state"] == "print_failed"
    assert _assigned()["plate2"]["approval"] == "pending"


def test_long_print_completion_only_failure_record_still_fails_its_plate(world, printer, monkeypatch, capsys):
    """A completion-only record from a print that ran hours is bounded by when it began (#2145)."""
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    code, _out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code is None and _assigned()["plate2"]["state"] == "started"

    done = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    print_records.update_multipart_plan({
        "multipart_plan_id": PLAN_ID, "part_id": "plate2", "printer_id": "u1-a",
        "success": False, "completed_at": done, "print_duration_seconds": 2 * 3600 - 30,
    })
    assert _assigned()["plate2"]["state"] == "print_failed"
    assert _assigned()["plate2"]["approval"] == "pending"


def test_approval_used_is_false_when_the_launch_database_cannot_be_opened(tmp_path, monkeypatch):
    """The database can vanish or lock after is_file() passes; that is unknown, never an exception."""
    import sqlite3

    db = tmp_path / "launch.db"
    db.write_bytes(b"")
    monkeypatch.setenv("PRINT_HANDY_LAUNCH_DB", str(db))

    def refuse(*_a, **_k):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(print_next.sqlite3, "connect", refuse)
    job_path = tmp_path / "JOB.json"
    assert print_next.approval_used(job_path, {"approvals": []}, "abc123") is False
