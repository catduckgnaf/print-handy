"""Design review checks for exclusion zones, plate packing, and print orientation (#2333)."""
import pytest

from tests.core.test_assembly_adversarial_2230 import (
    BED,
    assert_not_checked,
    box,
    cells,
    only,
    verdicts,
    write,
)
from tests.test_design_assembly_review_2230 import (
    design_env,  # noqa: F401
    handed_names,
    multi,
    slice_it,
)
from tests.test_design_options_2230 import declare

from print_handy.core import assembly_check as ac
from print_handy.core import design_options


# ------------------------------------------- 1. Brim, tower & support room vs exclusions

def test_brim_and_prime_tower_blocked_by_exclusion_fail_with_part_and_zone(tmp_path):
    paths = write(tmp_path, tray=box(185, 185, 5), arm=box(50, 50, 5))
    zone = [(0.0, 0.0, 25.0, 220.0)]

    # Bare tray fits (194 mm left on a 220 mm bed), but with a 10 mm brim it cannot clear the zone.
    brim_findings = ac.review(
        paths, bed_mm=BED, exclusions=zone,
        declarations={"tray.stl": {"brim_mm": 10}})
    fail = only(brim_findings, "exclusion_zone_blocked")
    assert fail.level == "fail" and fail.part == "tray.stl"
    assert "brim" in fail.message
    assert "[0, 0] to [25, 220] mm" in fail.message

    # Same for a prime tower on a multicolor part. This tray leaves room for the tower
    # on an open bed, so the zone is what takes that room away.
    narrow = write(tmp_path / "tower", tray=box(120, 185, 5), arm=box(50, 50, 5))
    open_bed = ac.review(narrow, bed_mm=BED,
                         declarations={"tray.stl": {"colors": ["red", "blue"]}})
    assert [f for f in open_bed if f.code == "exclusion_zone_blocked"] == []
    assert only(open_bed, "prime_tower_needed").part == "tray.stl"
    tower_findings = ac.review(
        narrow, bed_mm=BED, exclusions=[(0.0, 0.0, 85.0, 220.0)],
        declarations={"tray.stl": {"colors": ["red", "blue"]}})
    tower_fail = only(tower_findings, "exclusion_zone_blocked")
    assert tower_fail.level == "fail" and tower_fail.part == "tray.stl"
    assert "prime tower" in tower_fail.message
    assert "[0, 0] to [85, 220] mm" in tower_fail.message


def test_assumed_support_room_warns_while_measured_support_room_fails(tmp_path):
    paths = write(tmp_path, bracket=box(188, 188, 5), arm=box(50, 50, 5))
    zone = [(0.0, 0.0, 27.0, 220.0)]

    # Assumed 5 mm support room only -> warning, not failure.
    assumed = ac.review(
        paths, bed_mm=BED, exclusions=zone,
        declarations={"bracket.stl": {"supports": "slicer"}})
    warn = only(assumed, "exclusion_zone_assumed_support")
    assert warn.level == "warn" and warn.part == "bracket.stl"
    assert "assumed" in warn.message
    assert "[0, 0] to [27, 220] mm" in warn.message
    assert [f for f in assumed if f.code == "exclusion_zone_blocked"] == []

    # Measured support hull from #2332 pushing past the exclusion -> failure.
    measured_hull = [(0.0, 0.0), (198.0, 0.0), (198.0, 198.0), (0.0, 198.0)]
    measured = ac.review(
        paths, bed_mm=BED, exclusions=zone,
        declarations={"bracket.stl": {"supports": "slicer", "measured_hull": measured_hull}})
    fail = only(measured, "exclusion_zone_blocked")
    assert fail.level == "fail" and fail.part == "bracket.stl"
    assert "measured support room" in fail.message
    assert "[0, 0] to [27, 220] mm" in fail.message


# ------------------------------------------- 2. Plate packing & Print together

