"""#2037 slice 6: one plate of a recorded distribution moved to another printer.

Every move goes through the operator entry point, ``model_job distribution-plan
<plan> --reassign <plate>``, and every later step through ``--prepare`` and
``--start``. The split, the plan, the proposal, the prepared plates and the
starts are the real ones from the slice 4 and 5 tests. Only the printers' idle
check is replaced, so a test can take a printer offline or keep one busy.
"""
import json
from urllib.error import URLError

import pytest

from print_handy.runtime import plan_distribution, print_next, print_records
from tests.runtime import test_distribution_prepare_2037 as prepare_tests
from tests.runtime import test_distribution_start_2037 as start_tests
from tests.runtime.test_distribution_prepare_2037 import PLAN_ID, _assigned, _plan, _run
from tests.runtime.test_distribution_start_2037 import _prepared, _sha, _start

# The slice 4 tests' world and the slice 5 tests' stand-in print-now.
world = prepare_tests.world
printer = start_tests.printer


@pytest.fixture
def down(printer, monkeypatch):
    """Printers that are offline or busy; every other printer is idle. Each idle check is recorded."""
    states = {}

    def idle_check(printer_id=None):
        printer.checked.append(printer_id)
        state = states.get(printer_id)
        if state == "offline":
            raise URLError("connection refused")
        if state == "busy":
            raise RuntimeError("printer is not idle (printing)")

    monkeypatch.setattr(print_next, "live_idle_check", idle_check)
    return states


def _move(monkeypatch, capsys, plate):
    """Run --reassign; returns (exit code or None, stdout)."""
    try:
        out = _run(monkeypatch, capsys, "--reassign", plate)
    except SystemExit as exc:
        return exc.code, capsys.readouterr().out
    return None, out


