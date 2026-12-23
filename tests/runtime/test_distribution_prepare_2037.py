"""#2037 slice 4: each plate of a recorded distribution prepared for its assigned printer.

Every test goes through the operator entry point, ``model_job distribution-plan
<plan> --prepare``. The split job is a real synthetic 3MF sliced through the
real full-size split path, recorded as a plan by the production split-plan
writer and distributed by the real proposal. Only Orca and its offline G-code
check are faked, as the split slicing tests do, and the printers' idle check
is replaced so no printer is contacted.
"""
import copy
import json
import sys
import threading
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.core import orca_adapter, printer_geometry, printer_state, source_colors, split_fit
from print_handy.gcode.artifact import file_sha256
from print_handy.intake import fit_flow
from print_handy.jobs import cli as jobs_cli
from print_handy.jobs import filament, store
from print_handy.jobs import slice as jobs_slice
from print_handy.runtime import distribution_prepare, plan_distribution, print_next, print_records
from tests.pipeline.test_plate_merge import _source

PLAN_ID = "intake-shelf"
ASSIGNED = plan_distribution.ASSIGNMENT_KEY
HEADER = 'discord:\n  chat_id: "111"\nprinters:\n'
ENTRIES = {
    "ad5x-a": "  - id: ad5x-a\n    name: AD5X A\n    model: flashforge.ad5x\n    moonraker_url: http://192.0.2.21:7125\n",
    "u1-a": "  - id: u1-a\n    name: U1 A\n    model: snapmaker.u1\n    moonraker_url: http://192.0.2.11:7125\n",
    "u1-b": "  - id: u1-b\n    name: U1 B\n    model: snapmaker.u1\n    moonraker_url: http://192.0.2.12:7125\n",
}


