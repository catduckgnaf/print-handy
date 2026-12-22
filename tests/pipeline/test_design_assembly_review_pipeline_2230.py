"""The design assembly review in front of the real prepared intake (#2230 section 6).

The plugin's real Slice it handoff runs into the real prepared intake
(the offline fixture of test_prepared_intake: fake slicer, no site, no
printer). A reviewed multi-part design becomes a project_v1 project whose
components carry the roles and placements the review judged; a design
that fails its review never becomes a job; and files a user uploads are
never reviewed or held to the design's part count. The design model is a
scripted fake and every mesh is a small generated box.
"""
from unittest import mock

from print_handy.core import assembly_check

from . import test_prepared_intake as intake
from .test_design_project_handoff_1204 import THREE_PART, _designed, _hand_off

# The offline intake fixtures, bound here so pytest finds them in this module.
env = intake.env
ask_which_parts = intake.ask_which_parts
_uploaded_parts = intake._uploaded_parts


def _declared(*lines):
    return THREE_PART.replace("// Parts:", "\n".join(lines) + "\n// Parts:", 1)


PLACED = _declared("// Assembly 1: role=structural; translate=[0, 0, 0]",
                   "// Assembly 2: role=structural; translate=[-100, 0, 0]",
                   "// Assembly 3: role=structural; translate=[100, 0, 0]; rotate=[0, 0, 0]")
COLLIDING = _declared("// Assembly 1: translate=[0, 0, 0]",
                      "// Assembly 2: translate=[20, 0, 0]")


def test_a_reviewed_design_becomes_a_project_carrying_its_declarations(env, tmp_path,
                                                                       ask_which_parts):
    cfg, result = _designed(tmp_path, PLACED)
    with mock.patch.object(assembly_check, "review", wraps=assembly_check.review) as review:
        adapter, _out, job, _jobs = _hand_off(env, cfg, result, [0, 1, 0, 3])
    review.assert_called_once()
    reviewed = review.call_args.kwargs["project"]
    project = job["project"]
    assert project["source_kind"] == "ai_design"
    stored = [(c["name"], c["design_part"], c["role"], c["assembly_transform"])
              for c in project["components"]]
    assert stored == [
        ("center-tray.stl", "center tray", "structural",
         {"translate_mm": [0.0, 0.0, 0.0], "rotate_deg": [0.0, 0.0, 0.0]}),
        ("left-arm.stl", "left arm", "structural",
         {"translate_mm": [-100.0, 0.0, 0.0], "rotate_deg": [0.0, 0.0, 0.0]}),
        ("right-arm.stl", "right arm", "structural",
         {"translate_mm": [100.0, 0.0, 0.0], "rotate_deg": [0.0, 0.0, 0.0]})]
    # The stored project declares exactly what the review was given.
    assert [(c["name"], c["role"], c["assembly_transform"]) for c in reviewed["components"]] == [
        (name, role, transform) for name, _part, role, transform in stored]
    review_post = next(m for m in adapter.sent if "Assembly review" in (m or ""))
    assert "0 failure(s), 0 warning(s)." in review_post
    # The review approved nothing: intake still asked its own questions.
    assert adapter.questions[0]["choices"][:2] == ["Print all 3", "Choose files"]
    assert adapter.questions[-1]["question"].startswith("Ready to slice")
    assert not env.starts


def test_a_design_that_fails_its_review_never_becomes_a_job(env, tmp_path):
    cfg, result = _designed(tmp_path, COLLIDING)
    adapter, out, job, jobs = _hand_off(env, cfg, result, [])
    assert out == {"action": "skip", "reason": "design assembly review failed"}
    assert job is None and not jobs
    assert adapter.questions == []  # intake never started: no question, no slice, no start
    assert not env.starts
    text = "\n".join(m or "" for m in adapter.sent)
    assert "FAIL [center-tray.stl|left-arm.stl]: the placed parts interpenetrate" in text
    assert "The design was not handed to intake. Nothing was sliced or started." in text


def test_uploaded_files_are_not_reviewed_or_held_to_the_design_part_count(env, monkeypatch,
                                                                         ask_which_parts):
    """One structural part and a test coupon, with a left/right pair that does
    not match: a generated design would be refused for each, an upload is the
    user's own project and goes through intake as before."""
    with mock.patch.object(assembly_check, "review", wraps=assembly_check.review) as review:
        adapter, job = _uploaded_parts(env, ["arm_left.stl", "arm_right.stl", "TEST_COUPON.stl"],
                                       [0, 1, 0, 3])
    review.assert_not_called()
    assert job["site"] == "upload" and job["project"]["source_kind"] == "uploaded_files"
    assert [c["name"] for c in job["project"]["components"]] == [
        "arm_left.stl", "arm_right.stl", "TEST_COUPON.stl"]
    assert all("role" not in c and "assembly_transform" not in c
               for c in job["project"]["components"])
    assert not any("Assembly review" in (m or "") for m in adapter.sent)
