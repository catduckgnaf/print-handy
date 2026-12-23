"""The part and plate comparison of a multi-part design (#2230 section 6, G1 to G8, H1, H2, H6).

Every selection test drives the production entry point the way
tests/test_design_assembly_review_2230.py does (one design message through
``design_dispatch``, a rendered turn, Slice it) with its scripted design
model, box-writing renderer and recording intake. No OpenSCAD, network, chat
platform, slicer or printer is used. The run into the real prepared intake is
in tests/pipeline/test_design_options_pipeline_2230.py.
"""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from print_handy.core import design, design_options, split_fit

from tests import test_design_assembly_review_2230 as review_tests
from tests.test_design_assembly_review_2230 import (MAC_MINI, MAC_MINI_CORPUS, handed_names,
                                                    multi, runner, slice_it)

design_env = review_tests.design_env


def declare(source, *lines):
    """The design file with more header lines, above its part selector."""
    return source.replace("part = 0;", "\n".join(lines) + "\npart = 0;", 1)


# A 100 x 40 x 10 mm strip as base + two blocks, or as base + one joined block.
STRIP = multi([("base plate", (60, 40, 10)), ("inner block", (20, 40, 10)),
               ("outer block", (20, 40, 10)), ("joined block", (40, 40, 10))],
              assembly=[(1, "translate=[0, 0, 0]"), (2, "translate=[60, 0, 0]"),
                        (3, "translate=[80, 0, 0]"), (4, "translate=[60, 0, 0]")])
OPTIONS = ("// Option 1: parts=[1, 2, 3]; joints=2; hardware=4 M4 screws",
           "// Option 2: parts=[1, 4]; joints=1; hardware=2 M4 screws")
TWO_WAYS = declare(STRIP, *OPTIONS)
SAFE = ["base-plate.stl", "inner-block.stl", "outer-block.stl"]
JOINED = ["base-plate.stl", "joined-block.stl"]


def saved_plan(run):
    return json.loads((run.folder / "part-plan-turn-1.json").read_text(encoding="utf-8"))


def plan_post(run):
    return next(m for m in run.sent if m.startswith("Part and plate plan"))


# ------------------------------------------------ H2: each case is selected when allowed

def test_a_valid_two_piece_replacement_is_chosen_and_counted_as_parts_not_plates(design_env):
    run = slice_it(TWO_WAYS)
    assert handed_names(run) == JOINED
    post = plan_post(run)
    assert "Option 1 (as designed): 3 printed parts on 1 plate; 2 different files, " \
           "3 slicer objects, 2 declared joints, hardware: 4 M4 screws, 40 cm3 solid volume, " \
           "0 cm2 of steep overhang." in post
    assert "Option 2: 2 printed parts on 1 plate; 2 different files, 2 slicer objects, " \
           "1 declared joint, hardware: 2 M4 screws" in post
    assert "Option 2 is used: it needs the fewest print jobs" in post
    assert "Provisional: nothing is sliced yet" in post
    assert "Handing the 2 parts of the design" in run.text


def test_three_parts_on_two_plates_are_reported_as_that(design_env):
    run = slice_it(multi([("center tray", (200, 200, 10)), ("left arm", (100, 90, 10)),
                          ("right arm", (100, 90, 10))]))
    assert handed_names(run) == ["center-tray.stl", "left-arm.stl", "right-arm.stl"]
    post = plan_post(run)
    assert "3 printed parts on 2 plates; 2 different files, 3 slicer objects" in post
    assert "Plate 1: center tray." in post and "Plate 2: left arm, right arm." in post
    plates = saved_plan(run)["options"][0]["plates"]
    assert [[p["index"] for p in plate["parts"]] for plate in plates] == [[1], [2, 3]]


# ------------------------------------------------ H1: the #998 Mac mini

