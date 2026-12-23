"""What section 6 of #2230 still lacked: G4, G5, G7, H3, H4 and H5 through Slice it.

Every flow test drives the production entry point the way
tests/test_design_assembly_review_2230.py does: one design message, a rendered
turn, Slice it, with a scripted design model, generated meshes and a recording
intake. No OpenSCAD, slicer, chat platform or printer is used.
"""
import io
import json
import shutil
from unittest import mock

import numpy as np
import pytest
from PIL import Image

from print_handy.bot import web
from print_handy.core import assembly_preview, design, design_options, split_fit

from tests.core.test_assembly_adversarial_2230 import box, cells
from tests.test_design_assembly_adversarial_2230 import exports
from tests.test_design_assembly_review_2230 import (  # noqa: F401 (design_env is a fixture)
    ARM, BASE, assert_blocked, design_env, handed_names, multi, slice_it)
from tests.test_design_options_2230 import (JOINED, SAFE, TWO_WAYS, declare, plan_post, plates_of,
                                            saved_plan)


# ------------------------------------------------ G7: each option assembled

def test_each_option_is_drawn_assembled_and_posted_with_the_comparison(design_env):  # noqa: F811
    run = slice_it(TWO_WAYS)
    assert handed_names(run) == JOINED
    names = [f"part-plan-turn-1-option-{n}.png" for n in (1, 2)]
    assert [o["assembled_preview"] for o in saved_plan(run)["options"]] == names
    post = plan_post(run)
    for name in names:
        assert f"MEDIA:{run.folder / name}" in post.splitlines()
        assert Image.open(run.folder / name).width == 2 * assembly_preview.TILE_PX
    assert "They are not a check of fit." in post


def test_an_option_with_an_unplaced_part_gets_no_picture_and_the_reply_says_so(
        design_env):  # noqa: F811
    run = slice_it(TWO_WAYS.replace("// Assembly 4: translate=[60, 0, 0]\n", ""))
    assert handed_names(run) == SAFE
    assert ("No assembled picture of option 2: joined block has no declared place in the "
            "assembly.") in plan_post(run)
    assert saved_plan(run)["options"][1]["assembled_preview"] is None
    assert not (run.folder / "part-plan-turn-1-option-2.png").exists()
    assert (run.folder / "part-plan-turn-1-option-1.png").is_file()


@pytest.mark.parametrize("limit, value, reason", [
    ("print_handy.core.design_options.PREVIEW_LIMIT_S", -1.0, "the time limit for drawing ran out"),
    ("print_handy.core.assembly_preview.MAX_PIXELS", 10, "too detailed to draw here"),
    ("print_handy.core.assembly_preview.render", mock.Mock(side_effect=OSError("disk")),
     "the picture could not be drawn"),
])
def test_a_picture_that_cannot_be_drawn_is_said_and_never_stops_the_design(
        design_env, limit, value, reason):  # noqa: F811
    with mock.patch(limit, value):
        run = slice_it(TWO_WAYS)
    assert handed_names(run) == JOINED
    assert reason in plan_post(run) and "MEDIA:" not in plan_post(run)
    assert not list(run.folder.glob("part-plan-turn-1-option-*.png"))


def test_a_part_behind_another_is_hidden_by_it(tmp_path):
    """The small block stands on a big plate, then under it: only the first
    shows from above. Sorting whole triangles by depth gets this wrong."""
    from print_handy.core.geometry_layout import write_binary_stl
    plate = write_binary_stl(box(200, 200, 5), tmp_path / "plate.stl")
    block = write_binary_stl(box(20, 20, 10), tmp_path / "block.stl")

    def orange(z):
        png = assembly_preview.render(
            [("plate", plate, {"translate_mm": [0, 0, 0]}, False),
             ("block", block, {"translate_mm": [160, 160, z]}, False)], title="Option 1")
        pixels = np.asarray(Image.open(io.BytesIO(png)))[24:24 + assembly_preview.TILE_PX,
                                                         assembly_preview.TILE_PX:].astype(int)
        return int((pixels[..., 0] > pixels[..., 2] + 60).sum())
    assert orange(5) > 1000
    assert orange(-10) == 0


def test_the_web_ui_serves_an_options_picture_only_from_its_own_session(design_env):  # noqa: F811
    run = slice_it(TWO_WAYS)
    root, sid = run.folder.parent, run.folder.name
    picture = run.folder / "part-plan-turn-1-option-2.png"
    assert design.preview_turn(root, picture) == (sid, 1, 2)
    assert web.preview_url(sid, 1, 2) == f"/designs/{sid}/preview?turn=1&option=2"
    assert design.turn_preview(root, sid, "1", "2") == picture
    for option in ("9", "../2", "x"):
        assert design.turn_preview(root, sid, "1", option) is None


# ------------------------------------------------ G4, H3: footprints

