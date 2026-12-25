"""The smallest section on a declared load path, compared between options (#2335, the load path item).

Driven through the production entry point like tests/test_design_screw_holes_2335.py.
No OpenSCAD, slicer, chat platform or printer is used.
"""
import asyncio
import math
import re
import shutil
from unittest import mock

import numpy as np
import pytest

from print_handy.core import design, design_options, design_sections

from tests import test_design_assembly_review_2230 as review_tests
from tests.core.test_assembly_adversarial_2230 import box, cells
from tests.test_design_assembly_adversarial_2230 import exports
from tests.test_design_assembly_review_2230 import handed_names, runner, slice_it
from tests.test_design_options_2230 import JOINED, SAFE, TWO_WAYS, declare, plan_post, saved_plan
from tests.test_design_screw_holes_2335 import drilled

design_env = review_tests.design_env

# Through the middle of the strip of TWO_WAYS, whose section is 40 x 10 mm everywhere.
LOAD = "// Load path shelf: [0, 20, 5] to [100, 20, 5]"
WITH_LOAD = declare(TWO_WAYS, LOAD)


def necked(x0, x1, width=20):
    """The 40 x 40 x 10 mm joined block with a narrower neck from x0 to x1."""
    side = (40 - width) / 2
    return cells([0, x0, x1, 40], [0, side, 40 - side, 40], [0, 10], lambda i, j, k: i != 1 or j == 1)


def strip(cfg, part4, source=WITH_LOAD):
    return slice_it(source, before_slice=exports(cfg, part4=part4))


def sections(run):
    return [option["load_paths"][0]["section_mm2"] for option in saved_plan(run)["options"]]


def smallest(*solids, start=(0, 5, 5), end=(100, 5, 5)):
    return design_sections.smallest_section([np.asarray(s, dtype=float) for s in solids], start, end)


def extruded(points, triangles, width=10):
    """A side view of (x, z) points and counterclockwise triangles, drawn out along y."""
    def at(n, y):
        return (points[n][0], y, points[n][1])
    edges = {(t[i], t[(i + 1) % 3]) for t in triangles for i in range(3)}
    out = [[at(n, 0) for n in t] for t in triangles] + [[at(n, width) for n in t[::-1]] for t in triangles]
    for a, b in edges:
        if (b, a) not in edges:
            out += [[at(a, 0), at(b, width), at(b, 0)], [at(a, 0), at(a, width), at(b, width)]]
    return out


# ------------------------------------------------ the declaration

@pytest.mark.parametrize("line, needle", [
    (LOAD.replace(" shelf:", ":"), "is not readable"),
    (LOAD.replace("shelf:", "shelf"), "is not readable"),
    (LOAD + "; force=20", "is not readable"),
    ("// Load path shelf: [0, 20, 5]", "is not readable"),
    ("// Load path shelf: 0, 0, 0 to 120, 0, 0", "is not readable"),
    ("// Load path shelf: 0, 20, 5 to 100, 20, 5", "is not readable"),
    ("// Load path shelf: (0, 20, 5) to (100, 20, 5)", "is not readable"),
    ("// Load path shelf: from 0, 20, 5 to the wall", "is not readable"),
    ("// Load path shelf 0 20 5 to 100 20 5", "is not readable"),
    (LOAD.replace("[0, 20, 5]", "[0, 20]"), "needs two points"),
    (LOAD.replace("[100, 20, 5]", "[0, 20, 5]"), "must run at least 1 mm"),
    (LOAD + "\n" + LOAD.replace("shelf", "Shelf"), "appears twice"),
    ("\n".join(LOAD.replace("shelf", f"p{n}") for n in range(9)), "at most 8"),
])
def test_a_malformed_load_path_line_is_refused_with_the_reason(line, needle):
    source = declare(TWO_WAYS, line)
    assert needle in design._parts_problem(source, design.design_parts(source))


@pytest.mark.parametrize("line", [
    "// Load path runs through the shelf", "// Load path: the left arm", "// Load: 2 kg",
    "// Load path: 2 kg goes down through part 3", "// Load path goes from the shelf to the wall",
    "// Load path note: keep the shelf thick", "// Load paths used below: shelf and hook",
])
def test_an_ordinary_comment_about_loads_is_not_a_declaration(line):
    source = declare(TWO_WAYS, line)
    names = design.design_parts(source)
    assert design._parts_problem(source, names) == ""
    assert design_options.read_options(source, names)["load_paths"] == []


