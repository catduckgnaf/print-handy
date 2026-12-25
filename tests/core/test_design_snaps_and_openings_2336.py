"""Declared cantilever snaps and undeclared covered openings (#2336).

Offline tests cover snap declaration validation and render-loop rejection,
strain warnings on both sides of the material limit, covered recesses and
through holes (including polygonal holes), open/partly covered/boss
exclusions, non-blocking handoff behavior, and the work limit early-stop notice.
"""
import asyncio
import math

import pytest

from print_handy.core import assembly_check as ac
from print_handy.core import design, design_options
from print_handy.core.geometry_layout import write_binary_stl

from tests import test_design_assembly_review_2230 as review_tests
from tests.core.test_assembly_adversarial_2230 import BED, box, cells, only, placed, verdicts, write
from tests.test_design_assembly_adversarial_2230 import exports
from tests.test_design_assembly_review_2230 import multi, runner, slice_it

design_env = review_tests.design_env


def _octagonal_hole_plate(size=40.0, height=10.0, hole_radius=6.0):
    """Watertight 40x40x10 plate with a centered 8-sided through hole."""
    c = size / 2.0
    outer = [
        (size, c), (size, size), (c, size), (0.0, size),
        (0.0, c), (0.0, 0.0), (c, 0.0), (size, 0.0),
    ]
    inner = [
        (c + hole_radius * math.cos(k * math.pi / 4.0),
         c + hole_radius * math.sin(k * math.pi / 4.0))
        for k in range(8)
    ]
    tris = []
    for k in range(8):
        kn = (k + 1) % 8
        o0, o1 = outer[k], outer[kn]
        i0, i1 = inner[k], inner[kn]
        # Top (+Z)
        tris.append([(o0[0], o0[1], height), (o1[0], o1[1], height), (i1[0], i1[1], height)])
        tris.append([(o0[0], o0[1], height), (i1[0], i1[1], height), (i0[0], i0[1], height)])
        # Bottom (-Z)
        tris.append([(o0[0], o0[1], 0.0), (i1[0], i1[1], 0.0), (o1[0], o1[1], 0.0)])
        tris.append([(o0[0], o0[1], 0.0), (i0[0], i0[1], 0.0), (i1[0], i1[1], 0.0)])
        # Outer wall
        tris.append([(o0[0], o0[1], 0.0), (o1[0], o1[1], 0.0), (o1[0], o1[1], height)])
        tris.append([(o0[0], o0[1], 0.0), (o1[0], o1[1], height), (o0[0], o0[1], height)])
        # Inner hole wall (normals pointing inward to hole axis)
        tris.append([(i0[0], i0[1], 0.0), (i1[0], i1[1], height), (i1[0], i1[1], 0.0)])
        tris.append([(i0[0], i0[1], 0.0), (i0[0], i0[1], height), (i1[0], i1[1], height)])
    return tris


def _recess_body():
    return cells([0, 15, 25, 40], [0, 15, 25, 40], [0, 5, 10],
                 lambda i, j, k: not (i == j == 1 and k == 1))


def _through_hole_body():
    return cells([0, 15, 25, 40], [0, 15, 25, 40], [0, 10],
                 lambda i, j, k: not (i == j == 1))


