"""Fit-intake and slice-volume boundary parity for the public fit corpus (#1947)."""
import math
import os
import tomllib
from pathlib import Path

import pytest

from print_handy.core import orca_adapter
from print_handy.jobs import slice as slice_jobs


def _public_fit_case_dirs():
    """Return public corpus case folders whose manifests exercise a fit decision."""
    from tests.corpus import harness

    cases_root = Path(__file__).parent / "cases"
    fit_cases = []
    for folder in sorted(p.parent for p in cases_root.glob("*/case.toml")):
        if harness.is_private_case(folder):
            continue
        data = tomllib.loads((folder / "case.toml").read_text())
        if data.get("entry"):
            continue
        expect = data.get("expect") or {}
        if expect.get("status", "STARTED") != "STARTED":
            continue
        clicks = [str(c.get("question", "")).casefold() for c in data.get("click", [])]
        has_fit_click = any(
            "does not fit" in q or "orientation" in q or "shrink" in q for q in clicks
        )
        has_fit_expect = (
            "scale_range" in expect
            or expect.get("plate_mode") == "split"
            or (expect.get("scale") is not None and float(expect["scale"]) != 1.0)
        )
        if has_fit_click or has_fit_expect or folder.name in {"diagonal-turn", "rotation-fit"}:
            fit_cases.append(folder)
    return fit_cases


def _placed_plate_bounds_fit(plate_report, state):
    """Check a derived plate's placed XY bounds and Z height against both boundary checks."""
    placed_xy = plate_report.get("placed_bounds_mm")
    bounds = plate_report.get("bounds_mm") or []
    if not placed_xy or not bounds:
        return True
    sx = float(placed_xy[0][1]) - float(placed_xy[0][0])
    sy = float(placed_xy[1][1]) - float(placed_xy[1][0])
    sz = max(float(box[2][1]) - float(box[2][0]) for box in bounds)
    envelope_ok = orca_adapter.fit_envelope_fits(
        (sx, sy, sz), state["bed_mm"], state["max_print_height_mm"], margin_mm=0, scale=1.0
    )
    precheck_ok = slice_jobs._volume_precheck(sx, sy, sz, 1.0, state)
    return envelope_ok and precheck_ok


def assert_intake_and_slice_fit_agree(run):
    """Assert intake's recorded fit decision agrees with slice_jobs._volume_precheck and fit_envelope_fits."""
    job = run.job
    receipt = run.receipt
    state = run.state
    bed_mm = state["bed_mm"]
    max_z = state["max_print_height_mm"]

    if receipt.get("scale") is not None:
        job_scale = float(job.get("scale") or 1.0)
        assert float(receipt["scale"]) == pytest.approx(job_scale)
    scale = float(receipt.get("scale") or job.get("scale") or 1.0)

    r_orient = receipt.get("orientation")
    j_orient = job.get("orientation")
    if r_orient:
        assert j_orient is not None, "receipt recorded orientation missing from JOB.json"
        assert r_orient.get("axis") == j_orient.get("axis")
        assert r_orient.get("dims_full_mm") == j_orient.get("dims_full_mm")

    derived = job.get("derived_plates") or []
    if derived:
        for plate in derived:
            report = plate.get("plate_report") or {}
            assert _placed_plate_bounds_fit(report, state), (
                f"derived plate {plate.get('plate_id')} placed bounds exceed bed/slice boundary: {report}"
            )
        return

    audit = job.get("audit") or {}
    if not all(audit.get(k) for k in ("size_x", "size_y", "size_z")):
        return
    authored = tuple(float(audit[k]) for k in ("size_x", "size_y", "size_z"))
    dims = authored
    orientation = j_orient or {}
    if orientation.get("rotation") and orientation.get("dims_full_mm"):
        dims = tuple(float(v) for v in orientation["dims_full_mm"])
    rearrange = job.get("full_size_rearrange_plan") or {}
    if rearrange.get("size_mm"):
        dims = tuple(float(v) for v in rearrange["size_mm"])

    envelope_ok = orca_adapter.fit_envelope_fits(dims, bed_mm, max_z, margin_mm=0, scale=scale)
    precheck_ok = slice_jobs._volume_precheck(*dims, scale, state)
    assert envelope_ok == precheck_ok, (
        f"fit_envelope_fits={envelope_ok} disagrees with _volume_precheck={precheck_ok} "
        f"for dims={dims}, scale={scale}, bed={bed_mm}"
    )
    assert envelope_ok and precheck_ok, (
        f"intake passed placed pose dims={dims}, scale={scale} to slice, but slice boundary refuses bed={bed_mm}"
    )
    if any("does not fit" in str(q.get("question", "")).casefold() for q in run.adapter.questions):
        assert not orca_adapter.fit_envelope_fits(authored, bed_mm, max_z, margin_mm=0, scale=1.0)
        assert not slice_jobs._volume_precheck(*authored, 1.0, state)


