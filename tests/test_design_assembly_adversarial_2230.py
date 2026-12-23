"""Adversarial part files through Slice it (#2230 section 6, H3, H4, H7, H8).

The exact verdicts are pinned on the checker in
tests/core/test_assembly_adversarial_2230.py. These tests drive the
production entry point: one design message, a rendered turn, and Slice it,
with a generated mesh put in place of a part's export just before the
handoff. A refused design never reaches intake, and a design that is handed
over is told what nobody checked.
"""
import pytest

from print_handy.core import assembly_check, design
from print_handy.core.geometry_layout import write_binary_stl

from tests.core.test_assembly_adversarial_2230 import box, handed_bracket, mirrored
from tests.test_design_assembly_review_2230 import (  # noqa: F401 (design_env is a fixture)
    ARM, BASE, LIMITS, assert_blocked, design_env, handed_names, multi, slice_it)


def exports(cfg, **meshes):
    """A before-slice hook that writes ``partN=triangles`` over the turn's exports."""
    def swap():
        root = design.sessions_root(cfg["paths"]["cache"])
        for part, tris in meshes.items():
            write_binary_stl(tris, next(root.glob(f"*/turn-1.{part}.stl")))
    return swap


LOOSE = box(20, 20, 10) + box(20, 20, 10, (40, 0, 0))
HANDED = [("left arm", (60, 40, 30)), ("right arm", (60, 40, 30))]


@pytest.mark.parametrize("parts, meshes, needle", [
    ([BASE, ARM], {"part2": LOOSE},
     "FAIL [top-arm.stl]: the file holds 2 bodies that do not touch, so it is not one printed "
     "part."),
    (HANDED, {"part1": handed_bracket(), "part2": handed_bracket()},
     "FAIL [left-arm.stl|right-arm.stl]: left-arm.stl and right-arm.stl are the same part, not "
     "mirror images."),
    ([BASE, ARM], {"part2": box(1e5, 1e5, 1e5, (2e5, 0, 0))},
     "FAIL [top-arm.stl]: the part sits so far from its origin that its file cannot resolve "
     "0.01 mm"),
])
def test_a_tempting_but_wrong_export_never_reaches_intake(design_env, parts, meshes,  # noqa: F811
                                                          needle):
    run = slice_it(multi(parts), before_slice=exports(design_env, **meshes))
    run.review.assert_called_once()
    assert_blocked(run, needle)


def test_an_ear_lying_down_is_refused_at_its_installed_height(design_env):  # noqa: F811
    run = slice_it(multi([("center tray", (100, 100, 10)), ("side ear", (20, 88.5, 5))], rack=2,
                         assembly=[(1, "translate=[0, 0, -20]"),
                                   (2, "role=rack_ear; translate=[150, 0, 0]; rotate=[90, 0, 0]")]))
    assert_blocked(run, "FAIL [side-ear.stl]: 88.5 mm is under the 2U pitch (88.9 mm) but over "
                        "the 88.106 mm a 2U panel may occupy")


def test_a_design_that_is_handed_over_is_told_what_nobody_checked(design_env):  # noqa: F811
    arm = handed_bracket()
    run = slice_it(multi(HANDED), before_slice=exports(design_env, part1=arm,
                                                       part2=mirrored(arm)))
    assert handed_names(run) == ["left-arm.stl", "right-arm.stl"]
    assert "0 failure(s), 0 warning(s)." in run.text and LIMITS in run.text
    line = next(line for line in run.text.splitlines() if line.startswith("Also not checked"))
    assert line == ("Also not checked, so still unproven: "
                    + "; ".join(assembly_check.NOT_CHECKED.values()) + ".")
    for word in ("strength", "creep", "heat", "purge tower", "bed exclusion zones"):
        assert word in line