@pytest.fixture
def mac_mini_that_passes(tmp_path, monkeypatch):
    """The real #998 parts with both arms lowered from 88.5 to 88.0 mm, inside 2U."""
    from print_handy.core.geometry_layout import write_binary_stl
    from print_handy.core.orca_adapter import read_stl_triangles
    folder = tmp_path / "corpus"
    folder.mkdir()
    for name in MAC_MINI_CORPUS.values():
        source = review_tests.CORPUS / name
        if "ARM" not in name:
            shutil.copyfile(source, folder / name)
            continue
        write_binary_stl([[(p[0], p[1], p[2] * 88.0 / 88.5) for p in tri]
                          for tri in read_stl_triangles(source)], folder / name)
    monkeypatch.setattr(review_tests, "CORPUS", folder)


def mac_mini(beam):
    return declare(multi([*MAC_MINI, ("rack beam", beam)], corpus=MAC_MINI_CORPUS, rack=2,
                         assembly=[(2, "role=rack_ear"), (3, "role=rack_ear"),
                                   (4, "role=rack_ear")], title="Mac mini 2U rack mount"),
                   "// Option 1: parts=[1, 2, 3]; joints=12", "// Option 2: parts=[1, 4]")


def test_the_mac_mini_keeps_three_parts_and_refuses_the_full_span_beam(design_env,
                                                                       mac_mini_that_passes):
    """Two parts would be fewer, but the beam spans the 482.6 mm rack and the
    plate is 220 mm: the three parts are kept, on three plates, with the reason."""
    run = slice_it(mac_mini((482.6, 20, 40)))
    assert handed_names(run) == ["center-tray.stl", "right-arm.stl", "left-arm.stl"]
    post = plan_post(run)
    assert "Option 1 (as designed): 3 printed parts on 3 plates" in post
    assert "Option 2: 2 printed parts with no plate plan (rack beam (482.6 x 20 mm) does not " \
           "fit the bed on its own)" in post
    assert "Option 1 is kept, as designed." in post
    refused = saved_plan(run)["options"][1]
    assert any("482.6 x 20 mm does not fit a 220 x 220 mm bed" in r for r in refused["rejected"])


def test_a_rack_mount_is_never_joined_without_the_persons_decision(design_env,
                                                                   mac_mini_that_passes):
    """A joined arm that does fit the bed still leaves the rack load path unshown."""
    run = slice_it(mac_mini((200, 20, 40)))
    assert handed_names(run) == ["center-tray.stl", "right-arm.stl", "left-arm.stl"]
    assert "geometry cannot show that it keeps: rack load path" in plan_post(run)


# ------------------------------------------------ G3, G5, G8: what stops an option

@pytest.mark.parametrize("change,reason", [
    (lambda s: s.replace("w4 = 40;", "w4 = 300;"), "does not fit the bed on its own"),
    (lambda s: s.replace("4: translate=[60, 0, 0]", "4: translate=[50, 0, 0]"), "interpenetrate"),
    (lambda s: s.replace("w4 = 40;", "w4 = 30;"),
     "assembled outline differs from Option 1 by 10.0 mm"),
    (lambda s: declare(s, "// Keep clear rear ports: [95, 10, 2] to [120, 30, 8]")
     .replace("w3 = 20;", "w3 = 10;"), "joined block blocks the keep-clear zone 'rear ports'"),
    (lambda s: declare(s, "// Print 2: color=red", "// Print 3: color=blue"),
     "joins parts of different declared color or material"),
    (lambda s: declare(s, "// Print 2: material=PETG", "// Print 3: material=PETG"),
     "changes the declared color or material"),
    (lambda s: declare(s, "// Print 2: supports=designed"), "carries designed supports"),
    (lambda s: declare(s, "// Print 3: after=[2]"), "has a declared print order"),
    (lambda s: declare(s, "// Print 4: after=[2]"),
     "joined block must print after part 2, which this option does not print"),
    (lambda s: s.replace("// Assembly 3: ", "// Assembly 3: role=coupon; "),
     "leaves out outer block (coupon)"),
    (lambda s: s.replace("// Assembly 3: ", "// Assembly 3: role=rack_ear; "),
     "no part takes over the declared rack ear role"),
])
def test_an_option_that_fails_a_check_is_refused_and_the_safe_design_kept(design_env, change,
                                                                         reason):
    run = slice_it(change(TWO_WAYS))
    assert handed_names(run) == SAFE
    assert "Option 1 is kept, as designed." in run.text
    assert any(reason in r for r in saved_plan(run)["options"][1]["rejected"])