def _record(bed, white_slot="1"):
    other = "2" if white_slot == "1" else "1"
    return {"bed_mm": [bed, bed], "max_print_height_mm": bed, "nozzle": {"diameter_mm": 0.4, "type": "stock"},
            "spool": {"spoolman_id": 10, "name": "white", "material": "PLA", "color_code": "FFFFFF",
                      "diameter_mm": 1.75, "density": 1.24},
            "filament_slots": {white_slot: {"spoolman_id": 10, "color": "white", "material": "PLA", "hex": "FFFFFF",
                                            "physical_color_verified": True},
                               other: {"spoolman_id": 11, "color": "black", "material": "PETG", "hex": "000000",
                                       "physical_color_verified": True}}}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A roster, hardware records, a faked Orca and a vault for plans; every printer contact is refused."""
    monkeypatch.setattr(print_records, "PLANS_DIR", tmp_path / "Plans")
    # U1 A holds the white PLA on tool 2, so its plates must be sliced for tool 2.
    records = {"ad5x-a": _record(220), "u1-a": _record(270, white_slot="2"), "u1-b": _record(270)}
    slices, contacts = [], []

    def roster(*ids, extra=""):
        local = tmp_path / "local.yaml"
        local.write_text(HEADER + "".join(ENTRIES[i] for i in ids) + extra)
        data = settings.load(home=settings.HOME, local=local, environ={})
        monkeypatch.setattr(settings, "current", lambda: data)

    def fake_orca(plate, folder, state, brim=None, **kwargs):
        selection = (kwargs.get("color_decisions") or {}).get("selection") or {}
        slot = kwargs.get("filament_slot") or selection["slot"]
        slices.append({"model": kwargs["adapter"].key, "bed": state["bed_mm"][0], "slot": slot,
                       "plate": Path(plate).name})
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        out = folder / "plate_1.gcode"
        out.write_text(f"; estimated printing time (normal mode) = 1h 0m 0s\nT{slot - 1}\nG1 X1 Y1 Z0.2\n")
        return out, {"tool_mapping": {str(slot - 1): slot}, "temperatures": {"nozzle": 210, "bed": 60}}, []

    def refuse(*args, **kwargs):
        contacts.append(args)
        raise AssertionError("preparing must not contact, upload to or start a printer")

    monkeypatch.setattr(printer_state, "load", lambda printer_id=None: copy.deepcopy(records[printer_id]))
    monkeypatch.setattr(orca_adapter, "slice_model", fake_orca)
    monkeypatch.setattr(jobs_slice, "finalize_multicolor", lambda *a, **k: None)
    monkeypatch.setattr(jobs_slice, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(jobs_slice, "_recipe_changed", lambda *a, **k: False)
    monkeypatch.setattr(print_next, "live_idle_check", lambda printer_id=None: None)
    return type("World", (), {"tmp": tmp_path, "roster": staticmethod(roster), "records": records,
                              "slices": slices, "contacts": contacts, "refuse": staticmethod(refuse)})


def _sliced_split(world, printer_id, count=3):
    """A three-plate full-size split, approved and sliced for ``printer_id``, and its plan."""
    folder = world.tmp / "archive" / f"shelf-{printer_id}"
    folder.mkdir(parents=True)
    source = folder / "shelf.3mf"
    _source(source, {str(i): (150, 150, 20) for i in range(1, count + 1)}, [[str(i) for i in range(1, count + 1)]])
    manifest = source_colors.inventory(source)
    adapter = store._job_adapter({"printer_id": printer_id})
    geometry = printer_geometry.resolve_printer_geometry(printer_id, adapter)
    plan = split_fit.split_plan_100(source, bed=tuple(geometry["bed_mm"]))
    assert plan is not None and len(plan["plates"]) == count
    selection = filament.resolve_filament_selection(
        world.records[printer_id], {"slot": 1, "material": "PLA", "color": "white"}, adapter=adapter)
    decisions = {"schema": "part_slots_v1", "mode": "single_color", "source_sha256": manifest["source_sha256"],
                 "selection": selection}
    plan["binding"] = printer_geometry.build_split_plan_binding(
        plan, geometry, manifest["source_sha256"], [p["key"] for p in manifest["parts"]], decisions)
    job_path = folder / "JOB.json"
    job_path.write_text(json.dumps({
        "printer_id": printer_id, "title": "Shelf", "downloaded_file": str(source), "audit": {"plates": 1},
        "printer_model": adapter.key, "color_decisions": decisions, "scale": 1.0, "plate_mode": "separate",
        "full_size_split_plan": plan,
        "slice_approval": {"approved": True, "scale": 1.0, "plates": plan["plates"], "printer_id": printer_id}}))
    gcodes = jobs_slice.slice_job(job_path)
    fit_flow.write_split_plan(job_path, json.loads(job_path.read_text()), manifest, gcodes, PLAN_ID)
    world.slices.clear()
    return job_path


def _run(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["model_job", "distribution-plan", PLAN_ID, *args])
    jobs_cli.main()
    return capsys.readouterr().out


def _plan():
    return json.loads((print_records.PLANS_DIR / f"{PLAN_ID}.json").read_text())


def _assigned():
    return {p["id"]: p[ASSIGNED] for p in _plan()["parts"]}


def _complete(part_id):
    # By id only: every split plate's G-code is named plate_1.gcode in its own folder.
    print_records.update_multipart_plan({
        "multipart_plan_id": PLAN_ID, "part_id": part_id, "success": True,
        "started_at": "2026-12-09T10:00:00Z", "completed_at": "2026-12-09T11:00:00Z"})
    left = {str(p["id"]) for p, _done in print_next.remaining_parts(_plan())}
    assert left == {"plate1", "plate2", "plate3"} - {part_id}


def _tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


# The plates were laid out on the AD5X's 220 mm bed; each U1 has a 270 mm bed.
@pytest.mark.parametrize("ids, expected", [
    (("ad5x-a", "u1-a"), {"plate1": "ad5x-a", "plate2": "u1-a", "plate3": "ad5x-a"}),
    (("ad5x-a", "u1-a", "u1-b"), {"plate1": "ad5x-a", "plate2": "u1-a", "plate3": "u1-b"}),
])
def test_each_plate_is_checked_and_sliced_for_its_own_printer(world, monkeypatch, capsys, ids, expected):
    world.roster(*ids)
    job_path = _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    assert {pid: row["printer_id"] for pid, row in _assigned().items()} == expected
    before = _tree(world.tmp)
    monkeypatch.setattr(print_next, "live_idle_check", world.refuse)
    out = json.loads(_run(monkeypatch, capsys, "--prepare", "--json"))
    assert sorted(out["prepared"]) == ["plate1", "plate2", "plate3"] and out["failed"] == [] == out["kept"]

    assigned = _assigned()
    tools = {"ad5x-a": 1, "u1-a": 2, "u1-b": 1}
    for pid, row in assigned.items():
        art = row["artifact"]
        assert row["state"] == "prepared" and row["approval"] == "pending" and "failure" not in row
        assert (art["printer_id"], art["tool"]) == (expected[pid], tools[expected[pid]])
        assert art["profile"] == row["profile"] and art["assignment_digest"] == row["assignment_digest"]
        assert file_sha256(Path(art["gcode"])) == art["gcode_sha256"]
        assert store.unverified_artifact(json.loads(Path(art["job_json"]).read_text())) is None
    stays = [pid for pid in expected if expected[pid] == "ad5x-a"]
    moves = [pid for pid in expected if expected[pid] != "ad5x-a"]
    # A plate laid out on the AD5X keeps its own verified slice and is not sliced again.
    for pid in stays:
        art = assigned[pid]["artifact"]
        assert art["sliced"] is False and Path(art["job_json"]) == job_path
        assert art["gcode"] == next(p["gcode_path"] for p in _plan()["parts"] if p["id"] == pid)
    # Every other plate was checked on its printer's own geometry and sliced alone for it, with its tool.
    assert all(assigned[pid]["artifact"]["check"] == "split_plan_placements_on_destination_geometry"
               and assigned[pid]["artifact"]["sliced"] is True for pid in moves)
    assert sorted((s["model"], s["bed"], s["slot"], s["plate"]) for s in world.slices) == sorted(
        ("snapmaker.u1", 270.0, tools[expected[p]], f"full_size_split_{p[-1]}.3mf") for p in moves)
    for pid in moves:
        dest = json.loads(Path(assigned[pid]["artifact"]["job_json"]).read_text())
        assert dest["printer_id"] == expected[pid] and dest["distribution_plates"] == [int(pid[-1])]
        assert [row["plate_id"] for row in dest["derived_plates"]] == [int(pid[-1])]
        assert "slice_approval" not in dest
    # Nothing contacted a printer; only the plan and the new plate jobs changed; the start targets stay.
    assert world.contacts == []
    after = _tree(world.tmp)
    changed = {name for name in after if after[name] != before.get(name)}
    assert all(name == f"Plans/{PLAN_ID}.json" or "/distribution/" in name for name in changed)
    assert after[str(job_path.relative_to(world.tmp))] == before[str(job_path.relative_to(world.tmp))]
    old = json.loads(before[f"Plans/{PLAN_ID}.json"])["parts"]
    assert [(p["job_json"], p["gcode_path"]) for p in _plan()["parts"]] == [(p["job_json"], p["gcode_path"])
                                                                           for p in old]


def test_a_plate_that_fails_its_destination_is_failed_and_the_others_are_prepared(world, monkeypatch, capsys):
    # U1 B's record says 270 mm of height, but its configured build volume holds 15 mm:
    # the destination check uses the configured geometry and the 20 mm plate fails it.
    world.roster("ad5x-a", "u1-a", "u1-b", extra="    max_print_height_mm: 15\n")
    _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    out = _run(monkeypatch, capsys, "--prepare")
    assert "2 prepared, 1 failed." in out
    assigned = _assigned()
    assert {pid: row["state"] for pid, row in assigned.items()} == {
        "plate1": "prepared", "plate2": "prepared", "plate3": "failed"}
    failed = assigned["plate3"]
    assert failed["printer_id"] == "u1-b" and failed["approval"] == "pending" and "artifact" not in failed
    assert failed["failure"] == "it does not fit U1 B: height 20.000000 exceeds 15 mm"
    # Never moved to another printer, rescaled or re-split: only plate 2 was sliced, for U1 A.
    assert [(s["model"], s["plate"]) for s in world.slices] == [("snapmaker.u1", "full_size_split_2.3mf")]
    lines = out.splitlines()
    assert lines[0] == "Prepared the recorded distribution of plan intake-shelf: 2 prepared, 1 failed."
    assert lines[3] == ("Prepared plates are sliced on disk only: nothing is uploaded or started, "
                        "and no approval is given.")
    sha = {pid: row["artifact"]["gcode_sha256"] for pid, row in assigned.items() if "artifact" in row}
    assert lines[6] == ("  Prepared: plate_1.gcode, its own slice, laid out for AD5X A. Start it with "
                        f"--start plate1 --bed-clear-sha256 {sha['plate1']} --bed-clear-printer ad5x-a once its bed is clear.")
    assert lines[8] == ("  Prepared: plate_1.gcode, sliced for U1 A. Start it with "
                        f"--start plate2 --bed-clear-sha256 {sha['plate2']} --bed-clear-printer u1-a once its bed is clear.")
    assert lines[10] == "  Failed: it does not fit U1 B: height 20.000000 exceeds 15 mm."

    assert _run(monkeypatch, capsys, "--recorded").splitlines() == lines[1:]


def test_a_destination_job_that_cannot_be_written_fails_its_plate_and_the_others_are_prepared(
        world, monkeypatch, capsys):
    world.roster("ad5x-a", "u1-a", "u1-b")
    _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    write_job = store.write_job

    def full_disk(folder, job):
        if Path(folder).name.endswith("u1-a"):
            raise OSError(28, "No space left on device")
        return write_job(folder, job)

    monkeypatch.setattr(store, "write_job", full_disk)
    out = _run(monkeypatch, capsys, "--prepare")
    assert "2 prepared, 1 failed." in out
    assigned = _assigned()
    assert {pid: row["state"] for pid, row in assigned.items()} == {
        "plate1": "prepared", "plate2": "failed", "plate3": "prepared"}
    failed = assigned["plate2"]
    assert failed["printer_id"] == "u1-a" and failed["approval"] == "pending" and "artifact" not in failed
    assert failed["failure"] == "its job for U1 A could not be written ([Errno 28] No space left on device)"
    # The plate after the failed one was still sliced, for its own printer.
    assert [s["plate"] for s in world.slices] == ["full_size_split_3.3mf"]


def test_a_destination_binding_that_cannot_be_built_fails_its_plate_and_the_others_are_prepared(
        world, monkeypatch, capsys):
    world.roster("ad5x-a", "u1-a", "u1-b")
    _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    build = printer_geometry.build_split_plan_binding
    calls = []

    def refuse_first(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise ValueError("split plan binding refused")
        return build(*args, **kwargs)

    monkeypatch.setattr(printer_geometry, "build_split_plan_binding", refuse_first)
    out = _run(monkeypatch, capsys, "--prepare")
    assert "2 prepared, 1 failed." in out
    assigned = _assigned()
    assert {pid: row["state"] for pid, row in assigned.items()} == {
        "plate1": "prepared", "plate2": "failed", "plate3": "prepared"}
    assert assigned["plate2"]["failure"] == "its split plan cannot be bound for U1 A: split plan binding refused"
    assert "artifact" not in assigned["plate2"] and assigned["plate2"]["approval"] == "pending"
    assert [s["plate"] for s in world.slices] == ["full_size_split_3.3mf"]


def test_a_rerun_keeps_prepared_plates_and_a_new_proposal_drops_their_binding(world, monkeypatch, capsys):
    world.roster("ad5x-a", "u1-a")
    _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    out = _run(monkeypatch, capsys, "--recorded")
    assert out.count("  Proposed: not prepared yet.") == 3
    _run(monkeypatch, capsys, "--prepare")
    first = _assigned()
    assert [s["plate"] for s in world.slices] == ["full_size_split_2.3mf"]

    out = _run(monkeypatch, capsys, "--prepare")
    assert "3 already prepared and not sliced again." in out
    assert len(world.slices) == 1 and _assigned() == first

    # A changed G-code is no longer the prepared artifact: only that plate is sliced again.
    Path(first["plate2"]["artifact"]["gcode"]).write_text("; changed\n")
    out = _run(monkeypatch, capsys, "--prepare")
    assert "1 prepared, 2 already prepared and not sliced again." in out
    assert [s["plate"] for s in world.slices] == ["full_size_split_2.3mf"] * 2
    assert _assigned()["plate2"]["artifact"]["gcode_sha256"] == first["plate2"]["artifact"]["gcode_sha256"]

    # A fresh proposal replaces the assignments: the old artifact bindings go with them.
    _run(monkeypatch, capsys, "--record")
    assert all(row["state"] == "proposed" and "artifact" not in row for row in _assigned().values())


def test_a_stale_record_is_refused_before_anything_is_sliced(world, monkeypatch, capsys):
    world.roster("ad5x-a", "u1-a")
    _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    plan = _plan()
    plan["parts"][0][ASSIGNED]["printer_id"] = "u1-a"
    (print_records.PLANS_DIR / f"{PLAN_ID}.json").write_text(json.dumps(plan))
    with pytest.raises(SystemExit) as refused:
        _run(monkeypatch, capsys, "--prepare")
    assert str(refused.value) == (
        f"REFUSED: plan {PLAN_ID} changed since the proposal was recorded: plate1's recorded printer does not "
        "match the proposal; ask for a fresh proposal. Nothing recorded on the plan, uploaded, started or approved.")

    _run(monkeypatch, capsys, "--record")
    _complete("plate1")
    with pytest.raises(SystemExit) as refused:
        _run(monkeypatch, capsys, "--prepare")
    assert str(refused.value) == (
        f"REFUSED: plan {PLAN_ID} changed since the proposal was recorded: plate1 is no longer left to print; "
        "ask for a fresh proposal. Nothing recorded on the plan, uploaded, started or approved.")
    assert world.slices == [] and all(row["state"] == "proposed" for row in _assigned().values())


def test_a_plate_that_completes_while_plates_are_sliced_binds_nothing(world, monkeypatch, capsys):
    world.roster("ad5x-a", "u1-a")
    _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    real = jobs_slice.slice_job

    def slice_then_complete(job_path, **kwargs):
        made = real(job_path, **kwargs)
        _complete("plate3")
        return made

    monkeypatch.setattr(jobs_slice, "slice_job", slice_then_complete)
    with pytest.raises(SystemExit) as refused:
        _run(monkeypatch, capsys, "--prepare")
    assert str(refused.value).startswith(
        f"REFUSED: plan {PLAN_ID} changed while its plates were prepared: plate3 is no longer left to print")
    assert all(row["state"] == "proposed" and "artifact" not in row for row in _assigned().values())


def test_concurrent_prepare_runs_use_isolated_folders_and_preserve_bound_artifact(world, monkeypatch, capsys):
    world.roster("ad5x-a", "u1-a")
    _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    real_slice = orca_adapter.slice_model
    barrier = threading.Barrier(2, timeout=10)
    folders = []
    folders_lock = threading.Lock()

    def overlapping_slice(plate, folder, state, brim=None, **kwargs):
        with folders_lock:
            folders.append(Path(folder))
        barrier.wait()
        return real_slice(plate, folder, state, brim=brim, **kwargs)

    monkeypatch.setattr(orca_adapter, "slice_model", overlapping_slice)
    results, errors = [], []

    def worker():
        try:
            results.append(distribution_prepare.prepare(PLAN_ID))
        except BaseException as exc:  # capture thread failures to re-assert on main thread
            errors.append(exc)

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert errors == [] and len(results) == 2
    assert len(folders) == 2 and len({folder.parents[3] for folder in folders}) == 2
    assert all(folder.parents[2].name == "plate2-u1-a" for folder in folders)
    assert all((folder.parents[2] / "JOB.json").is_file() and (folder / "plate_1.gcode").is_file() for folder in folders)
    outcomes = [outcome for _, outcome in results]
    assert sorted(outcomes, key=lambda o: len(o["prepared"])) == [
        {"prepared": [], "kept": ["plate1", "plate2", "plate3"], "failed": [], "started": []},
        {"prepared": ["plate1", "plate2", "plate3"], "kept": [], "failed": [], "started": []},
    ]
    art = _assigned()["plate2"]["artifact"]
    assert store.unverified_artifact(json.loads(Path(art["job_json"]).read_text())) is None
    assert file_sha256(Path(art["gcode"])) == art["gcode_sha256"]


def test_a_plate_kept_on_its_own_printer_is_never_bound_to_a_tool_its_g_code_was_not_sliced_for(
        world, monkeypatch, capsys):
    # Regression: a plate kept on the printer it was laid out for was bound to the proposal's tool
    # (the lowest slot holding its material) while its own G-code was sliced for another slot.
    world.roster("ad5x-a", "u1-b")
    _sliced_split(world, "ad5x-a")  # sliced for slot 1, the white PLA
    world.records["ad5x-a"] = _record(220, white_slot="2")  # the spools were swapped since
    _run(monkeypatch, capsys, "--record")
    out = json.loads(_run(monkeypatch, capsys, "--prepare", "--json"))
    rows = _assigned()
    own = [pid for pid, row in rows.items() if row["printer_id"] == "ad5x-a"]
    assert own and all(rows[pid]["tool"] == 2 for pid in own)
    for pid in own:
        assert rows[pid]["state"] == "failed" and "artifact" not in rows[pid]
        assert "sliced for tool 1" in rows[pid]["failure"] and "re-slice it" in rows[pid]["failure"]
    assert sorted(out["failed"]) == sorted(own)
    # Nor does the next-plate path start that G-code from its old tool: the failed plate is not
    # offered, named or bare, until --prepare passes.
    plan, archive = _plan(), world.tmp / "archive"
    offered = [p["id"] for p in print_records.remaining_plate_choices(plan)]
    for pid in own:
        assert pid not in offered
        with pytest.raises(print_next.NextPlateError, match="could not be prepared for AD5X A: its own slice"):
            print_next.resolve_next(plan, archive=archive, part_id=pid)
    try:
        bare = print_next.resolve_next(plan, archive=archive)
    except print_next.NextPlateError:
        bare = None
    assert bare is None or bare["part_id"] not in own
    # The plate sliced afresh for U1 B is bound to the tool its new G-code prints from.
    for row in rows.values():
        if row["state"] == "prepared":
            assert row["printer_id"] == "u1-b" and row["artifact"]["sliced"] is True
            text = Path(row["artifact"]["gcode"]).read_text().splitlines()
            assert f"T{row['tool'] - 1}" in text


def test_a_plate_kept_on_its_own_printer_is_not_started_from_next_plate_before_prepare_checks_its_tool(
        world, monkeypatch, capsys):
    # Regression: a recorded but unprepared plate kept on its own printer was offered by the next-plate
    # path, so /print-next could start G-code that --prepare had not yet checked against its assigned tool.
    world.roster("ad5x-a", "u1-b")
    _sliced_split(world, "ad5x-a")
    _run(monkeypatch, capsys, "--record")
    rows = _assigned()
    own = [pid for pid, row in rows.items() if row["printer_id"] == "ad5x-a"]
    assert own and all(rows[pid]["state"] == "proposed" for pid in own)
    plan, archive = _plan(), world.tmp / "archive"
    offered = [p["id"] for p in print_records.remaining_plate_choices(plan)]
    for pid in own:
        assert pid not in offered
        with pytest.raises(print_next.NextPlateError, match="not prepared yet.*--prepare before starting it"):
            print_next.resolve_next(plan, archive=archive, part_id=pid)
    try:
        bare = print_next.resolve_next(plan, archive=archive)
    except print_next.NextPlateError:
        bare = None
    assert bare is None or bare["part_id"] not in own
    # Once --prepare has checked it, the plate is offered on its own printer again.
    _run(monkeypatch, capsys, "--prepare")
    assert all(_assigned()[pid]["state"] == "prepared" for pid in own)
    offered = [p["id"] for p in print_records.remaining_plate_choices(_plan())]
    assert all(pid in offered for pid in own)