def test_mismatched_snap_size_goes_back_to_design_model(tmp_path):
    bad_length = multi([("snap arm", (20, 5, 1)), ("base", (20, 20, 5))])
    bad_length = bad_length.replace(
        "part = 0;",
        "// Snap 1: length=120; thickness=1; deflection=2; material=PLA\npart = 0;",
        1,
    )
    fixed = bad_length.replace("length=120;", "length=20;")
    replies = iter([bad_length, fixed])
    seen_prompts = []

    def complete(messages):
        seen_prompts.append(messages)
        return next(replies)

    cfg = {"paths": {"cache": tmp_path / "cache"},
           "printer": {"bed_mm": [220, 220], "max_print_height_mm": 220},
           "design": {"repair_attempts": 1}}
    engine = design.DesignEngine(tmp_path / "cache", complete, cfg=cfg,
                                 runner=runner, preview=lambda stl: None)
    session = engine.start_session("c1::u", "c1", "snap bracket")
    result = asyncio.run(engine.run_turn(session, "snap bracket"))
    assert result["session"]["turns"] == 1
    assert len(seen_prompts) == 2
    assert "larger than the part" in str(seen_prompts[1])

    # Wrong root thickness on a thin 20x5x1 bar also fails geometry verification.
    bar = write_binary_stl(box(20, 5, 1), tmp_path / "bar.stl")
    problem = ac.snap_geometry_problem(
        bar, {"length_mm": 20, "thickness_mm": 3.5, "deflection_mm": 1})
    assert "does not match any measured wall thickness" in problem

    # Malformed snap declaration line is rejected before rendering parts.
    malformed = multi([("snap arm", (20, 5, 1)), ("base", (20, 20, 5))]).replace(
        "part = 0;", "// Snap arm: length=20; thickness=1\npart = 0;", 1)
    with pytest.raises(ValueError, match="not a readable snap line"):
        design.design_assembly(malformed, design.design_parts(malformed))

    # A part number with no colon and no sizes is still meant as a declaration, so it is
    # rejected too, with or without sizes after it.
    plain = multi([("snap arm", (20, 5, 1)), ("base", (20, 20, 5))])
    for line in ("// Snap 1", "// Snap 1 ", "// snaps 2", "// Snap 1 length=20; thickness=1"):
        bare = plain.replace("part = 0;", f"{line}\npart = 0;", 1)
        with pytest.raises(ValueError, match="not a readable snap line"):
            design.design_assembly(bare, design.design_parts(bare))

    # A comment that only talks about a snap is prose, not a declaration.
    for line in ("// Snap 1 hooks under the lid lip", "// Snap arms flex outward",
                 "// snap-fit lid, see part 2"):
        prose = plain.replace("part = 0;", f"{line}\npart = 0;", 1)
        assembly = design.design_assembly(prose, design.design_parts(prose))
        assert not any("snaps" in entry for entry in assembly["parts"].values())


def test_a_snap_that_cannot_be_measured_is_not_taken_as_matching(tmp_path, monkeypatch):
    bar = write_binary_stl(box(20, 5, 1), tmp_path / "bar.stl")
    base = write_binary_stl(box(20, 20, 5), tmp_path / "base.stl")
    snap = {"length_mm": 20, "thickness_mm": 1, "deflection_mm": 1}
    assert ac.snap_geometry_problem(bar, snap) == ""

    # No wall of the part can be measured: that is a problem, not a match.
    monkeypatch.setattr(ac._Solid, "ray_hit_distance", lambda self, origin, direction, **kw: None)
    assert ac.snap_geometry_problem(bar, snap) == ac.SNAP_UNMEASURED

    # The review says the snap is unchecked and gives no strain estimate for it.
    findings = ac.review([bar, base], bed_mm=BED, declarations={"bar.stl": {"snaps": [snap]}})
    assert verdicts(findings) == [("warn", "snap_unchecked", "bar.stl")]
    assert "could not be checked" in only(findings, "snap_unchecked").message
    assert not [f for f in findings if f.code.startswith("snap_strain")]

    # The design model is asked again instead of the declaration being accepted.
    source = multi([("snap arm", (20, 5, 1)), ("base", (20, 20, 5))]).replace(
        "part = 0;",
        "// Snap 1: length=20; thickness=1; deflection=1; material=PLA\npart = 0;", 1)
    prompts = []

    def complete(messages):
        prompts.append(messages)
        return source

    cfg = {"paths": {"cache": tmp_path / "cache"},
           "printer": {"bed_mm": [220, 220], "max_print_height_mm": 220},
           "design": {"repair_attempts": 1}}
    engine = design.DesignEngine(tmp_path / "cache", complete, cfg=cfg,
                                 runner=runner, preview=lambda stl: None)
    session = engine.start_session("c1::u", "c1", "snap bracket")
    try:
        asyncio.run(engine.run_turn(session, "snap bracket"))
    except design.DesignError:
        pass
    assert len(prompts) == 2
    assert "could not be checked" in str(prompts[1])


def test_declared_snap_strain_both_sides_of_limit_and_material_limits(tmp_path):
    arm = write_binary_stl(box(20, 5, 1), tmp_path / "arm.stl")
    base = write_binary_stl(box(20, 20, 5), tmp_path / "base.stl")
    # 1.5 * 1 * 5.33 / 20^2 = 1.99875% -> ~2.0%.
    snap_pla = {"arm.stl": {"snaps": [{"length_mm": 20, "thickness_mm": 1,
                                       "deflection_mm": 5.33, "material": "PLA"}]}}
    pla_findings = ac.review([arm, base], bed_mm=BED, declarations=snap_pla)
    assert verdicts(pla_findings) == [("warn", "snap_strain_high", "arm.stl")]
    warn = next(f for f in pla_findings if f.code == "snap_strain_high")
    assert "2%" in warn.message and "1.5%" in warn.message
    assert "Covestro/BASF" in warn.message and "Layer direction" in warn.message

    # Same snap in PETG (limit 2.5%) stays below the limit and emits info only.
    snap_petg = {"arm.stl": {"snaps": [{"length_mm": 20, "thickness_mm": 1,
                                        "deflection_mm": 5.33, "material": "PETG"}]}}
    petg_findings = ac.review([arm, base], bed_mm=BED, declarations=snap_petg)
    assert verdicts(petg_findings) == []
    info = next(f for f in petg_findings if f.code == "snap_strain_estimated")
    assert "2.5%" in info.message
    assert "strong enough" not in info.message.casefold()
    assert "safe" not in info.message.casefold()


