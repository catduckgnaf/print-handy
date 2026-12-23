"""#2230 section 7 (P34): a distribution keeps every part and copy it was approved for.

Every step goes through the operator entry point, ``model_job distribution-plan``, on the real
split, plan, proposal and prepared plates of the #2037 tests. Orca, print-now and the printers'
idle check are stand-ins, so no printer is contacted.
"""
import json
from pathlib import Path

import pytest

from print_handy.core import printer_geometry
from print_handy.runtime import print_next, print_records
from tests.runtime import test_distribution_prepare_2037 as prepare_tests
from tests.runtime import test_distribution_reassign_2037 as reassign_tests
from tests.runtime import test_distribution_start_2037 as start_tests
from tests.runtime.test_distribution_prepare_2037 import PLAN_ID, _assigned, _plan, _run, _sliced_split
from tests.runtime.test_distribution_reassign_2037 import _move
from tests.runtime.test_distribution_start_2037 import _prepared, _sha, _start

world = prepare_tests.world
printer = start_tests.printer
down = reassign_tests.down

ALL = ("ad5x-a", "u1-a", "u1-b")


def _path():
    return print_records.PLANS_DIR / f"{PLAN_ID}.json"


def _part(plan, plate):
    return next(p for p in plan["parts"] if p["id"] == plate)


def _change(edit):
    plan = _plan()
    edit(plan)
    _path().write_text(json.dumps(plan))


def _refused(monkeypatch, capsys, *args):
    """The refusal of one distribution-plan command, which must leave the plan as it was."""
    before = _path().read_bytes()
    with pytest.raises(SystemExit) as refused:
        _run(monkeypatch, capsys, *args)
    capsys.readouterr()
    assert str(refused.value).startswith("REFUSED: "), refused.value
    assert _path().read_bytes() == before
    return str(refused.value)


def _ended(plate, success=True, **data):
    now = print_records.utc_now()
    print_records.update_multipart_plan({"multipart_plan_id": PLAN_ID, "part_id": plate, "success": success,
                                         "started_at": now, "completed_at": now, **data})


def test_declining_a_proposal_leaves_the_project_printing_on_its_own_printer(world, printer, monkeypatch, capsys):
    world.roster(*ALL)
    _sliced_split(world, "ad5x-a")
    before = _path().read_bytes()
    assert "Plates across 3 printers" in _run(monkeypatch, capsys)  # shown, and not taken up
    for args in (("--prepare",), ("--reassign", "plate2"), ("--start", "plate2", "--bed-clear-sha256", "0" * 64)):
        assert "has no recorded distribution proposal" in _refused(monkeypatch, capsys, *args)
    assert _path().read_bytes() == before and world.slices == [] and printer.sent() == []
    # Every plate is still offered in turn on the printer it was laid out for.
    assert [p["id"] for p in print_records.remaining_plate_choices(_plan())] == ["plate1", "plate2", "plate3"]
    for plate in ("plate1", "plate2", "plate3"):
        assert print_next.resolve_next(_plan(), world.tmp / "archive", plate)["printer_id"] == "ad5x-a"


def test_a_plate_over_one_printers_bed_exclusion_fails_there_and_prints_only_after_an_explicit_move(
        world, printer, monkeypatch, capsys):
    resolve = printer_geometry.resolve_printer_geometry

    def with_exclusion(printer_id=None, adapter=None):
        geometry = resolve(printer_id, adapter)
        return {**geometry, "exclusions_mm": [[100, 100, 170, 170]]} if printer_id == "u1-b" else geometry

    monkeypatch.setattr(printer_geometry, "resolve_printer_geometry", with_exclusion)
    world.roster(*ALL)
    _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    owed = _plan()["distribution"]["manifest"]
    _run(monkeypatch, capsys, "--prepare")
    rows = _assigned()
    assert {p: (r["printer_id"], r["state"]) for p, r in rows.items()} == {
        "plate1": ("ad5x-a", "prepared"), "plate2": ("u1-a", "prepared"), "plate3": ("u1-b", "failed")}
    assert "does not fit U1 B" in rows["plate3"]["failure"] and "bed exclusion" in rows["plate3"]["failure"]
    assert "it is not prepared" in _refused(monkeypatch, capsys, "--start", "plate3", "--bed-clear-sha256", "0" * 64)
    assert _move(monkeypatch, capsys, "plate3")[0] is None
    _run(monkeypatch, capsys, "--prepare")
    moved = _assigned()["plate3"]
    assert moved["printer_id"] != "u1-b" and moved["state"] == "prepared"
    # The parts, copies and size are the ones first recorded.
    assert _plan()["distribution"]["manifest"] == owed and moved["scale"] == 100
    assert moved["part_keys"] == rows["plate3"]["part_keys"]


