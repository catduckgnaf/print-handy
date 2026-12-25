"""Declared screw holes compared between build options (#2335, the fastener item).

The flow tests drive the production entry point the way
tests/test_design_options_2230.py does: one design message, a rendered turn and
Slice it, with a scripted design model, generated meshes and a recording intake.
No OpenSCAD, slicer, chat platform or printer is used.
"""
import asyncio
import math
import re
import shutil
from unittest import mock

import pytest

from print_handy.core import assembly_check, design, design_options
from print_handy.core.geometry_layout import write_binary_stl

from tests import test_design_assembly_review_2230 as review_tests
from tests.core.test_assembly_adversarial_2230 import box, cells, flipped
from tests.test_design_assembly_adversarial_2230 import exports
from tests.test_design_assembly_review_2230 import handed_names, multi, runner, slice_it
from tests.test_design_may_join_2334 import BED_CFG, _fake_union_runner, _review, _strip_fixture
from tests.test_design_options_2230 import JOINED, SAFE, TWO_WAYS, declare, plan_post, saved_plan

design_env = review_tests.design_env

# In the strip of TWO_WAYS the hole is in the outer block (part 3), or in the joined block (part 4).
SCREW = "// Screw left ear: at=[90, 20, 10]; direction=-z; diameter=4.3; length=10"
WITH_SCREW = declare(TWO_WAYS, SCREW)


def drilled(size, at, steps, sides=32):
    """A closed box with one round hole, drawn as a polygon, drilled from its top.

    ``steps`` is [(diameter, the height it goes down to)] from the top down, each
    narrower than the one before. A last height of 0 makes a through hole.
    """
    (w, d, h), (cx, cy) = size, at
    turn = 2 * math.pi / sides
    corners = [math.atan2(y - cy, x - cx) % (2 * math.pi) for x in (0, w) for y in (0, d)]
    angles = sorted({round(a, 9) for a in [*(k * turn for k in range(sides)), *corners]})

    def ring(diameter, z):
        points = []
        for a in angles:
            r = diameter / 2 * math.cos(turn / 2) / math.cos(a % turn - turn / 2)
            points.append((round(cx + r * math.cos(a), 5), round(cy + r * math.sin(a), 5), z))
        return points

    def outline(z):
        points = []
        for a in angles:
            c, s = math.cos(a), math.sin(a)
            r = min(((size if way > 0 else 0) - center) / way
                    for way, size, center in ((c, w, cx), (s, d, cy)) if abs(way) > 1e-9)
            points.append((round(cx + r * c, 5), round(cy + r * s, 5), z))
        return points

    def band(one, two):
        out = []
        for i in range(len(one)):
            a, b, c, e = one[i - 1], one[i], two[i], two[i - 1]
            out += [[a, b, c], [a, c, e]]
        return out

    def disc(points, z):
        return [[points[i - 1], points[i], (cx, cy, z)] for i in range(len(points))]

    tris, edge = band(outline(0), outline(h)) + band(outline(h), ring(steps[0][0], h)), None
    for number, (diameter, low) in enumerate(steps):
        top = ring(diameter, h if edge is None else edge)
        tris += band(top, ring(diameter, low))
        if number + 1 < len(steps):
            tris += band(ring(diameter, low), ring(steps[number + 1][0], low))
        edge = low
    if edge > 0:
        return tris + disc(ring(steps[-1][0], edge), edge) + flipped(disc(outline(0), 0))
    return tris + band(ring(steps[-1][0], 0), outline(0))


def outer(**kw):
    return drilled((20, 40, 10), (10, 20), [(4.3, 0)], **kw)


def joined(x=30, steps=((4.3, 0),), **kw):
    return drilled((40, 40, 10), (x, 20), list(steps), **kw)


def strip(cfg, part4, source=WITH_SCREW, part3=None):
    return slice_it(source, before_slice=exports(cfg, part3=part3 or outer(), part4=part4))


def screw_states(run):
    return [[row["state"] for row in option["screws"]] for option in saved_plan(run)["options"]]


def test_the_drilled_test_part_is_one_closed_solid(tmp_path):
    for number, steps in enumerate(([(4.3, 0)], [(4.3, 5)], [(8, 4), (4.3, 0)])):
        part = assembly_check.describe_part(
            write_binary_stl(joined(steps=steps), tmp_path / f"{number}.stl"))
        assert assembly_check._closed(part.info) and part.info["shell_count"] == 1
        assert not part.info["inside_out"]
        assert list(part.dims) == pytest.approx([40, 40, 10])