def test_covered_recess_and_through_hole_report_part_place_neighbor_and_keep_clear(tmp_path):
    # Octagonal through hole covered flush by a solid cap.
    paths = write(tmp_path, body=_octagonal_hole_plate(), cover=box(40, 40, 3))
    findings = ac.review(paths, bed_mm=BED,
                         declarations={"body.stl": placed(), "cover.stl": placed((0, 0, 10))})
    assert verdicts(findings) == [("warn", "opening_possibly_covered", "body.stl")]
    warn = next(f for f in findings if f.code == "opening_possibly_covered")
    assert "possibly covered" in warn.message
    assert "cover.stl" in warn.message
    assert "through hole" in warn.message
    suggestion = warn.evidence["keep_clear_suggestion"]
    # The suggested keep-clear line must be accepted by design_options.read_options.
    parsed = design_options.read_options(suggestion + "\n", ["body", "cover"])
    assert len(parsed["keep_clear"]) == 1
    assert parsed["keep_clear"][0]["open"] == "+z"


def test_open_and_partly_covered_holes_are_not_called_covered(tmp_path):
    hole_body = _through_hole_body()
    # 1. Open hole (cover placed off to the side).
    p_open = write(tmp_path / "open", body=hole_body, cover=box(40, 40, 3))
    f_open = ac.review(p_open, bed_mm=BED,
                       declarations={"body.stl": placed(), "cover.stl": placed((60, 0, 0))})
    assert verdicts(f_open) == []

    # 2. Partly covered hole (cover overlaps only X >= 20, leaving 15..20 open).
    p_half = write(tmp_path / "half", body=hole_body, cover=box(40, 40, 3))
    f_half = ac.review(p_half, bed_mm=BED,
                       declarations={"body.stl": placed(), "cover.stl": placed((20, 0, 10))})
    assert verdicts(f_half) == []

    # 3. Coaxial hole in the cover directly over the body's hole (stays open straight through).
    p_coax = write(tmp_path / "coax", body=hole_body, cover=hole_body)
    f_coax = ac.review(p_coax, bed_mm=BED,
                       declarations={"body.stl": placed(), "cover.stl": placed((0, 0, 10))})
    assert verdicts(f_coax) == []

    # 4. Raised boss on a face is NOT a hole or recess (single watertight solid).
    boss = cells([0, 15, 25, 40], [0, 15, 25, 40], [0, 10, 15],
                 lambda i, j, k: k == 0 or (i == j == 1))
    p_boss = write(tmp_path / "boss", body=boss, cover=box(40, 40, 3))
    f_boss = ac.review(p_boss, bed_mm=BED,
                       declarations={"body.stl": placed(), "cover.stl": placed((0, 0, 15))})
    assert verdicts(f_boss) == []


def test_undeclared_opening_warning_never_stops_handoff(design_env):
    source = multi([("body", (40, 40, 10)), ("cover", (40, 40, 3))],
                   assembly=[(1, "translate=[0, 0, 0]"), (2, "translate=[0, 0, 10]")])
    run = slice_it(source, before_slice=exports(design_env, part1=_recess_body()))
    assert run.handed is not None
    assert "possibly covered" in run.text
    assert "cover.stl" in run.text


def test_covered_opening_search_respects_work_limit_and_reports_early_stop(tmp_path, monkeypatch):
    paths = write(tmp_path, body=_recess_body(), cover=box(40, 40, 3))
    monkeypatch.setattr(ac, "MAX_PAIR_WORK", 10)
    findings = ac.review(paths, bed_mm=BED,
                         declarations={"body.stl": placed(), "cover.stl": placed((0, 0, 10))})
    assert verdicts(findings) == [("warn", "openings_search_stopped_early", None)]
    assert "stopped early" in findings[0].message