@pytest.mark.parametrize("change,reason", [
    (lambda s: declare(s, "// Requires: load path, heat"),
     "geometry cannot show that it keeps: load path, heat"),
    (lambda s: s.replace("// Assembly 4: translate=[60, 0, 0]\n", ""),
     "cannot be compared in place"),
    (lambda s: s.replace("d4 = 40;", "d4 = 20;"), "clearly less material than Option 1"),
])
def test_what_geometry_cannot_show_is_left_to_the_person(design_env, change, reason):
    source = change(TWO_WAYS)
    run = slice_it(source)
    assert handed_names(run) == SAFE
    post = plan_post(run)
    assert reason in post and 'say "use option 2"' in post
    shutil.rmtree(run.folder)
    # The same design with the person's choice recorded is handed over that way,
    # still naming what was not shown.
    chosen, changes = design.deterministic_param_edit(source, "use option 2")
    assert changes == [("option", None, 2)]
    run = slice_it(chosen)
    assert handed_names(run) == JOINED
    assert "Option 2 is used because you chose it." in run.text
    assert "Not shown by these checks: " in run.text and reason in run.text


def test_a_chosen_option_that_fails_is_not_swapped_or_handed_over(design_env):
    run = slice_it(declare(TWO_WAYS.replace("w4 = 40;", "w4 = 30;"), "// Use option: 2"))
    assert run.handed is None
    assert run.out == {"action": "skip", "reason": "design part plan failed"}
    assert "The design was not handed to intake. Nothing was sliced or started." in run.text
    assert run.session["status"] == "awaiting_revision"


def test_a_blocked_port_in_the_design_itself_stops_the_handoff(design_env):
    run = slice_it(declare(TWO_WAYS, "// Keep clear intake: [5, 5, 2] to [15, 15, 8]"))
    assert run.handed is None
    assert "base plate blocks the keep-clear zone 'intake'" in run.text


def test_an_alternative_that_does_not_render_never_spoils_the_design(design_env):
    def failing(cmd, **kwargs):
        scad = Path(cmd[-1]).read_text(encoding="utf-8")
        if int(design.scad_params(scad).get("part", 0)) == 4:
            return subprocess.CompletedProcess(cmd, 1, "", "ERROR: no geometry")
        return runner(cmd, **kwargs)
    # design_env's engine reads this module attribute when it is built.
    with mock.patch.object(review_tests, "runner", failing):
        run = slice_it(TWO_WAYS)
    assert handed_names(run) == SAFE
    assert "joined block did not render" in run.text


# ------------------------------------------------ G4: footprints

def plates_of(*lines, parts=(("front half", (100, 90, 10)), ("back half", (100, 90, 10)))):
    run = slice_it(declare(multi(list(parts)), *lines))
    assert run.handed is not None, run.text
    shutil.rmtree(run.folder)
    return run


@pytest.mark.parametrize("lines,plates", [
    ((), 1),
    (("// Print 1: brim=10", "// Print 2: brim=10"), 2),
    (("// Print 1: supports=slicer; brim=5",), 2),
    (("// Print 1: color=red", "// Print 2: color=blue"), 2),
    (("// Print 1: material=PLA", "// Print 2: material=PETG"), 2),
    (("// Print 2: after=[1]",), 2),
])
def test_plates_count_brim_supports_material_and_print_order(design_env, lines, plates):
    run = plates_of(*lines)
    assert f"2 printed parts on {plates} plate" in run.text