def test_plate_packing_reports_count_and_fails_only_when_print_together(tmp_path):
    paths = write(tmp_path, a=box(180, 180, 5), b=box(180, 180, 5))
    findings = ac.review(paths, bed_mm=BED)
    assert verdicts(findings) == []
    packing = only(findings, "plate_packing")
    assert packing.evidence["plates"] == 2
    assert "2 plates" in ac.summary_text(findings)

    fail_findings = ac.review(paths, bed_mm=BED, print_together=[["a.stl", "b.stl"]])
    fail = only(fail_findings, "cannot_print_together")
    assert fail.level == "fail"
    assert "a.stl" in fail.message and "b.stl" in fail.message
    assert "2 plates" in fail.message


def test_design_handoff_blocks_when_print_together_cannot_fit_one_plate(design_env):  # noqa: F811
    big = multi([("first plate", (180, 180, 5)), ("second plate", (180, 180, 5))])
    run = slice_it(declare(big, "// Print together: [1, 2]"))
    assert run.handed is None
    assert "FAIL: declared to print together (first-plate.stl, second-plate.stl)" in run.text

    # Two parts that do share a plate are handed over: the plan names its parts as the
    # design does and the review by file, and the two must still be matched up.
    small = multi([("first plate", (60, 60, 5)), ("second plate", (60, 60, 5))])
    run = slice_it(declare(small, "// Print together: [1, 2]"))
    assert handed_names(run) == ["first-plate.stl", "second-plate.stl"]
    assert "declared to print together" not in run.text


def test_print_together_and_orientation_validation():
    parsed = design_options.read_options(
        "// Print 1: orientation=[90, 0, 0]\n// Print together: [1, 2]\n",
        ["body", "cap"])
    assert parsed["print"][1]["orientation_deg"] == [90.0, 0.0, 0.0]
    assert parsed["print_together"] == [[1, 2]]

    # A comment that only talks about printing together declares nothing.
    prose = design_options.read_options(
        "// Print together with the lid for a color match\n", ["body", "cap"])
    assert prose["print_together"] == []
    for line in ("// Print together", "// Print together 1, 2", "// Print together = [1, 2]"):
        with pytest.raises(ValueError):
            design_options.read_options(line + "\n", ["body", "cap"])


# ------------------------------------------- 3. Print orientation warnings

def test_orientation_warns_on_sideways_hole_and_new_overhangs(tmp_path):
    def drilled(i, j, k):
        return not (i == j == 1)

    plate = cells([0, 20, 26, 46], [0, 20, 26, 46], [0, 5], drilled)
    # T-shaped stepped block: wide base prints flat with zero overhang; upside down it overhangs.
    stepped = cells([0, 15, 25, 40], [0, 20], [0, 5, 20],
                    lambda i, j, k: k == 0 or i == 1)
    paths = write(tmp_path, plate=plate, stepped=stepped, arm=box(30, 30, 5))

    # Vertical Z hole at [0, 0, 0] is fine.
    ok = ac.review(paths, bed_mm=BED, declarations={
        "plate.stl": {"print_orientation": [0, 0, 0]},
    })
    assert [f for f in ok if f.part == "plate.stl" and f.level == "warn"] == []

    # Rotating the plate 90 deg around X lays the hole on its side and adds overhang.
    rotated = ac.review(paths, bed_mm=BED, declarations={
        "plate.stl": {"print_orientation": [90, 0, 0]},
        "stepped.stl": {"print_orientation": [180, 0, 0]},
    })
    hole_warn = only([f for f in rotated if f.part == "plate.stl"], "orientation_side_hole")
    assert hole_warn.level == "warn"
    assert "hole" in hole_warn.message
    support_warn = only([f for f in rotated if f.part == "plate.stl"], "orientation_support_needed")
    assert support_warn.level == "warn"
    step_warn = only([f for f in rotated if f.part == "stepped.stl"], "orientation_support_needed")
    assert step_warn.level == "warn"
    assert "overhang" in step_warn.message
    assert_not_checked(rotated, *ac.NOT_CHECKED)
