"""Request to CAD to comparison to export to checker to reply, into the real intake (#2230 H6).

The design's Slice it runs the plugin's real handoff into the real prepared
intake (the offline fixture of test_prepared_intake: fake slicer, no site, no
printer). The design model is scripted and the renderer writes box meshes.
"""
import asyncio
from pathlib import Path

from print_handy.core import design

from tests.test_design_assembly_review_2230 import runner
from tests.test_design_options_2230 import TWO_WAYS, declare

from . import test_prepared_intake as intake
from .test_design_project_handoff_1204 import _hand_off

env = intake.env
ask_which_parts = intake.ask_which_parts


def _designed(tmp_path, reply):
    cfg = {"paths": {"cache": tmp_path / "cache"},
           "printer": {"bed_mm": [220, 220], "max_print_height_mm": 250}}
    engine = design.DesignEngine(tmp_path / "cache", lambda messages: reply, cfg=cfg,
                                 runner=runner, preview=lambda stl: None)
    session = engine.start_session("c1::u", "c1", "a strip in a few parts")
    result = asyncio.run(engine.run_turn(session, "a strip in a few parts"))
    engine.mark_handed_off(result["session"])
    return cfg, result


def test_only_the_compared_and_reviewed_option_becomes_a_project(env, tmp_path, ask_which_parts):
    cfg, result = _designed(tmp_path, TWO_WAYS)
    adapter, _out, job, _jobs = _hand_off(env, cfg, result, [0, 1, 0, 3])
    assert [c["design_part"] for c in job["project"]["components"]] == ["base plate",
                                                                       "joined block"]
    assert [c["assembly_transform"]["translate_mm"] for c in job["project"]["components"]] == [
        [0.0, 0.0, 0.0], [60.0, 0.0, 0.0]]
    assert [Path(s["downloaded_file"]).is_file() for s in job["selected_sources"]] == [True, True]
    posts = [m or "" for m in adapter.sent]
    plan = next(i for i, m in enumerate(posts) if m.startswith("Part and plate plan"))
    review = next(i for i, m in enumerate(posts) if "Assembly review of the 2 exported" in m)
    assert plan < review
    assert "Option 2: 2 printed parts on 1 plate" in posts[plan]
    # The comparison approved nothing: intake asked its own questions, and nothing started.
    assert adapter.questions[-1]["question"].startswith("Ready to slice")
    assert not env.starts


def test_a_chosen_option_that_fails_never_becomes_a_job(env, tmp_path):
    cfg, result = _designed(tmp_path, declare(TWO_WAYS.replace("w4 = 40;", "w4 = 30;"),
                                              "// Use option: 2"))
    adapter, out, job, jobs = _hand_off(env, cfg, result, [])
    assert out == {"action": "skip", "reason": "design part plan failed"}
    assert job is None and not jobs and adapter.questions == [] and not env.starts