def profile(cfg, folder, **settings):
    folder.mkdir(exist_ok=True)
    (folder / "process.json").write_text(json.dumps(settings), encoding="utf-8")
    cfg["orca"] = {"templates": folder}


SKIRT = {"skirt_loops": "10", "skirt_distance": "5", "initial_layer_line_width": "0.5"}

WIDE = (("front half", (95, 190, 10)), ("back half", (95, 190, 10)))


def test_a_skirt_in_the_printers_profile_takes_room_on_the_plate(design_env, tmp_path):  # noqa: F811
    profile(design_env, tmp_path / "orca", skirt_loops="0")
    run = plates_of(parts=WIDE)
    assert "on 1 plate" in run.text and "skirt in the printer" not in run.text
    profile(design_env, tmp_path / "orca", **SKIRT)
    run = plates_of(parts=WIDE)
    assert "on 2 plates" in run.text
    assert "Room is kept for the 10 mm skirt in the printer's slicer profile." in run.text
    assert "Provisional: nothing is sliced yet" in run.text


@pytest.mark.parametrize("kind, own", [("perobject", True), ("combined", False), (None, False)])
def test_a_skirt_around_each_part_keeps_the_parts_two_skirts_apart(tmp_path, kind, own):
    """Both values OrcaSlicer writes for skirt_type, and a profile that names none."""
    cfg = {"printer": {"bed_mm": [220, 220]}}
    profile(cfg, tmp_path / "orca", **SKIRT, **({"skirt_type": kind} if kind else {}))
    bed, problem = design_options._bed(cfg)
    assert problem == "" and bed["own_skirts"] is own
    assert bed["skirt"] == 10.0
    assert (bed["spacing"] >= 20.0) is own


@pytest.mark.parametrize("settings", [
    {}, dict(SKIRT, skirt_loops="many"), dict(SKIRT, skirt_distance="nan"),
    dict(SKIRT, initial_layer_line_width="0"), dict(SKIRT, initial_layer_line_width="120%"),
    dict(SKIRT, skirt_type="individual")])
def test_a_skirt_that_cannot_be_read_is_said_not_guessed(design_env, tmp_path, settings):  # noqa: F811
    profile(design_env, tmp_path / "orca", **settings)
    run = plates_of()
    assert "No room is kept for a skirt: the skirt in the printer's slicer profile could not be " \
           "read." in run.text


def test_one_skirt_around_two_parts_may_not_cross_a_zone_between_them(tmp_path):
    """Each part and its own margin clear the zone; the skirt around both does not."""
    part = {"hull": [(0, 0), (40, 0), (40, 90), (0, 90)], "print": {}, "index": 1}
    members = [(part, 0.0), (dict(part, index=2), 0.0)]
    bed = {"xy": (120, 100), "exclusions": [(55, 40, 65, 60)], "spacing": 2.0, "tower": 0.0,
           "tower_gap": 0.0, "own_skirts": False, "skirt": 0.0}
    assert design_options._place(members, bed, edge=1.0) is not None
    assert design_options._place(members, dict(bed, skirt=2.0), edge=3.0) is None
    assert design_options._place(members, dict(bed, skirt=2.0, own_skirts=True),
                                 edge=3.0) is not None


def test_a_brim_over_an_exclusion_is_named_and_supports_are_called_an_allowance(
        design_env):  # noqa: F811
    with mock.patch.object(split_fit, "_declared_exclusions",
                           return_value=[(0.0, 0.0, 220.0, 25.0)]):
        run = plates_of("// Print 1: brim=10", "// Print 2: supports=slicer",
                        parts=(("tray", (190, 190, 10)), ("arm", (20, 20, 10))))
    assert "tray, fits only without its normal margin, brim, skirt or tower." in run.text
    assert "Supports are counted as a fixed 5 mm around arm, not measured." in run.text


# ------------------------------------------------ G5, H4: declared openings

THROUGH = cells([0, 15, 25, 40], [0, 15, 25, 40], [0, 10], lambda i, j, k: not i == j == 1)
RECESS = cells([0, 15, 25, 40], [0, 15, 25, 40], [0, 5, 10],
               lambda i, j, k: not (i == j == 1 and k == 1))


def opening(line, cover, *, role=""):
    return declare(multi([("body", (40, 40, 10)), ("cover", (40, 40, 3)), ("clip", (9, 9, 3))],
                         assembly=[(1, "translate=[0, 0, 0]"), (2, f"{role}translate={cover}"),
                                   (3, "translate=[-60, 0, 0]")]), line)


NUT = "// Keep clear nut recess: [15, 15, 5] to [25, 25, 10]; open=+z"
INTAKE = "// Keep clear intake: [15, 15, 0] to [25, 25, 10]; open=-z"