def test_a_multicolor_plate_keeps_room_for_the_prime_tower(design_env):
    parts = (("front half", (200, 95, 10)), ("back half", (200, 90, 10)))
    assert "on 1 plate" in plates_of(parts=parts).text
    run = plates_of("// Print 1: color=red, blue", "// Print 2: color=red, blue", parts=parts)
    assert "on 2 plates" in run.text and "with room for a prime tower" in run.text


def test_a_bed_exclusion_zone_changes_the_plates(design_env):
    assert "on 1 plate" in plates_of().text
    with mock.patch.object(split_fit, "_declared_exclusions",
                           return_value=[(0.0, 0.0, 110.0, 220.0), (110.0, 0.0, 220.0, 60.0)]):
        assert "on 2 plates" in plates_of().text


def test_unknown_bed_zones_are_said_and_nothing_is_packed(design_env):
    with mock.patch.object(split_fit, "_declared_exclusions", side_effect=RuntimeError("no")):
        run = slice_it(TWO_WAYS)
    assert handed_names(run) == SAFE
    assert "no plate plan (the printer's bed exclusion zones could not be read)" in run.text


# ------------------------------------------------ G1, G6, G7: bounded, re-reviewed, recorded

def test_the_chosen_files_are_reviewed_again_with_their_own_roles_and_places(design_env):
    run = slice_it(TWO_WAYS)
    # Once for the option while comparing, once for the files handed over.
    assert run.review.call_count == 2
    (paths,), kwargs = run.review.call_args
    assert [str(p) for p in paths] == run.handed.media_urls
    assert [(c["name"], c["assembly_transform"]["translate_mm"])
            for c in kwargs["project"]["components"]] == [
        ("base-plate.stl", [0.0, 0.0, 0.0]), ("joined-block.stl", [60.0, 0.0, 0.0])]
    record = run.handed.metadata["design_handoff"]
    assert [row["index"] for row in record["parts"]] == [1, 4]
    assert "design_options" not in record


def test_the_comparison_is_recorded_and_repeats_exactly(design_env):
    first = slice_it(TWO_WAYS)
    plan = saved_plan(first)
    shutil.rmtree(first.folder)
    assert saved_plan(slice_it(TWO_WAYS)) == plan
    assert plan["schema"] == "design_part_plan_v1" and plan["provisional"] is True
    assert (plan["chosen"], plan["chosen_by"]) == (2, "pass")
    joined = plan["options"][1]["measured"][1]
    assert joined["dimensions_mm"] == [40.0, 40.0, 10.0]
    assert joined["volume_mm3"] == pytest.approx(16000)
    assert joined["assembly_transform"]["translate_mm"] == [60.0, 0.0, 0.0]
    assert {"yaw_deg", "corner_mm"} <= set(plan["options"][1]["plates"][0]["parts"][0])


def test_running_out_of_time_or_faces_keeps_the_safe_design(design_env):
    with mock.patch.object(design_options, "TIME_LIMIT_S", -1.0):
        run = slice_it(TWO_WAYS)
    assert handed_names(run) == SAFE
    assert "the time limit for comparing options ran out" in run.text
    shutil.rmtree(run.folder)
    with mock.patch.object(design_options, "MAX_OPTION_FACES", 10):
        run = slice_it(TWO_WAYS)
    assert handed_names(run) == SAFE
    assert "too many to compare here" in run.text