def test_a_moved_plate_needs_its_own_preparation_and_a_fresh_confirmation_while_the_others_keep_theirs(
        world, printer, down, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    code, _out = _start(monkeypatch, capsys, "plate1", _sha("plate1"))
    assert code is None
    old_sha = _sha("plate3")
    before = _assigned()
    # Plate 1 is printing on AD5X A, and U1 B has gone offline.
    down.update({"ad5x-a": "busy", "u1-b": "offline"})
    code, out = _move(monkeypatch, capsys, "plate3")
    assert code is None, code
    assert out.splitlines()[0] == (
        f"Moved plate3 of plan {PLAN_ID} from U1 B to U1 A. Nothing is sliced, uploaded or started. "
        "It needs --prepare and then its own --start with a fresh bed-clear confirmation.")
    after = _assigned()
    moved = after["plate3"]
    # U1 A holds the white PLA on tool 2; scale and part membership are unchanged.
    assert (moved["printer_id"], moved["tool"], moved["approval"], moved["state"]) == (
        "u1-a", 2, "fresh_required", "proposed")
    assert moved["reassigned_from"] == "u1-b" and moved["replaced"] == {"printer_id": "u1-b", "state": "prepared"}
    assert "artifact" not in moved and "start" not in moved
    assert (moved["scale"], moved["part_keys"]) == (before["plate3"]["scale"], before["plate3"]["part_keys"])
    # The printing plate keeps its start record and the prepared plate keeps its G-code.
    for plate in ("plate1", "plate2"):
        assert {k: v for k, v in after[plate].items() if k not in ("assignment_digest", "artifact")} == {
            k: v for k, v in before[plate].items() if k not in ("assignment_digest", "artifact")}
        assert {k: v for k, v in after[plate]["artifact"].items() if k != "assignment_digest"} == {
            k: v for k, v in before[plate]["artifact"].items() if k != "assignment_digest"}
    shown = _run(monkeypatch, capsys, "--recorded")
    assert "Moved here from U1 B at" in shown and "needs a fresh bed-clear confirmation" in shown
    # Its old confirmation no longer starts anything, and nothing was sent to a printer.
    code, _out = _start(monkeypatch, capsys, "plate3", old_sha)
    assert str(code).startswith("REFUSED: plate3 cannot start: it is not prepared")
    assert len(printer.sent()) == 1
    # Prepare slices only the moved plate, for U1 A's profile and tool.
    world.slices.clear()
    out = _run(monkeypatch, capsys, "--prepare")
    assert out.splitlines()[0] == (f"Prepared the recorded distribution of plan {PLAN_ID}: 1 prepared, "
                                   "1 already prepared and not sliced again, 1 already sent to start and left alone.")
    assert [(s["model"], s["slot"]) for s in world.slices] == [("snapmaker.u1", 2)]
    assert _assigned()["plate1"] == after["plate1"]
    # Plate 2 starts with the confirmation it already had; plate 3 starts only with its new one.
    code, _out = _start(monkeypatch, capsys, "plate2", before["plate2"]["artifact"]["gcode_sha256"])
    assert code is None
    new_sha = _sha("plate3")
    assert new_sha != old_sha
    down["u1-a"] = "busy"  # plate 2 is printing there now
    code, out = _start(monkeypatch, capsys, "plate3", new_sha)
    assert code == 1 and json.loads(out)["detail"].startswith("REFUSED: fresh printer check failed")
    assert (_assigned()["plate3"]["state"], _assigned()["plate3"]["approval"]) == ("prepared", "pending")
    down.pop("u1-a")
    code, out = _start(monkeypatch, capsys, "plate3", new_sha)
    assert code is None and json.loads(out)["started"] is True
    assert printer.checked[-1] == "u1-a"
    assert printer.sent()[-1] == ["print-now", _assigned()["plate3"]["artifact"]["gcode"],
                                  "--bed-clear-sha256", new_sha, "--bed-clear-printer", "u1-a"]
    assert [row["approval"] for row in _assigned().values()] == ["approved"] * 3


def test_a_plate_that_was_sent_to_start_or_has_nowhere_to_go_is_not_moved(world, printer, down, monkeypatch,
                                                                          capsys):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a")
    code, _out = _start(monkeypatch, capsys, "plate1", _sha("plate1"))
    assert code is None
    before = _plan()
    code, _out = _move(monkeypatch, capsys, "plate1")
    assert code == ("REFUSED: plate1 was already sent to start on ad5x-a (state started); a plate sent to start "
                    "is never moved. If its print fails it can be moved then. Nothing recorded on the plan, "
                    "uploaded or started.")
    # Plate 2 is on U1 A; the only other printer is printing plate 1.
    down["ad5x-a"] = "busy"
    code, _out = _move(monkeypatch, capsys, "plate2")
    assert code.startswith("REFUSED: plate2 cannot move: no other available printer can take it (")
    assert "its assignment is unchanged" in code
    for plate, refusal in (("plate9", "plate9 is not a plate of the recorded proposal"),):
        code, _out = _move(monkeypatch, capsys, plate)
        assert code.startswith(f"REFUSED: {refusal}")
    assert _plan() == before and len(printer.sent()) == 1


def test_a_failed_print_can_move_after_partial_success_and_a_second_move_at_the_same_time_is_refused(
        world, printer, down, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    for plate in ("plate1", "plate2"):
        code, _out = _start(monkeypatch, capsys, plate, _sha(plate))
        assert code is None
    now = print_records.utc_now()
    done = {"multipart_plan_id": PLAN_ID, "part_id": "plate1", "success": True,
            "started_at": now, "completed_at": now}
    print_records.update_multipart_plan(done)
    print_records.update_multipart_plan({**done, "part_id": "plate2", "printer_id": "u1-a", "success": False})
    assert _assigned()["plate2"]["state"] == "print_failed"
    # A move made elsewhere while this one reads the printers wins; this one writes nothing.
    real_read = plan_distribution.read_printer
    raced = []

    def read_and_race(printer_id):
        if not raced:
            raced.append(printer_id)
            plan_distribution.reassign(PLAN_ID, "plate3", read=real_read)
        return real_read(printer_id)

    with pytest.raises(plan_distribution.DistributionError,
                       match="got a new proposal or move while the printers were read; nothing was moved"):
        plan_distribution.reassign(PLAN_ID, "plate2", read=read_and_race)
    rows = _assigned()
    assert rows["plate2"]["state"] == "print_failed" and rows["plate3"]["reassigned_from"] == "u1-b"
    # Plate 1 finished through the distribution, so the plan can still be moved and prepared.
    code, _out = _move(monkeypatch, capsys, "plate2")
    assert code is None, code
    moved = _assigned()["plate2"]
    assert moved["replaced"]["state"] == "print_failed" and moved["printer_id"] != "u1-a"
    out = _run(monkeypatch, capsys, "--prepare")
    assert out.splitlines()[0].startswith(f"Prepared the recorded distribution of plan {PLAN_ID}: 2 prepared")
    for plate in ("plate2", "plate3"):
        code, _out = _start(monkeypatch, capsys, plate, _sha(plate))
        assert code is None
        assert printer.checked[-1] == _assigned()[plate]["printer_id"]
    assert {p["id"] for p, _d in print_next.remaining_parts(_plan())} == {"plate2", "plate3"}
    assert len(printer.sent()) == 4


def test_a_move_names_other_plates_whose_printer_went_away_and_leaves_them_where_they_are(
        world, printer, down, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, "ad5x-a", "u1-a", "u1-b")
    before = _assigned()
    down.update({"u1-a": "offline", "u1-b": "offline"})
    code, out = _move(monkeypatch, capsys, "plate3")
    assert code is None, code
    rows = _assigned()
    assert rows["plate3"]["printer_id"] == "ad5x-a" and rows["plate2"]["printer_id"] == "u1-a"
    assert rows["plate2"]["artifact"]["gcode"] == before["plate2"]["artifact"]["gcode"]
    warning = ("Warning: plate2 is on U1 A, which cannot take it now (has an unknown busy state; "
               "is not ready: could not be reached "
            "(<urlopen error connection refused>)). Move it with --reassign plate2.")
    assert [line for line in out.splitlines() if line.startswith("Warning: ")] == [warning], out
    assert printer.sent() == []
