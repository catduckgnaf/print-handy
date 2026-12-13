"""Baseline characterization for U1 records captured with filament slots only.

These are public, procedural substitutes for private production archives. They
keep the important route facts (multiple source parts, a single selected U1
slot, merged multi-tool slicing, and the saved full-size split guard) without
redistributing source models, user data, spool identifiers, or archived jobs.
An anonymized hash-only manifest records original source, layout, job, and
stage fingerprints in ``tests/pipeline/fixtures/u1_archive_fingerprints.json``.
The tests characterize baseline behavior; they do not claim a physical print.
"""
import json

import pytest

from print_handy.core import model_job, orca_adapter, source_colors, split_fit
from print_handy.core.slice_refusal import SliceRefusal
from print_handy.jobs import filament as jobs_filament
from print_handy.jobs import slice as jobs_slice
from tests.pipeline.test_generic_runtime import use_model
from tests.pipeline.test_plate_merge import STATE, _job, _source, _closed_box


def _slots_only_state():
    complete = json.loads(STATE.read_text())
    return {"filament_slots": complete["filament_slots"]}


def _coffee_split_case(tmp_path, monkeypatch):
    """A sanitized seven-part source and valid bound plan, without hardware facts."""
    adapter = use_model(monkeypatch, "snapmaker.u1")
    source = tmp_path / "sanitized-coffee-clip.3mf"
    _source(source, {str(i): (100, 100, 12) for i in range(1, 8)},
            [[str(i) for i in range(1, 8)]], mesh_factory=_closed_box)
    manifest = source_colors.inventory(source)
    full_state = json.loads(STATE.read_text())
    slot = 4
    selection = jobs_filament.resolve_filament_selection(
        full_state, dict(full_state["filament_slots"][str(slot)], slot=slot))
    decisions = {
        "schema": "part_slots_v1", "mode": "single_color",
        "source_sha256": manifest["source_sha256"], "selection": selection,
    }
    plan = split_fit.split_plan_100(source, bed=(270, 270, 270))
    assert plan is not None and plan.get("scale", 1.0) == 1.0

    from print_handy.core.printer_geometry import (
        build_split_plan_binding, resolve_printer_geometry,
    )
    printer_id = jobs_slice._job_printer_id({})
    bound_adapter = jobs_slice._job_adapter({})
    geometry = resolve_printer_geometry(printer_id, bound_adapter)
    plan["binding"] = build_split_plan_binding(
        plan, geometry, manifest["source_sha256"],
        [part["key"] for part in manifest["parts"]], decisions)
    job = {
        "downloaded_file": str(source),
        "audit": {"plates": 1},
        "printer_model": adapter.key,
        "color_decisions": decisions,
        "full_size_split_plan": plan,
        "slice_approval": {"approved": True, "scale": 1.0, "plates": plan["plates"]},
    }
    job_path = tmp_path / "JOB.json"
    job_path.write_text(json.dumps(job))
    return source, manifest, decisions, plan, job, job_path


@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        ("nozzle", "nozzle diameter"),
        ("both", "nozzle diameter"),
    ],
)
def test_saved_coffee_split_stops_at_the_missing_hardware_guard(
        tmp_path, monkeypatch, missing, expected):
    """Exercise each full-size U1 split guard before any geometry export or Orca call."""
    _, manifest, decisions, _, job, job_path = _coffee_split_case(tmp_path, monkeypatch)
    state = _slots_only_state()
    if missing == "nozzle":
        state["spool"] = {"material": "PLA", "spoolman_id": 99}
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: state)
    monkeypatch.setattr(jobs_slice.printer_state, "load", lambda *a, **k: state)

    submitted = []
    def reject_submission(*args, **kwargs):
        submitted.append((args, kwargs))
        raise AssertionError("the full-size split guards must stop before a slicer submission")
    monkeypatch.setattr(orca_adapter.subprocess, "run", reject_submission)

    with pytest.raises(SliceRefusal) as caught:
        jobs_slice.slice_job(job_path)

    assert expected in str(caught.value)
    # The selected toolhead's filament record supplies the spool (#2118); the global
    # active-spool pointer is never a precondition, so it is never named in the refusal.
    assert "active spool" not in str(caught.value)
    assert submitted == []
    saved = json.loads(job_path.read_text())
    assert not saved.get("derived_plates") and not saved.get("gcode_verified")
    assert not (tmp_path / "derived").exists()


@pytest.mark.parametrize("selected_slot", [1, 4])
def test_coin_merged_route_reaches_real_orca_and_refuses_the_missing_nozzle(
        tmp_path, monkeypatch, selected_slot):
    """The merged U1 path reaches real slice_model; a record with no nozzle is refused by name
    before any submission (it was a bare KeyError before the typed refusal)."""
    adapter = use_model(monkeypatch, "snapmaker.u1")
    source = tmp_path / "sanitized-shopping-coin.3mf"
    _source(source, {"1": (23.5, 49.5, 2.2)}, [["1"]], mesh_factory=_closed_box)
    job_path = _job(tmp_path, source)
    job = json.loads(job_path.read_text())
    job["printer_model"] = adapter.key
    full_state = json.loads(STATE.read_text())
    job["color_decisions"]["selection"] = jobs_filament.resolve_filament_selection(
        full_state, dict(full_state["filament_slots"][str(selected_slot)], slot=selected_slot))
    job_path.write_text(json.dumps(job))
    state = _slots_only_state()
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: state)
    monkeypatch.setattr(jobs_slice.printer_state, "load", lambda *a, **k: state)

    submitted = []
    def reject_submission(*args, **kwargs):
        submitted.append((args, kwargs))
        raise AssertionError("the missing-nozzle baseline must stop before a slicer submission")
    monkeypatch.setattr(orca_adapter.subprocess, "run", reject_submission)
    merged_routes = []
    real_merged_route = jobs_slice._slice_merged_multi_tool

    def observe_merged_route(*args, **kwargs):
        merged_routes.append(True)
        return real_merged_route(*args, **kwargs)
    monkeypatch.setattr(jobs_slice, "_slice_merged_multi_tool", observe_merged_route)

    with pytest.raises(SliceRefusal) as caught:
        jobs_slice.slice_job(job_path)

    assert "no valid nozzle diameter" in str(caught.value)
    assert merged_routes == [True]
    assert submitted == []
    saved = json.loads(job_path.read_text())
    assert saved["color_decisions"]["selection"]["slot"] == selected_slot
    assert saved.get("gcode_verified") is not True
    assert not saved.get("gcode")
