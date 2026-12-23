"""A full-size split never slices parts that sit on top of each other in the source (#2230 section 1).

Real Orca output of the seven-part clip split showed it: the source's parts overlap, the plan packed four
of them side by side, found the authored layout inside the bed edges and kept it, and the plate printed one
fused solid. The real-slicer half is tests/slicer/test_u1_head_changes_real.py.
"""
import itertools
import json
import zipfile
from pathlib import Path

import pytest

from print_handy.core import color_geometry, model_job, orca_adapter, split_fit
from print_handy.jobs import slice as jobs_slice
from tests.pipeline.test_plate_merge import STATE, _closed_box, _source
from tests.pipeline.test_u1_archive_baseline import _coffee_split_case


def test_an_approved_split_of_overlapping_parts_lays_every_plate_out_apart(tmp_path, monkeypatch):
    """Through slice_job: the plates handed to the slicer hold their parts side by side."""
    *_, plan, _job, job_path = _coffee_split_case(tmp_path, monkeypatch)
    state = {**json.loads(STATE.read_text()), "bed_mm": [270, 270], "max_print_height_mm": 270}
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: state)
    monkeypatch.setattr(jobs_slice, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(jobs_slice, "_recipe_changed", lambda *a, **k: False)
    plates = []

    def fake_orca(source, folder, *_args, object_ids, **_kwargs):
        plates.append((Path(source), object_ids))
        Path(folder).mkdir(parents=True, exist_ok=True)
        output = Path(folder) / "plate_1.gcode"
        output.write_text("T3\nG1 X1 Y1 Z0.2\n")
        return output, {"tool_mapping": {"3": 4}}, []

    monkeypatch.setattr(orca_adapter, "slice_model", fake_orca)
    jobs_slice.slice_job(job_path)
    assert sorted(len(ids) for _path, ids in plates) == sorted(len(keys) for keys in plan["plates"]) == [3, 4]
    for path, ids in plates:
        with zipfile.ZipFile(path) as archive:
            boxes = [color_geometry._world_bounds(archive, {oid})[0] for oid in sorted(ids)]
        for a, b in itertools.combinations(boxes, 2):
            assert any(a[axis][1] < b[axis][0] or b[axis][1] < a[axis][0] for axis in (0, 1)), (a, b)
        assert all(0 <= box[axis][0] and box[axis][1] <= 270 for box in boxes for axis in (0, 1))


@pytest.mark.parametrize("width,packed", [(5.0, True), (4.0, False)], ids=["touching", "apart"])
def test_only_parts_that_meet_lose_their_authored_layout(tmp_path, width, packed):
    """Parts 1 and 2 are saved 5 mm apart in X; the tall third part forces a second plate."""
    source = tmp_path / "source.3mf"
    _source(source, {"1": (width, 200, 5), "2": (5, 200, 5), "3": (225, 220, 5)}, [["1", "2"], ["3"]],
            mesh_factory=_closed_box)
    plan = split_fit.split_plan_100(source, bed=(270, 270, 270))
    index = next(i for i, keys in enumerate(plan["plates"]) if len(keys) == 2)
    shifts = (plan.get("shifts_by_plate") or [None] * len(plan["plates"]))[index]
    assert (shifts is not None) is packed