def test_the_design_reply_offers_the_options_and_use_option_needs_no_model(tmp_path):
    calls = []

    def complete(messages):
        calls.append(messages)
        return TWO_WAYS

    # One attempt: the scripted file's Size line does not match, which is not under test.
    engine = design.DesignEngine(tmp_path / "cache", complete, runner=runner,
                                 preview=lambda stl: None,
                                 cfg={"printer": {"bed_mm": [220, 220]},
                                      "design": {"repair_attempts": 0}})
    session = engine.start_session("o", "c", "a strip")
    result = asyncio.run(engine.run_turn(session, "a strip"))
    reply = "\n".join(design.reply_lines(result))
    assert "3 parts, each checked and printed on its own" in reply
    assert "option 2: base plate, joined block" in reply and 'Say "use option 2"' in reply
    result = asyncio.run(engine.run_turn(session, "use option 2"))
    assert len(calls) == 1
    assert "Option 2 is chosen" in "\n".join(design.reply_lines(result))
    result = asyncio.run(engine.run_turn(session, "use option auto"))
    assert "// Use option" not in result["scad"] and len(calls) == 1
    assert "// Option 1: parts=" in calls[0][0]["content"]


# ------------------------------------------------ H6: the comparison cannot be skipped

def test_a_design_with_options_is_refused_when_the_comparison_is_bypassed(design_env):
    def skipped(_root, _session, paths, record, *, cfg):
        return {"paths": paths, "record": record, "lines": [], "blocked": False}
    with mock.patch.object(design, "plan_multipart_handoff", skipped):
        run = slice_it(TWO_WAYS)
    assert run.handed is None
    assert run.out == {"action": "skip", "reason": "design assembly review could not run"}


def test_a_comparison_that_cannot_run_hands_nothing_over(design_env):
    with mock.patch.object(design_options, "minimize", side_effect=RuntimeError("broken")):
        run = slice_it(multi([("base plate", (60, 40, 10)), ("top arm", (50, 40, 10))]))
    assert run.handed is None
    assert "Nothing was sliced or started." in run.text


# ------------------------------------------------ the declarations

@pytest.mark.parametrize("line,needle", [
    ("// Option 2: parts=[1, 9]", "names part 9"),
    ("// Option 2: joints=2", "needs parts=[...]"),
    ("// Option 3: parts=[1, 4]", "number the '// Option N:' lines 1, 2, 3"),
    ("// Option 2 parts=[1, 4]", "is not readable"),
    ("// Option 2: parts=[1, 2, 3]", "name the same parts"),
    ("// Option 2: parts=[1, 2]", "part 4 is in no"),
    ("// Option 2: parts=[1, 4]; joints=few", "whole number of joints"),
    ("// Option 2: parts=[1, 4]\n// Use option 2", "is not readable"),
    ("// Option 2: parts=[1, 4]\n// Use option: 5", "must appear once and name one of"),
    ("// Option 2: parts=[1, 4]\n// Print 1: brim=wide", "needs a brim width"),
    ("// Option 2: parts=[1, 4]\n// Print one: color=red", "is not readable"),
    ("// Option 2: parts=[1, 4]\n// Print 1: supports=some", "use one of none, slicer, designed"),
    ("// Option 2: parts=[1, 4]\n// Print 1: after=[2]\n// Print 2: after=[1]", "goes in a loop"),
    ("// Option 2: parts=[1, 4]\n// Print 1: after=[4]", "which Option 1 does not print"),
    ("// Option 2: parts=[1, 4]\n// Keep clear port: 0,0,0 to 5,5,5", "is not readable"),
    ("// Option 2: parts=[1, 4]\n// Keep clear port: [5, 5, 5] to [0, 0, 0]", "low corner"),
    ("// Option 2: parts=[1, 4]\n// Keep clear port: [nan, 0, 0] to [1, 1, 1]", "two corners"),
])
def test_a_malformed_option_declaration_goes_back_to_the_model(line, needle):
    source = declare(STRIP, "// Option 1: parts=[1, 2, 3]", *line.split("\n"))
    assert needle in design._parts_problem(source, design.design_parts(source))


def test_plain_comments_are_not_option_declarations():
    source = declare(STRIP, "// Optional parts can be added later", "// Print this flat",
                     "// Keep clear of the fan")
    declared = design_options.read_options(source, design.design_parts(source))
    assert len(declared["options"]) == 1
    assert not declared["print"] and not declared["keep_clear"]