@pytest.mark.parametrize("line, body, cover, needle", [
    (NUT, RECESS, [0, 0, 10], "cover blocks the way into 'nut recess' from +Z"),
    (NUT, RECESS, [0, 0, 60], "cover blocks the way into 'nut recess' from +Z"),
    (NUT.replace("+z", "-z"), RECESS, [60, 0, 0], "body blocks the way into 'nut recess' from -Z"),
    (INTAKE, THROUGH, [0, 0, -3], "cover blocks the way into 'intake' from -Z"),
    # Half covered is not open.
    (INTAKE, THROUGH, [20, 0, -3], "cover blocks the way into 'intake' from -Z"),
])
def test_a_covered_opening_stops_the_handoff(design_env, line, body, cover, needle):  # noqa: F811
    run = slice_it(opening(line, cover), before_slice=exports(design_env, part1=body))
    assert run.handed is None
    assert needle in run.text and "Shown clear" not in run.text


@pytest.mark.parametrize("line, body, shown", [
    (NUT, RECESS, "nut recess (open to +Z)"), (INTAKE, THROUGH, "intake (open to -Z)")])
def test_an_opening_that_can_be_reached_is_shown_clear(design_env, line, body, shown):  # noqa: F811
    """The box is drawn exactly to the walls, which is not touching them."""
    run = slice_it(opening(line, [60, 0, 0]), before_slice=exports(design_env, part1=body))
    assert len(handed_names(run)) == 3
    assert f"Shown clear of every placed part: {shown}." in run.text


def test_an_opening_is_never_called_clear_past_what_was_measured(design_env):  # noqa: F811
    # The cover has no declared place, so it may be anywhere.
    source = opening(NUT, [0, 0, 10]).replace("// Assembly 2: translate=[0, 0, 10]\n", "")
    run = slice_it(source, before_slice=exports(design_env, part1=RECESS))
    assert "were not checked against cover, which has no declared place" in run.text
    assert "Shown clear" not in run.text
    shutil.rmtree(run.folder)
    # Reference geometry over it may be fitted later: said, not judged.
    run = slice_it(opening(NUT, [0, 0, 10], role="role=reference; "),
                   before_slice=exports(design_env, part1=RECESS))
    assert run.handed is not None
    assert "the reference part cover is in the way into 'nut recess' from +Z" in run.text
    assert "Shown clear" not in run.text
    shutil.rmtree(run.folder)
    # The same goes for a reference part inside a zone with no side to reach it from.
    inside = multi([("body", (40, 40, 10)), ("clip", (9, 9, 3)), ("nut", (9, 9, 3))],
                   assembly=[(1, "translate=[0, 0, 0]"), (2, "translate=[-60, 0, 0]"),
                             (3, "role=reference; translate=[15.5, 15.5, 6]")])
    run = slice_it(declare(inside, "// Keep clear nut recess: [15.2, 15.2, 5.2] to [24.8, 24.8, 9.9]"),
                   before_slice=exports(design_env, part1=RECESS))
    assert run.handed is not None
    assert "the reference part nut is in the keep-clear zone 'nut recess'" in run.text
    assert "Shown clear" not in run.text
    shutil.rmtree(run.folder)
    # An opening nobody declared stays unchecked.
    run = slice_it(opening("// Requires: airflow", [0, 0, 10]),
                   before_slice=exports(design_env, part1=RECESS))
    assert run.handed is not None and "Shown clear" not in run.text
    assert "whether holes, nut recesses, ports and air intakes stay open" in run.text


@pytest.mark.parametrize("way", ["up", "z", "+w", ""])
def test_an_unreadable_opening_goes_back_to_the_model(way):
    source = opening(NUT.replace("+z", way), [0, 0, 10])
    assert "is not readable" in design._parts_problem(source, design.design_parts(source))


# ------------------------------------------------ H5: missing transforms

def test_a_missing_place_does_not_hide_a_collision_of_the_placed_parts(design_env):  # noqa: F811
    run = slice_it(multi([BASE, ARM, ("side clip", (20, 20, 10))],
                         assembly=[(1, "translate=[0, 0, 0]"), (2, "translate=[0, 0, 5]")]))
    assert_blocked(run, "interpenetrate", "WARN: only some parts declare an assembly placement")
    assert "No assembled picture of option 1: side clip has no declared place" in run.text


def test_a_design_with_no_places_claims_nothing_about_its_assembly(design_env):  # noqa: F811
    run = slice_it(declare(multi([BASE, ARM]), "// Keep clear port: [5, 5, 2] to [15, 15, 8]"))
    assert handed_names(run) == ["base-plate.stl", "top-arm.stl"]
    assert "were not checked against base plate, top arm" in run.text
    assert "No assembled picture of option 1: base plate, top arm have no declared place" in run.text
    assert "Shown clear" not in run.text and "MEDIA:" not in run.text
