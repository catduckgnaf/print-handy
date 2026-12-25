"""The open area of declared vents compared between build options (#2335, the airflow item).

Driven through the production entry point like tests/test_design_screw_holes_2335.py:
a scripted design model, generated meshes and a recording intake. No OpenSCAD,
slicer, chat platform or printer is used.
"""
import asyncio
import re
import shutil
from unittest import mock

import numpy as np
import pytest

from print_handy.core import design, design_options, design_sections

from tests import test_design_assembly_review_2230 as review_tests
from tests.core.test_assembly_adversarial_2230 import box, cells
from tests.test_design_assembly_adversarial_2230 import exports
from tests.test_design_assembly_review_2230 import handed_names, multi, runner, slice_it
from tests.test_design_options_2230 import JOINED, SAFE, TWO_WAYS, declare, plan_post, saved_plan
from tests.test_design_screw_holes_2335 import drilled

design_env = review_tests.design_env

# In the strip of TWO_WAYS the vent is in the outer block (part 3), or in the joined block (part 4).
VENT = "// Vent rear intake: [85, 10, 0] to [95, 30, 10]; through=z"
WITH_VENT = declare(TWO_WAYS, VENT)


def slotted(x0, x1, y0, y1, width):
    """A width x 40 x 10 mm block with one rectangular opening through it."""
    return cells([0, x0, x1, width], [0, y0, y1, 40], [0, 10], lambda i, j, k: not (i == j == 1))


OUTER = slotted(5, 15, 10, 30, 20)


def strip(cfg, part4, source=WITH_VENT):
    return slice_it(source, before_slice=exports(cfg, part3=OUTER, part4=part4))


def areas(run):
    return [[row["open_mm2"] for row in option["vents"]] for option in saved_plan(run)["options"]]


# ------------------------------------------------ the declaration

@pytest.mark.parametrize("line, needle", [
    (VENT.replace("; through=z", ""), "is not readable"),
    (VENT.replace("=z", "=up"), "is not readable"),
    (VENT.replace("=z", "=-z"), "is not readable"),
    (VENT.replace(" rear intake:", ":"), "is not readable"),
    (VENT.replace("intake:", "intake"), "is not readable"),
    (VENT.replace("[85, 10, 0]", "[85, 10]"), "needs two corners"),
    (VENT.replace("[85, 10, 0]", "[99, 10, 0]"), "from its low corner to its high corner"),
    (VENT + "\n" + VENT.replace("rear", "REAR"), "appears twice"),
    ("\n".join(VENT.replace("rear intake", f"v{n}") for n in range(25)), "at most 24"),
])
def test_a_malformed_vent_line_is_refused_with_the_reason(line, needle):
    source = declare(TWO_WAYS, line)
    assert needle in design._parts_problem(source, design.design_parts(source))


@pytest.mark.parametrize("line", [
    "// Vent the enclosure before use", "// Vents: 6 slots, 3 mm wide", "// Vent slots: 3 mm wide",
    "// Ventilation: [see the notes]",
])
def test_an_ordinary_comment_about_vents_is_not_a_declaration(line):
    source = declare(TWO_WAYS, line)
    names = design.design_parts(source)
    assert design._parts_problem(source, names) == ""
    assert design_options.read_options(source, names)["vents"] == []


def test_a_malformed_vent_line_goes_back_to_the_design_model(tmp_path):
    calls = []

    def complete(messages):
        calls.append(messages)
        return WITH_VENT.replace("=z", "=up") if len(calls) == 1 else WITH_VENT

    engine = design.DesignEngine(tmp_path / "cache", complete, runner=runner,
                                 preview=lambda stl: None,
                                 cfg={"printer": {"bed_mm": [220, 220]},
                                      "design": {"repair_attempts": 1}})
    result = asyncio.run(engine.run_turn(engine.start_session("o", "c", "a strip"), "a strip"))
    assert len(calls) == 2
    assert "// Vent <name>: [x0, y0, z0] to [x1, y1, z1]; through=y" in str(calls[1])
    assert VENT in result["scad"]
    assert "// Vent <name>: [5, 0, 5] to" in calls[0][0]["content"]


# ------------------------------------------------ the measured area

def test_an_option_with_the_same_open_area_is_still_chosen_as_before(design_env):
    run = strip(design_env, slotted(25, 35, 10, 30, 40))
    assert handed_names(run) == JOINED
    assert areas(run) == [[pytest.approx(200)], [pytest.approx(200)]]
    post = plan_post(run)
    assert "Vent open area, straight through: rear intake 200 mm2." in post
    assert "rear intake 200 mm2 (+0 mm2 against Option 1)" in post
    assert "airflow" in post.split("Not measured for any option: ")[1]