def test_a_malformed_load_path_line_goes_back_to_the_design_model(tmp_path):
    calls = []

    def complete(messages):
        calls.append(messages)
        return WITH_LOAD.replace(" shelf:", ":") if len(calls) == 1 else WITH_LOAD

    engine = design.DesignEngine(tmp_path / "cache", complete, runner=runner,
                                 preview=lambda stl: None,
                                 cfg={"printer": {"bed_mm": [220, 220]},
                                      "design": {"repair_attempts": 1}})
    result = asyncio.run(engine.run_turn(engine.start_session("o", "c", "a strip"), "a strip"))
    assert len(calls) == 2
    assert "// Load path <name>: [x0, y0, z0] to [x1, y1, z1]" in str(calls[1])
    assert LOAD in result["scad"]


# ------------------------------------------------ known shapes

def test_a_bar_and_a_groove_thinner_than_any_grid():
    assert smallest(box(100, 10, 10)) == (pytest.approx(100), pytest.approx(0, abs=0.01), 0.0)
    groove = cells([0, 60, 60.4, 100], [0, 10], [0, 2, 10], lambda i, j, k: i != 1 or k == 0)
    area, at, _off = smallest(groove)
    assert (area, at) == (pytest.approx(20), pytest.approx(60.2, abs=0.21))


def test_a_round_hole_takes_its_width_from_the_section():
    area, at, off = smallest(drilled((100, 40, 10), (30, 20), [(12, 0)]), start=(0, 20, 5), end=(100, 20, 5))
    assert (area, at) == (pytest.approx(280, rel=0.001), pytest.approx(30, abs=0.01))
    assert off == pytest.approx(6, abs=0.01)  # the path crosses the hole


@pytest.mark.parametrize("y", [20, 23, 32])
def test_both_sides_of_a_hole_count_wherever_the_path_runs(y):
    part = drilled((100, 40, 10), (30, 20), [(12, 0)])
    assert smallest(part, start=(0, y, 5), end=(100, y, 5))[0] == pytest.approx(280, rel=0.001)


@pytest.mark.parametrize("y", [5, 9.99, 10.1])
@pytest.mark.parametrize("together", [True, False])
def test_a_bar_that_passes_close_by_but_is_not_joined_adds_nothing(together, y):
    # 0.5 mm apart all the way, in one file or as two parts, with the path in, on and just off the first bar.
    one, other = box(100, 10, 10), box(100, 30, 10, (0, 10.5, 0))
    solids = [np.concatenate([one, other])] if together else [one, other]
    assert smallest(*solids, start=(0, y, 5), end=(100, y, 5))[0] == pytest.approx(100)
    with pytest.raises(design_sections.SectionError, match="between parts that are not joined"):
        smallest(*solids, start=(0, 10.25, 5), end=(100, 10.25, 5))


def test_two_parts_joined_around_a_hole_both_count():
    # A ring made of two halves: apart where the path ends, touching farther on.
    def half(y0):
        return cells([0, 20, 40, 100], [y0, y0 + 10, y0 + 20], [0, 10],
                     lambda i, j, k: i != 1 or j == (1 if y0 else 0))
    assert smallest(half(0), half(20), start=(30, 20, 5), end=(100, 20, 5))[0] == pytest.approx(200)


@pytest.mark.parametrize("y", [20, 20.05, 20.4])
def test_a_path_that_ends_in_a_pin_hole_counts_both_sides_of_it(y):
    part = drilled((100, 40, 10), (30, 20), [(12, 0)])
    assert smallest(part, start=(30, y, 5), end=(100, y, 5))[0] == pytest.approx(280, rel=0.001)


def test_a_nearby_disconnected_strand_is_not_tied_into_the_section():
    near = box(100, 0.2, 10, (0, 0.5, 0))
    farther = box(100, 0.2, 10, (0, 1.2, 0))
    assert smallest(near, farther, start=(0, 0, 5), end=(100, 0, 5))[0] == pytest.approx(2)


def test_a_nearby_strand_joined_farther_along_is_not_tied_at_the_endpoint():
    # The bars share a body through a bridge from x=20 to x=40, but the path
    # starts beside one bar rather than between the bars at its endpoint.
    joined = cells([0, 20, 40, 100], [0, 0.2, 0.8, 1.0], [0, 10],
                   lambda i, j, k: i == 1 or j in (0, 2))
    assert smallest(joined, start=(0, -0.2, 5), end=(100, -0.2, 5))[0] == pytest.approx(2)


def test_a_path_far_from_material_is_not_measured_as_its_section():
    with pytest.raises(design_sections.SectionError, match="the start of the path is 25 mm away"):
        smallest(box(100, 10, 10, (0, 30, 0)))