# ------------------------------------------------ the declaration

@pytest.mark.parametrize("line, needle", [
    (SCREW.replace("; length=10", ""), "needs length="),
    (SCREW.replace("at=[90, 20, 10]; ", ""), "needs at="),
    (SCREW.replace("[90, 20, 10]", "[90, 20]"), "needs at= as one point"),
    (SCREW.replace("=-z", "=down"), "needs direction= as the way the screw travels"),
    (SCREW.replace("4.3", "M4"), "needs diameter= from 1 to 50 mm"),
    (SCREW.replace("4.3", "0"), "needs diameter= from 1 to 50 mm"),
    (SCREW.replace("length=10", "length=-10"), "needs length= from 1 to 500 mm"),
    (SCREW + "; thread=M4", "may only set at=, direction=, diameter=, length="),
    (SCREW + "; length=12", "sets length= twice"),
    (SCREW + "\n" + SCREW.replace("left", "LEFT"), "appears twice"),
    (SCREW.replace(" left ear:", ":"), "is not readable"),
    (SCREW.replace("ear:", "ear"), "is not readable"),
    ("// Screw left ear: [90, 20, 10]; -z; 4.3; 10", "may only set"),
    ("\n".join(SCREW.replace("left ear", f"s{n}") for n in range(25)), "at most 24"),
])
def test_a_malformed_screw_line_is_refused_with_the_reason(line, needle):
    source = declare(TWO_WAYS, line)
    assert needle in design._parts_problem(source, design.design_parts(source))


@pytest.mark.parametrize("line", [
    "// Screw the lid down last", "// Screws: 4 M4 x 12", "// Screw size: M4",
    "// Screw hole at [10, 20, 8]", "// Screw-on lid: diameter=40", "// Screwdriver access: length=80",
])
def test_an_ordinary_comment_about_screws_is_not_a_declaration(line):
    source = declare(TWO_WAYS, line)
    names = design.design_parts(source)
    assert design._parts_problem(source, names) == ""
    assert design_options.read_options(source, names)["screws"] == []


def test_a_malformed_screw_line_goes_back_to_the_design_model(tmp_path):
    calls = []

    def complete(messages):
        calls.append(messages)
        return WITH_SCREW.replace("=-z", "=down") if len(calls) == 1 else WITH_SCREW

    engine = design.DesignEngine(tmp_path / "cache", complete, runner=runner,
                                 preview=lambda stl: None,
                                 cfg={"printer": {"bed_mm": [220, 220]},
                                      "design": {"repair_attempts": 1}})
    result = asyncio.run(engine.run_turn(engine.start_session("o", "c", "a strip"), "a strip"))
    assert len(calls) == 2
    assert "needs direction= as the way the screw travels" in str(calls[1])
    assert SCREW in result["scad"]
    assert "// Screw <name>: at=" in calls[0][0]["content"]


# ------------------------------------------------ kept, lost, moved, blocked

@pytest.mark.parametrize("part4", [
    joined(), joined(sides=16), joined(sides=96), joined(steps=[(4.1, 0)]), joined(x=30.1),
])
def test_an_option_that_keeps_the_hole_is_still_chosen_as_before(design_env, part4):
    run = strip(design_env, part4)
    assert handed_names(run) == JOINED
    post = plan_post(run)
    assert "Declared screw holes found open, with a wall around them and a straight way in: " \
           "left ear. Room for the screw head and a tool is not checked." in post
    assert "fastener fit, thread and torque" in post
    assert screw_states(run) == [["kept"], ["kept"]]


def test_a_blind_hole_exactly_as_deep_as_declared_is_kept(design_env):
    run = strip(design_env, joined(steps=[(4.3, 5)]), declare(TWO_WAYS, SCREW.replace("length=10", "length=5")))
    assert handed_names(run) == JOINED
    assert screw_states(run) == [["kept"], ["kept"]]


NOTCHED = cells([0, 20, 40], [0, 10, 30, 40], [0, 10], lambda i, j, k: not (i == j == 1))
BLOCKED = declare(TWO_WAYS, "// Screw left ear: at=[90, 20, 5]; direction=+z; diameter=4.3; length=5")
FILLED = "the screw hole 'left ear' is moved, smaller, too shallow or filled: there is material of " \
         "joined block inside the declared 4.3 mm hole"
WAY_IN = "the straight way in for the screw 'left ear' is blocked by joined block"
# The same hole entered from its other end, where a hole that stops short leaves a cap.
FROM_BELOW = declare(TWO_WAYS, "// Screw left ear: at=[90, 20, 0]; direction=+z; diameter=4.3; length=10")
GONE = "the screw hole 'left ear' is gone: no printed part has a wall around a 4.3 mm hole"