@pytest.mark.parametrize("part4, area", [
    pytest.param(slotted(25, 35, 10, 20, 40), 100, id="half"),
    pytest.param(box(40, 40, 10), 0, id="closed"),
    pytest.param(slotted(25, 34, 10, 30, 40), 180, id="a-little-smaller"),
    pytest.param(cells([0, 25, 35, 40], [0, 10, 30, 40], [0, 9.8, 10],
                       lambda i, j, k: k == 1 or not (i == j == 1)), 0, id="thin-skin"),
])
def test_a_smaller_vent_is_reported_and_left_to_the_person(design_env, part4, area):
    run = strip(design_env, part4)
    assert handed_names(run) == SAFE
    assert areas(run)[1] == [pytest.approx(area, rel=0.01, abs=0.1)]
    post = plan_post(run)
    assert re.search(r"Not used on its own: the vent 'rear intake' has less open area: [\d.]+ mm2, "
                     r"200 mm2 in Option 1", post)
    assert 'say "use option 2"' in post
    assert saved_plan(run)["options"][1]["rejected"] == []
    shutil.rmtree(run.folder)
    run = strip(design_env, part4, declare(WITH_VENT, "// Use option: 2"))
    assert handed_names(run) == JOINED
    assert "has less open area" in plan_post(run)


def test_a_larger_vent_is_reported_and_never_the_reason_for_a_choice(design_env):
    wide = VENT.replace("[95, 30, 10]", "[98, 30, 10]")
    source = declare(TWO_WAYS, wide, "// Print 4: after=[1]")
    run = strip(design_env, slotted(25, 38, 10, 30, 40), source)
    assert areas(run) == [[pytest.approx(200, rel=0.01)], [pytest.approx(260, rel=0.01)]]
    assert re.search(r"rear intake 260 mm2 \(\+[\d.]+ mm2 against Option 1\)", plan_post(run))
    assert handed_names(run) == SAFE  # it needs a second plate


def test_a_round_vent_and_a_turned_part_match_the_known_area(design_env):
    """A 32-sided hole of 12 mm: 16 r^2 sin(pi / 16)."""
    known = 16 * 6 ** 2 * np.sin(np.pi / 16)
    hole = drilled((40, 40, 10), (15, 20), [(12, 0)])
    for place, line in (("translate=[0, 0, 0]", "[7, 12, 0] to [23, 28, 10]; through=z"),
                        ("translate=[0, 0, 40]; rotate=[0, 90, 0]",
                         "[0, 12, 17] to [10, 28, 33]; through=x")):
        source = declare(multi([("body", (40, 40, 10)), ("cover", (40, 40, 3))],
                               assembly=[(1, place), (2, "translate=[60, 0, 0]")]),
                         f"// Vent fan: {line}")
        run = slice_it(source, before_slice=exports(design_env, part1=hole))
        assert areas(run) == [[pytest.approx(known, rel=0.01)]], plan_post(run)
        shutil.rmtree(run.folder)


def test_a_line_on_a_shared_edge_counts_once():
    """The lines of this grid run exactly along the diagonals of the block's faces."""
    tris = np.asarray(box(10, 10, 10), dtype=float)
    lines = np.arange(0.5, 10)
    inside, crossed = design_sections.look_along(tris, lines, lines, 5.0, 6.0)
    assert inside.all() and not crossed.any()
    inside, crossed = design_sections.look_along(tris, lines, lines, -1.0, 11.0)
    assert crossed.all() and not inside.any()


# ------------------------------------------------ not measured is never kept

@pytest.mark.parametrize("limit, value, why", [
    ("print_handy.core.design_options.MAX_OPTION_FACES", 10, "the parts have too many faces"),
    ("print_handy.core.design_options.TIME_LIMIT_S", -1.0,
     "the time limit for comparing options ran out"),
])
def test_a_vent_past_a_limit_is_said_to_be_unchecked(design_env, limit, value, why):
    with mock.patch(limit, value):
        run = strip(design_env, slotted(25, 35, 10, 30, 40))
    assert handed_names(run) == SAFE
    assert f"rear intake not checked ({why})" in plan_post(run)


def test_a_part_with_no_declared_place_leaves_the_vent_unchecked(design_env):
    run = strip(design_env, slotted(25, 35, 10, 30, 40),
                WITH_VENT.replace("// Assembly 4: translate=[60, 0, 0]\n", ""))
    assert handed_names(run) == SAFE
    assert "the vent 'rear intake' was not checked: no declared place for joined block" \
        in plan_post(run)


def test_without_a_vent_line_the_reply_still_says_airflow_is_not_checked(design_env):
    run = slice_it(TWO_WAYS)
    assert handed_names(run) == JOINED
    post = plan_post(run)
    assert "airflow" in post.split("Not measured for any option: ")[1]
    assert "Vent open area" not in post
    assert saved_plan(run)["vents"] == []