def _assert_diagonal_turn_result(run):
    """Assert the diagonal-turn case skips the fit question and turns 45° at scale 1.0."""
    assert not any(
        "does not fit the bed full size" in prompt["question"]
        for prompt in run.adapter.questions
    ), run.adapter.questions
    assert run.receipt.get("scale", 1.0) == 1.0
    fit = run.receipt.get("fit_options", {})
    assert fit.get("parts", [{}])[0].get("best_yaw_deg") == pytest.approx(45.0)
    assert fit.get("rotations", [{}])[0].get("axis") == "+Z"
    assert run.receipt.get("orientation", {}).get("rotation") is not None
    assert run.slice_starts, "production BackgroundSlice.start was never reached"
    assert_intake_and_slice_fit_agree(run)


def test_face_change_case_keeps_fit_question_and_slice_volume_agree():
    """The face-change corpus model is asked, not silently rotated into a fit."""
    case = Path(__file__).parent / "cases" / "rotation-fit" / "case.toml"
    data = tomllib.loads(case.read_text())
    assert "face change" in data["description"]
    dims = tuple(data["model"]["part"][0]["size"])
    state = {"bed_mm": [220, 220], "max_print_height_mm": 220}
    assert not orca_adapter.fit_envelope_fits(dims, state["bed_mm"], state["max_print_height_mm"], margin_mm=0)
    assert not slice_jobs._volume_precheck(*dims, 1.0, state)
    assert any("does not fit the bed full size" in click["question"] for click in data["click"])


def test_diagonal_turn_is_full_size_fit_at_intake_and_slice_boundary():
    """A 231x74 footprint fails axis-aligned bounds but fits after in-plane turning."""
    dims = (231, 74, 85)
    state = {"bed_mm": [220, 220], "max_print_height_mm": 220}
    angle = math.radians(45)
    footprint_x, footprint_y = dims[:2]
    rotated_x = abs(footprint_x * math.cos(angle)) + abs(footprint_y * math.sin(angle))
    rotated_y = abs(footprint_x * math.sin(angle)) + abs(footprint_y * math.cos(angle))
    rotated = (rotated_x, rotated_y, dims[2])

    assert rotated_x == pytest.approx(305 / math.sqrt(2))
    assert rotated_y == pytest.approx(305 / math.sqrt(2))
    assert rotated_x < state["bed_mm"][0]
    assert rotated_y < state["bed_mm"][1]
    assert not orca_adapter.fit_envelope_fits(dims, state["bed_mm"], state["max_print_height_mm"], margin_mm=0)
    assert orca_adapter.fit_envelope_fits(rotated, state["bed_mm"], state["max_print_height_mm"], margin_mm=0)
    assert slice_jobs._volume_precheck(*rotated, 1.0, state)


def test_rotation_fit_runs_through_production_intake_and_slice_path(tmp_path):
    """The corpus's real Discord journey reaches slicing after the fit decision."""
    from tests.corpus import harness

    case = harness.load_case(Path(__file__).parent / "cases" / "rotation-fit")
    run = harness.run_case(case, tmp_path, real_slicer=False)
    harness.check_expectations(case, run)
    assert run.slice_starts, "production BackgroundSlice.start was never reached"
    assert any("does not fit the bed full size" in prompt["question"]
               for prompt in run.adapter.questions), run.adapter.questions
    assert run.receipt.get("scale", 1.0) == 1.0
    assert_intake_and_slice_fit_agree(run)


def test_diagonal_turn_case_runs_through_production_intake_and_slice_path(tmp_path):
    """The diagonal-turn geometry is selected by the real intake journey without a fit prompt."""
    from tests.corpus import harness

    case = harness.load_case(Path(__file__).parent / "cases" / "diagonal-turn")
    run = harness.run_case(case, tmp_path, real_slicer=False)
    harness.check_expectations(case, run)
    _assert_diagonal_turn_result(run)


@pytest.mark.skipif(
    os.environ.get("PRINT_HANDY_REAL_SLICER") != "1",
    reason="set PRINT_HANDY_REAL_SLICER=1 to slice with the real Orca CLI",
)
def test_diagonal_turn_case_slices_with_real_slicer(tmp_path):
    """The diagonal-turn corpus case rotates and slices cleanly with real Orca."""
    from tests.corpus import harness

    case = harness.load_case(Path(__file__).parent / "cases" / "diagonal-turn")
    run = harness.run_case(case, tmp_path, real_slicer=True)
    harness.check_expectations(case, run)
    _assert_diagonal_turn_result(run)


@pytest.mark.parametrize(
    "case_dir",
    _public_fit_case_dirs(),
    ids=lambda folder: folder.name,
)
def test_public_fit_corpus_cases_agree_between_intake_and_slice(case_dir, tmp_path):
    """Intake's fit decision and the slice boundary agree across all public fit corpus cases."""
    from tests.corpus import harness

    case = harness.load_case(case_dir)
    run = harness.run_case(case, tmp_path, real_slicer=False)
    harness.check_expectations(case, run)
    assert run.slice_starts, f"{case.name}: production BackgroundSlice.start was never reached"
    assert_intake_and_slice_fit_agree(run)