@pytest.mark.parametrize("source, part4, reason", [
    pytest.param(WITH_SCREW, box(40, 40, 10), FILLED, id="filled"),
    pytest.param(WITH_SCREW, joined(x=32), FILLED, id="moved"),
    pytest.param(WITH_SCREW, joined(x=30.3), FILLED, id="moved-a-little"),
    pytest.param(WITH_SCREW, joined(steps=[(3.9, 0)]), FILLED, id="smaller"),
    pytest.param(WITH_SCREW, joined(steps=[(4.3, 5)]), FILLED, id="too-shallow"),
    pytest.param(WITH_SCREW, joined(steps=[(4.3, 0.2)]), FILLED, id="thin-skin"),
    pytest.param(WITH_SCREW, joined(steps=[(4.3, 0.1)]), FILLED, id="cap-0.1-at-the-far-end"),
    pytest.param(WITH_SCREW, joined(steps=[(4.3, 0.05)]), FILLED, id="cap-0.05-at-the-far-end"),
    pytest.param(WITH_SCREW, joined(steps=[(6, 0)]), GONE, id="wider"),
    pytest.param(WITH_SCREW, NOTCHED, GONE, id="no-material-there"),
    pytest.param(WITH_SCREW, joined(steps=[(8, 4), (4.3, 0)]),
                 "part of the screw hole 'left ear' is gone: 4 mm of it has a wall around it, "
                 "10 mm in Option 1", id="part-of-it-gone"),
    pytest.param(BLOCKED, joined(steps=[(4.3, 5)]), WAY_IN, id="blocked"),
    # A cap inside the first SCREW_TOLERANCE_MM of the hole is before the filled check's start; the way in
    # is checked up to there, so no depth between the two is left out (0.15 is the depth they share).
    pytest.param(FROM_BELOW, joined(steps=[(4.3, 0.05)]), WAY_IN, id="cap-0.05-at-the-entry"),
    pytest.param(FROM_BELOW, joined(steps=[(4.3, 0.1)]), WAY_IN, id="cap-0.1-at-the-entry"),
    pytest.param(FROM_BELOW, joined(steps=[(4.3, 0.15)]), FILLED, id="cap-0.15-at-the-entry"),
])
def test_a_lost_moved_or_blocked_hole_is_named_and_left_to_the_person(design_env, source, part4,
                                                                      reason):
    run = strip(design_env, part4, source)
    assert handed_names(run) == SAFE
    post = plan_post(run)
    assert f"Not used on its own: {reason}" in post and 'say "use option 2"' in post
    assert screw_states(run) == [["kept"], ["not_kept"]]
    assert saved_plan(run)["options"][1]["rejected"] == []
    assert not re.search(r"\b(strong|safe|will fit)\b", post, re.I)
    shutil.rmtree(run.folder)
    # It stays the person's choice, and the reply still names the hole.
    run = strip(design_env, part4, declare(source, "// Use option: 2"))
    assert handed_names(run) == JOINED
    assert f"Screw holes: {reason}" in plan_post(run)
    assert "Declared screw holes found open" not in plan_post(run)


def body(cover="translate=[60, 0, 0]", place="translate=[0, 0, 0]", line=None):
    """Two placed parts whose only build declaration is the screw line."""
    return declare(multi([("body", (40, 40, 10)), ("cover", (40, 40, 3))],
                         assembly=[(1, place), (2, cover)]),
                   line or "// Screw post: at=[15, 20, 10]; direction=-z; diameter=4.3; length=10")


HOLE = drilled((40, 40, 10), (15, 20), [(4.3, 0)])


def test_a_hole_missing_from_the_design_itself_is_said_and_stops_nothing(design_env):
    run = slice_it(body())
    assert len(handed_names(run)) == 2
    assert "Screw holes: the screw hole 'post' is moved, smaller, too shallow or filled: there is " \
           "material of body inside" in plan_post(run)
    assert "Declared screw holes found open" not in run.text


def test_a_cover_over_the_hole_is_named_and_a_reference_part_is_a_note(design_env):
    run = slice_it(body("translate=[0, 0, 30]"), before_slice=exports(design_env, part1=HOLE))
    assert "the straight way in for the screw 'post' is blocked by cover" in plan_post(run)
    assert screw_states(run) == [["not_kept"]]
    shutil.rmtree(run.folder)
    run = slice_it(body("role=reference; translate=[0, 0, 30]"),
                   before_slice=exports(design_env, part1=HOLE))
    assert "Note: the reference part cover is in the straight way in for the screw 'post'." \
        in plan_post(run)
    assert screw_states(run) == [["reference_in_way"]]
    assert "a reference part is in the straight way in for the screw hole 'post', so it was not confirmed kept" \
        in plan_post(run)
    assert "Declared screw holes found open" not in run.text