def test_a_rib_that_stops_on_the_way_is_not_counted():
    def filled(i, j, k):
        return [True, i != 3, i == 1, i >= 1][j]
    part = cells([0, 40, 50, 70, 80, 100], [0, 4, 10, 14, 20], [0, 10], filled)
    assert smallest(part, start=(0, 2, 5), end=(100, 2, 5))[0] == pytest.approx(40)


def test_material_that_turns_back_on_the_way_is_refused_not_guessed():
    # An S: out along the bottom, back through the middle, and out again along the top.
    def filled(i, j, k):
        return [i <= 2, i == 2, i in (1, 2), i == 1, i >= 1][j]
    part = cells([0, 40, 50, 60, 100], [0, 2, 4, 6, 8, 10], [0, 10], filled)
    with pytest.raises(design_sections.SectionError, match="does not run along the path"):
        smallest(part, start=(0, 5, 5), end=(100, 5, 5))


def test_a_slanted_brace_beside_a_neck_counts():
    # A wall bracket: an arm cut down to 1 mm from x=40 to 60, a wall plate and a brace under it.
    # The brace has no corner on its way, so its cuts lie far apart from plane to plane.
    points = [(0, 0), (10, 0), (20, 0), (40, 0), (60, 0), (110, 0), (120, 0), (0, 10), (40, 10), (40, 1),
              (60, 1), (60, 10), (120, 10), (110, -80), (120, -80), (110, -72)]
    arm = [(0, 1, 7), (1, 2, 8), (1, 8, 7), (2, 3, 9), (2, 9, 8), (3, 4, 10), (3, 10, 9), (4, 5, 11),
           (4, 11, 10), (5, 12, 11), (5, 6, 12)]
    wall, brace = [(13, 14, 15), (15, 14, 6), (15, 6, 5)], [(1, 13, 15), (1, 15, 2)]
    ends = {"start": (1, 5, 0.5), "end": (119, 5, 0.5)}
    assert smallest(extruded(points, arm + wall + brace), **ends)[0] == pytest.approx(10 + 80)
    assert smallest(extruded(points, arm + wall), **ends)[0] == pytest.approx(10)


@pytest.mark.parametrize("steps", [10, 150, 370])
def test_the_root_of_a_notch_is_met_among_fine_detail(steps):
    # A V notch down to 2 mm, 10 mm wide on each side, and a finely stepped top farther on.
    top = [(0, 10), (40, 10), (50, 2), (60, 10)]
    top += [(70 + 20 * n / steps, 10.3 if n % 2 else 10) for n in range(steps + 1)] + [(100, 10)]
    count = len(top)
    triangles = [t for n in range(count - 1)
                 for t in ((n, n + 1, count + n + 1), (n, count + n + 1, count + n))]
    area, at, _off = smallest(extruded([(x, 0) for x, _z in top] + top, triangles),
                              start=(0, 5, 1), end=(100, 5, 1))
    assert (area, at) == (pytest.approx(20, rel=0.01), pytest.approx(50, abs=0.01))


def test_a_turned_bar_is_cut_across_its_path():
    turn = math.radians(30)
    c, s = math.cos(turn), math.sin(turn)
    turned = [[(x * c - z * s, y, x * s + z * c) for x, y, z in tri] for tri in box(100, 10, 10)]
    start, end = [(x * c - 5 * s, 5, x * s + 5 * c) for x in (1, 99)]
    assert smallest(turned, start=start, end=end)[0] == pytest.approx(100, rel=0.001)


def test_only_the_material_on_the_path_and_what_touches_it_is_measured():
    arm = cells([0, 70, 80, 100], [0, 4, 10], [0, 10], lambda i, j, k: i != 1 or j == 0)
    # A block beside the arm's neck would hide it if everything in the plane were added up.
    assert smallest(arm, box(40, 40, 10, (60, 30, 0)))[0] == pytest.approx(40)
    assert smallest(box(100, 10, 10), box(100, 10, 10, (0, 10, 0)))[0] == pytest.approx(200)


@pytest.mark.parametrize("start, end, named", [
    ((0, 40, 5), (100, 40, 5), "the start of the path is 30 mm away"),
    ((0, 5, 5), (100, 40, 5), "the end of the path is"),
])
def test_a_path_that_runs_beside_the_material_is_not_measured(start, end, named):
    with pytest.raises(design_sections.SectionError, match=named):
        smallest(box(140, 10, 10, (-20, 0, 0)), start=start, end=end)
    # A thin plate at 45 degrees to the path's own axes is beside it too, however wide it lies.
    c = math.sqrt(0.5)
    plate = [[(x, (y - z) * c, (y + z) * c) for x, y, z in tri] for tri in box(100, 100, 2, (0, -50, 20))]
    with pytest.raises(design_sections.SectionError, match="20 mm away"):
        smallest(plate, start=(0, 0, 0), end=(100, 0, 0))