def test_three_printers_with_one_offline_and_a_material_on_another_tool(world, down, monkeypatch, capsys):
    world.roster(*ALL)
    _sliced_split(world, "ad5x-a")
    down["u1-b"] = "offline"
    out = json.loads(_run(monkeypatch, capsys, "--record", "--json"))["distribution"]["proposal"]
    # U1 A holds the white PLA on tool 2; the offline printer gets nothing and the reason is kept.
    assert {(a["printer_id"], a["tool"]) for a in out["assignments"]} == {("ad5x-a", 1), ("u1-a", 2)}
    gone = next(row for row in out["printers"] if row["printer_id"] == "u1-b")
    assert gone["available"] is False and "could not be reached" in "; ".join(gone["reasons"])
    # With the material gone from U1 A too, no split across printers is left and nothing is assigned.
    for slot in world.records["u1-a"]["filament_slots"].values():
        slot["material"] = "PETG"
    out = json.loads(_run(monkeypatch, capsys, "--record", "--json"))["distribution"]["proposal"]
    assert out["offered"] is False and out["assignments"] == [] and "Only AD5X A can take" in out["reason"]
    assert _assigned_or_none() == [None, None, None]


def _assigned_or_none():
    return [p.get("distribution_assignment") for p in _plan()["parts"]]


def test_a_printer_that_drops_off_after_preparing_starts_nothing_and_the_others_print(
        world, printer, down, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, *ALL)
    down["u1-a"] = "offline"
    code, out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code == 1 and "offline/unreachable" in json.loads(out)["detail"]
    row = _assigned()["plate2"]
    assert (row["state"], row["approval"], row["printer_id"]) == ("prepared", "pending", "u1-a")
    for plate in ("plate1", "plate3"):
        assert _start(monkeypatch, capsys, plate, _sha(plate))[0] is None
    assert [argv[argv.index("--bed-clear-printer") + 1] for argv in printer.sent()] == ["ad5x-a", "u1-b"]


def _drop(plan):
    plan["parts"] = [p for p in plan["parts"] if p["id"] != "plate3"]


def _repeat(plan):
    _part(plan, "plate2")["component_keys"] = _part(plan, "plate1")["component_keys"]


@pytest.mark.parametrize("edit, words", [(_drop, "missing"), (_repeat, "repeated or unknown")])
def test_a_plan_that_lost_or_repeats_a_part_gets_no_proposal(world, monkeypatch, capsys, edit, words):
    # Regression: a plate missing from the plan was left out of the proposal without a word.
    world.roster(*ALL)
    _sliced_split(world, "ad5x-a")
    _change(edit)
    refusal = _refused(monkeypatch, capsys, "--record")
    assert "does not hold every part of its split exactly once" in refusal and words in refusal


@pytest.mark.parametrize("copies", [0, -1, 1.5, "2", True, None])
def test_copies_that_are_not_a_whole_number_are_refused_not_read_as_one(world, monkeypatch, capsys, copies):
    world.roster(*ALL)
    _sliced_split(world, "ad5x-a")
    _change(lambda plan: _part(plan, "plate2").update(quantity=copies))
    assert "plate2 does not record a whole number of copies" in _refused(monkeypatch, capsys, "--record")


@pytest.mark.parametrize("edit, words", [
    (_drop, "plate3 is on the plan 0 times"),
    (lambda plan: plan["parts"].append(dict(_part(plan, "plate3"))), "plate3 is on the plan 2 times"),
    (lambda plan: _part(plan, "plate3").update(quantity=2), "plate3 asks for 2 copies, not the 1 recorded"),
    (lambda plan: _part(plan, "plate3").update(required=False), "plate3 is no longer a required plate"),
    (_repeat, "plate2 holds parts"),
    (lambda plan: plan["distribution"]["manifest"]["plates"].pop(), "expected parts and copies was changed"),
    (lambda plan: plan["distribution"].update(manifest=None), "expected parts and copies was changed"),
])
def test_a_plan_that_no_longer_matches_its_recorded_parts_and_copies_takes_no_step(
        world, printer, monkeypatch, capsys, edit, words):
    _prepared(world, monkeypatch, capsys, *ALL)
    sha = _sha("plate1")
    world.slices.clear()
    _change(edit)
    for args in (("--prepare",), ("--reassign", "plate1"), ("--settle", "plate1"),
                 ("--start", "plate1", "--bed-clear-sha256", sha)):
        assert words in _refused(monkeypatch, capsys, *args)
    assert world.slices == [] and printer.sent() == []
    assert words in _run(monkeypatch, capsys, "--recorded")