@pytest.mark.parametrize("line", [
    "// Screw post: at=[10, 20, 25]; direction=-x; diameter=4.3; length=10",
    "// Screw post: at=[0, 20, 25]; direction=+x; diameter=4.3; length=10",
])
def test_the_hole_is_judged_where_the_turned_part_is_placed(design_env, line):
    run = slice_it(body(place="translate=[0, 0, 40]; rotate=[0, 90, 0]", line=line),
                   before_slice=exports(design_env, part1=HOLE))
    assert screw_states(run) == [["kept"]], plan_post(run)


def test_a_screw_through_two_parts_is_judged_in_both(design_env):
    line = "// Screw post: at=[15, 20, 13]; direction=-z; diameter=4.3; length=13"
    lid = drilled((40, 40, 3), (15, 20), [(4.3, 0)])
    source = body("translate=[0, 0, 10]", line=line)
    run = slice_it(source, before_slice=exports(design_env, part1=HOLE, part2=lid))
    row = saved_plan(run)["options"][0]["screws"][0]
    assert (row["state"], row["wall_mm"]) == ("kept", pytest.approx(13, abs=0.05))
    shutil.rmtree(run.folder)
    run = slice_it(source, before_slice=exports(design_env, part2=lid))
    assert "there is material of body inside" in plan_post(run)


# ------------------------------------------------ not measured is never kept

@pytest.mark.parametrize("limit, value, why", [
    ("print_handy.core.assembly_check.MAX_PAIR_WORK", 10,
     "it passed the limit on how much one comparison looks at"),
    ("print_handy.core.design_options.MAX_OPTION_FACES", 10, "the parts have too many faces"),
    ("print_handy.core.design_options.TIME_LIMIT_S", -1.0,
     "the time limit for comparing options ran out"),
])
def test_a_hole_past_a_limit_is_said_to_be_unchecked(design_env, limit, value, why):
    with mock.patch(limit, value):
        run = strip(design_env, joined())
    assert handed_names(run) == SAFE
    assert f"the screw hole 'left ear' was not checked: {why}" in plan_post(run)
    assert "Declared screw holes found open" not in run.text


def test_a_part_with_no_declared_place_leaves_the_hole_unchecked(design_env):
    run = strip(design_env, joined(), WITH_SCREW.replace("// Assembly 4: translate=[60, 0, 0]\n", ""))
    assert handed_names(run) == SAFE
    assert "the screw hole 'left ear' was not checked: no declared place for joined block" \
        in plan_post(run)
    assert screw_states(run) == [["kept"], ["not_checked"]]


def test_an_open_mesh_leaves_the_hole_unchecked(design_env):
    run = slice_it(body(), before_slice=exports(design_env, part1=HOLE[1:]))
    assert "the screw hole 'post' was not checked: body is not one closed solid" in plan_post(run)
    assert screw_states(run) == [["not_checked"]]


def test_without_a_screw_line_the_reply_still_says_fastener_fit_is_not_checked(design_env):
    run = slice_it(TWO_WAYS)
    assert handed_names(run) == JOINED
    assert "Not measured for any option: strength, heat or creep, fastener fit" in plan_post(run)
    assert "crew hole" not in plan_post(run)
    assert saved_plan(run)["screws"] == []


def test_a_joined_option_that_fills_the_hole_is_not_said_to_keep_it(tmp_path):
    paths, record = _strip_fixture(tmp_path, hardware="4 M4 screws")
    write_binary_stl(outer(), paths[2])
    record["design_options"]["screws"] = design_options.read_options(
        SCREW, ["base plate", "inner block", "outer block"])["screws"]

    def text(tris):
        out = design_options.minimize(paths, record, cfg=BED_CFG, review=_review,
                                      join_runner=_fake_union_runner(tris))
        assert out["plan"]["chosen"] == 1
        return "\n".join(out["lines"])

    lost = text(box(40, 40, 10))
    assert "Screw holes: the screw hole 'left ear' is moved, smaller, too shallow or filled" in lost
    assert "kept as drawn" not in lost
    assert "leftover screw holes (4 M4 screws) are kept as drawn" in text(joined())