def test_a_path_near_the_material_or_in_a_wide_hole_is_measured():
    assert smallest(box(100, 10, 10), start=(0, 14, 5), end=(100, 14, 5))[0] == pytest.approx(100)
    ring = drilled((100, 60, 10), (30, 30), [(40, 0)])
    assert smallest(ring, start=(30, 30, 5), end=(100, 30, 5))[0] == pytest.approx(200, rel=0.001)


def test_an_option_whose_material_is_beside_the_path_is_left_to_the_person(design_env):
    run = slice_it(declare(TWO_WAYS, "// Load path shelf: [0, 220, 5] to [100, 220, 5]"))
    assert handed_names(run) == SAFE
    assert "the load path 'shelf' was not checked: the start of the path is" in plan_post(run)


def test_a_tube_is_measured_without_its_hollow_and_a_gap_is_no_section():
    tube = cells([0, 100], [0, 3, 7, 10], [0, 3, 7, 10], lambda i, j, k: not (j == k == 1))
    assert smallest(tube)[0] == pytest.approx(84)
    area, at, off = smallest(box(40, 10, 10), box(40, 10, 10, (60, 0, 0)))
    assert area == 0 and 40 < at < 60 and off is None


def test_an_open_cut_is_refused_not_guessed():
    bar = box(100, 10, 10)
    side = next(i for i, tri in enumerate(bar) if len({p[0] for p in tri}) > 1)
    with pytest.raises(design_sections.SectionError):
        smallest(bar[:side] + bar[side + 1:])


# ------------------------------------------------ the comparison

def test_an_option_with_the_same_section_is_still_chosen_as_before(design_env):
    run = slice_it(WITH_LOAD)
    assert handed_names(run) == JOINED
    assert sections(run) == [pytest.approx(400), pytest.approx(400)]
    post = plan_post(run)
    assert "Smallest section on the load path: shelf 400 mm2" in post
    assert "Joints between parts are not judged." in post
    assert "Not measured for any option: strength" in post


def test_a_smaller_section_is_reported_and_left_to_the_person(design_env):
    run = strip(design_env, necked(10, 20))
    assert handed_names(run) == SAFE
    assert sections(run) == [pytest.approx(400), pytest.approx(200)]
    post = plan_post(run)
    assert "Not used on its own: the load path 'shelf' has a smaller section: 200 mm2 at its smallest, " \
           "400 mm2 in Option 1" in post
    assert "(-200 mm2 against Option 1)" in post and 'say "use option 2"' in post
    assert not re.search(r"\b(strong|strong enough|safe|will hold)\b", post, re.I)
    assert saved_plan(run)["options"][1]["rejected"] == []
    shutil.rmtree(run.folder)
    run = strip(design_env, necked(10, 20), declare(WITH_LOAD, "// Use option: 2"))
    assert handed_names(run) == JOINED
    assert "has a smaller section" in plan_post(run)


def test_material_that_moved_away_from_the_path_is_named():
    was = {"name": "shelf", "section_mm2": 100.0, "at_mm": 0.0, "off_mm": 0.0, "why": ""}
    assert design_options._load_losses([dict(was, off_mm=0.9)], [was]) == []
    assert "up to 25 mm away from it, 0 mm in Option 1" in \
        design_options._load_losses([dict(was, section_mm2=400.0, off_mm=25.0)], [was])[0]


# ------------------------------------------------ not measured is never kept

@pytest.mark.parametrize("limit, value, why", [
    ("print_handy.core.design_options.MAX_OPTION_FACES", 10, "the parts have too many faces"),
    ("print_handy.core.design_options.TIME_LIMIT_S", -1.0,
     "the time limit for comparing options ran out"),
])
def test_a_load_path_past_a_limit_is_said_to_be_unchecked(design_env, limit, value, why):
    with mock.patch(limit, value):
        run = slice_it(WITH_LOAD)
    assert handed_names(run) == SAFE
    assert f"shelf not checked ({why})" in plan_post(run)


def test_a_part_with_no_declared_place_leaves_the_load_path_unchecked(design_env):
    run = slice_it(WITH_LOAD.replace("// Assembly 4: translate=[60, 0, 0]\n", ""))
    assert handed_names(run) == SAFE
    assert "the load path 'shelf' was not checked: no declared place for joined block" in plan_post(run)


def test_without_a_load_path_line_the_reply_still_says_strength_is_not_checked(design_env):
    run = slice_it(TWO_WAYS)
    assert handed_names(run) == JOINED
    assert "Not measured for any option: strength" in plan_post(run)
    assert "load path" not in plan_post(run)
    assert saved_plan(run)["load_paths"] == []