@pytest.mark.parametrize("edit", [
    lambda split: split.update(scale=0.9),
    lambda split: split["plates"].reverse(),
    lambda split: split.update(yaw_by_object={"2": 45.0}),
])
def test_a_split_resized_regrouped_or_turned_after_approval_is_never_sliced_for_another_printer(
        world, monkeypatch, capsys, edit):
    world.roster(*ALL)
    job_path = _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    job = json.loads(job_path.read_text())
    edit(job["full_size_split_plan"])
    job_path.write_text(json.dumps(job))
    _run(monkeypatch, capsys, "--prepare")
    rows = _assigned()
    for plate in ("plate2", "plate3"):
        assert rows[plate]["state"] == "failed" and "artifact" not in rows[plate], rows[plate]
    assert world.slices == []


def test_each_of_three_printers_gets_only_its_own_plate_and_a_stale_approval_starts_nothing(
        world, printer, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, *ALL)
    rows = _assigned()
    jobs = {plate: Path(row["artifact"]["job_json"]) for plate, row in rows.items()}
    assert len(set(jobs.values())) == 3
    assert {p: json.loads(j.read_text())["printer_id"] for p, j in jobs.items()} == {
        "plate1": "ad5x-a", "plate2": "u1-a", "plate3": "u1-b"}
    # Confirmed for another printer's bed.
    assert "confirmed clear on U1 B, but plate2 is prepared for U1 A" in _refused(
        monkeypatch, capsys, "--start", "plate2", "--bed-clear-sha256", _sha("plate2"), "--bed-clear-printer", "u1-b")
    # The prepared job was pointed at another printer after it was sliced.
    job = json.loads(jobs["plate2"].read_text())
    jobs["plate2"].write_text(json.dumps({**job, "printer_id": "u1-b"}))
    code, out = _start(monkeypatch, capsys, "plate2", _sha("plate2"))
    assert code is not None and "REFUSED" in f"{code}{out}"
    # The G-code was changed after it was approved.
    Path(rows["plate3"]["artifact"]["gcode"]).write_text("; another file\n")
    assert "G-code changed after it was verified" in _refused(
        monkeypatch, capsys, "--start", "plate3", "--bed-clear-sha256", _sha("plate3"))
    assert printer.sent() == []


@pytest.mark.parametrize("option", [("--settle", "plate2"), ("--prepare",), ("--recorded",)])
def test_a_named_bed_goes_only_with_a_start(world, monkeypatch, capsys, option):
    world.roster(*ALL)
    _sliced_split(world, "ad5x-a")
    assert "only goes with --start" in _refused(monkeypatch, capsys, *option, "--bed-clear-printer", "u1-a")


def test_only_finished_copies_count_and_the_project_completes_when_every_recorded_copy_has(
        world, printer, monkeypatch, capsys):
    world.roster(*ALL)
    _sliced_split(world, "ad5x-a")
    _change(lambda plan: _part(plan, "plate2").update(quantity=2))
    _run(monkeypatch, capsys, "--record")
    _run(monkeypatch, capsys, "--prepare")

    def counted():
        shown = json.loads(_run(monkeypatch, capsys, "--recorded", "--json"))
        assert shown["problems"] == []
        return {row["plate_id"]: (row["completed"], row["copies"], row["state"]) for row in shown["progress"]}

    for plate in ("plate1", "plate2", "plate3"):
        assert _start(monkeypatch, capsys, plate, _sha(plate))[0] is None
    _ended("plate1", success=False, printer_id="ad5x-a")  # canceled at the printer
    _ended("plate2")
    _ended("plate3", success=None, printer_id="u1-b")  # its end was never understood
    assert counted() == {"plate1": (0, 1, "print_failed"), "plate2": (1, 2, "prepared"),
                         "plate3": (0, 1, "started")}
    assert "Copies finished: 1 of 4." in _run(monkeypatch, capsys, "--recorded")
    # Copy 2 is canceled: copy 1 still counts, copy 2 does not.
    assert _start(monkeypatch, capsys, "plate2", _sha("plate2"))[0] is None
    _ended("plate2", success=False, printer_id="u1-a")
    assert counted()["plate2"] == (1, 2, "print_failed") and not print_records.plan_is_complete(PLAN_ID)
    for n, plate in enumerate(("plate1", "plate2", "plate3")):
        _ended(plate, started_at=f"2026-12-23T1{n}:00:00Z")
    assert {row[2] for row in counted().values()} == {"completed"}
    assert print_records.plan_is_complete(PLAN_ID)
    # Regression: a plan that lost a recorded plate read as complete without it.
    _change(_drop)
    assert not print_records.plan_is_complete(PLAN_ID)


def test_a_proposal_recorded_before_the_manifest_still_prepares_and_starts(world, printer, monkeypatch, capsys):
    _prepared(world, monkeypatch, capsys, *ALL)
    _change(lambda plan: plan["distribution"].pop("manifest"))
    assert _start(monkeypatch, capsys, "plate2", _sha("plate2"))[0] is None
    assert _move(monkeypatch, capsys, "plate3")[0] is None
    assert "Copies finished" not in _run(monkeypatch, capsys, "--recorded")
