"""Real Orca regression for the approved seven-part Snapmaker U1 split.

The stable slicer CI job runs this file with its checksummed OrcaSlicer 2.5.4
Flatpak pin and PRINT_HANDY_REAL_SLICER=1. Locally it skips unless explicitly
opted in; the test is offline and never contacts or operates a printer.
"""
from contextlib import contextmanager
import json
import os
import tempfile
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.core import model_job, orca_adapter, source_colors, split_fit
from print_handy.gcode.verify import _gcode_tools
from print_handy.jobs import filament as jobs_filament
from print_handy.jobs import slice as jobs_slice
from print_handy.printers.snapmaker import start_order
from tests.pipeline import test_plate_merge
from tests.pipeline.test_generic_runtime import use_model

REAL = os.environ.get("PRINT_HANDY_REAL_SLICER") == "1"
pytestmark = pytest.mark.skipif(not REAL, reason="set PRINT_HANDY_REAL_SLICER=1 to slice with pinned Orca")


@contextmanager
def _show_slicer_logs_on_failure(monkeypatch):
    """Expose this synthetic test's retained logs, not other tests' state, on failure."""
    retained = []
    keep = orca_adapter._keep_failure_logs

    def record(folder):
        result = keep(folder)
        retained.append(result)
        return result

    monkeypatch.setattr(orca_adapter, "_keep_failure_logs", record)
    try:
        yield
    except Exception:
        for folder in retained:
            for name in ("orca.log", "bambu.log", "00000.log", "result.json"):
                path = folder / name
                try:
                    text = path.read_text(errors="replace")
                except OSError:
                    continue
                print(f"\n--- synthetic U1 {name} (last 24000 chars) ---\n{text[-24000:]}")
        raise


@pytest.fixture
def slicer_work():
    # Flatpak uses its own /tmp; use the same visible workspace as other real slices.
    work = settings.ROOT / ".slicer-work"
    work.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as path:
        yield Path(path)


def _slice_approved_split(tmp_path, monkeypatch, sizes=None):
    """Slice the approved seven-part U1 split with real Orca: (G-code paths, saved job, adapter).

    sizes is {object id: (x, y, z)} for objects 1 to 7; the default is seven equal parts.
    """
    source = tmp_path / "synthetic-coffee-clip.3mf"
    test_plate_merge._source(source, sizes or {str(i): (100, 100, 12) for i in range(1, 8)},
                            [[str(i) for i in range(1, 8)]],
                            mesh_factory=test_plate_merge._closed_box)
    manifest = source_colors.inventory(source)
    assert len(manifest["parts"]) == 7
    plan = split_fit.split_plan_100(source, bed=(270, 270, 270))
    assert plan is not None and plan.get("scale", 1.0) == 1.0 and len(plan["plates"]) == 2

    state = json.loads(test_plate_merge.STATE.read_text())
    state["bed_mm"] = [270, 270]
    state["max_print_height_mm"] = 270
    adapter = use_model(monkeypatch, "snapmaker.u1")
    slot = 3
    selection = jobs_filament.resolve_filament_selection(
        state, dict(state["filament_slots"][str(slot)], slot=slot))
    decisions = {
        "schema": "part_slots_v1", "mode": "single_color",
        "source_sha256": manifest["source_sha256"], "selection": selection,
    }
    from print_handy.core.printer_geometry import build_split_plan_binding, resolve_printer_geometry
    printer_id = jobs_slice._job_printer_id({})
    geometry = resolve_printer_geometry(printer_id, jobs_slice._job_adapter({}))
    plan['binding'] = build_split_plan_binding(
        plan, geometry, manifest['source_sha256'], [p['key'] for p in manifest['parts']], decisions)
    job_path = tmp_path / "JOB.json"
    job_path.write_text(json.dumps({
        "source_url": "https://www.printables.com/model/synthetic-coffee-clip",
        "title": "Coffee Clip", "downloaded_file": str(source),
        "printer_model": "snapmaker.u1", "audit": {"plates": 1},
        "color_decisions": decisions, "full_size_split_plan": plan,
        "slice_approval": {"approved": True, "scale": 1.0, "plates": plan["plates"]},
    }))
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: state)
    monkeypatch.setattr(jobs_slice, "_recipe_changed", lambda *a, **k: False)

    with _show_slicer_logs_on_failure(monkeypatch):
        outputs = jobs_slice.slice_job(job_path)
    return outputs, json.loads(job_path.read_text()), adapter


def test_approved_seven_part_u1_split_slices_and_verifies_with_real_orca(slicer_work, monkeypatch):
    outputs, saved, adapter = _slice_approved_split(slicer_work, monkeypatch)
    assert len(outputs) == 2 and all(Path(path).is_file() for path in outputs)
    assert len(saved["derived_plates"]) == 2
    assert saved["gcode_verified"] is True
    assert saved["tool_mapping"] == {"2": 3}
    assert all(row["offline_check"].get("offline") is True for row in saved["derived_plates"])
    assert all(_gcode_tools(Path(path).read_text(errors="replace")) == {2} for path in outputs)
    assert adapter.multi_tool is True


def test_real_orca_u1_slice_homes_checks_the_plate_and_meshes_before_the_print_begins(slicer_work, monkeypatch):
    """#2230 section 2: the order is read from Orca's own output, not from the start constant.

    The same check runs offline on fixture G-code in tests/printers/test_u1_start_order_2230.py.
    """
    outputs, _saved, adapter = _slice_approved_split(slicer_work, monkeypatch)
    assert len(outputs) == 2
    for path in outputs:
        text = Path(path).read_text(errors="replace")
        order = start_order.read(text)
        # Not a vacuous pass: the file has each step, a selected head and a move across the bed.
        for name in ("xy_home", "z_home", "plate_check", "bed_mesh", "first_move", "first_bed_move", "first_tool"):
            assert getattr(order, name) is not None, f"{Path(path).name}: no {name} in the real slice"
        assert start_order.preparation_problems(text, adapter.label) == [], Path(path).name
        assert (order.xy_home.position < order.first_tool.position < order.z_home.position
                < order.plate_check.position < order.bed_mesh.position < order.first_bed_move.position), order
        assert order.z_home.position < order.first_move.position, order
        assert order.first_tool.line == "T2"
        assert not any("has homed" in problem for problem in adapter.gcode_problems(text)), Path(path).name
