"""Phase 3 MakerWorld replay regressions: color roles and designer supports/orientation (#1947)."""
import asyncio
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.core import prepared_intake, support_clearance
from print_handy.core.slice_recipe import RECIPE_VERSION, recipe_sha256
from print_handy.gcode import artifact as gcode_artifact
from print_handy.intake import support_flow
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from print_handy.jobs import store as jobs_store
from print_handy.launch import gates as launch_gates
from tests.bound_names import setattr_bound
from tests.pipeline.test_color_intake import source, state
from tests.pipeline.test_intake_support_precheck import env as precheck_env  # noqa: F401
from tests.pipeline.test_low_gap_repairs_postslice import GAP_MM
from tests.pipeline.test_prepared_intake import Adapter, _copy, env  # noqa: F401
from tests.pipeline.test_support_clearance_phase2 import box, write_3mf

MAKERWORLD_URL = "https://makerworld.com/en/models/3382409-miniature-baroque-frame#profileId-3848581"
PROFILE_ROWS = [
    {"instance_id": 3848581, "title": "Linked profile"},
    {"instance_id": 3873478, "title": "Other profile"},
]


def _bridge_with_designer_supports(tmp_path, enable_support):
    """Build a synthetic redistributable 3MF with a low-gap underside and designer enable_support."""
    path = tmp_path / f"designer_bridge_{enable_support}.3mf"
    tris = box(0, 0, GAP_MM, 131, 10, 6) + box(0, 0, 0, 4, 10, GAP_MM) + box(127, 0, 0, 131, 10, GAP_MM)
    write_3mf(path, [("Body", tris, "", None)])
    with zipfile.ZipFile(path, "a") as zf:
        zf.writestr(
            "Metadata/project_settings.config",
            json.dumps({
                "enable_support": enable_support,
                "filament_colour": ["#FFFFFF"],
                "filament_type": ["PLA"],
            }),
        )
    return path


def _stub_makerworld(monkeypatch, src_path):
    selected = []
    monkeypatch.setattr(jobs_sources, "maker_inventory", lambda _url: {
        "site": "makerworld",
        "slug": "frame",
        "title": "Frame",
        "sources": PROFILE_ROWS,
    })

    def download(job, chosen, dest):
        selected.append(chosen["instance_id"])
        return _copy(src_path, dest)

    monkeypatch.setattr(jobs_sources, "maker_download", download)
    return selected


def test_linked_makerworld_replay_preserves_author_suggested_and_selected_color_roles(env, monkeypatch):  # noqa: F811
    """Linked MakerWorld #profileId replay keeps author palette, suggested slot, and chosen slot distinct."""
    src = source(env.tmp)
    selected = _stub_makerworld(monkeypatch, src)

    # state() defines slot 1 (white) at choice index 0 and slot 3 (black) at choice index 1.
    # Picks: Change colors (1) -> Shell slot 1 (0) -> Eyes slot 3 (1) -> Slice and Download (1) -> Done (2)
    adapter = Adapter([1, 0, 1, 1, 2])
    event = S(
        source=S(chat_id="c1", thread_id=None, user_id="u"),
        message_id="mw-color-roles",
        text=MAKERWORLD_URL,
    )
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))

    assert selected == [3848581]
    assert not any("print profiles" in q["question"] for q in adapter.questions)

    first = adapter.questions[0]
    assert "Shell: designer color: White" in first["question"]
    assert "Eyes: designer color: Black" in first["question"]
    assert "suggested slot" in first["question"]
    assert adapter.questions[1]["question"].startswith("Choose the color/material for Shell, author made it White")
    assert adapter.questions[2]["question"].startswith("Choose the color/material for Eyes, author made it Black")

    approval = adapter.questions[3]
    assert "Shell: designer color: White" in approval["question"]
    assert "Eyes: designer color: Black" in approval["question"]
    assert approval["choices"][1] == "Slice and Download"

    job_path = next((env.tmp / "archive").glob("*/JOB.json"))
    job = json.loads(job_path.read_text())
    assert job["site"] == "makerworld"
    assert job["selected_source"]["instance_id"] == 3848581
    decisions = job["color_decisions"]
    assert decisions["mode"] == "per_part"
    parts = {part["name"]: f"part:{part['key']}" for part in job["color_manifest"]["parts"]}
    assert decisions["choices"][parts["Shell"]]["slot"] == 1
    assert decisions["choices"][parts["Shell"]]["color"].lower() == "white"
    assert decisions["choices"][parts["Eyes"]]["slot"] == 3
    assert decisions["choices"][parts["Eyes"]]["color"].lower() == "black"
    assert len(env.sliced) == 1
    assert env.starts == []


@pytest.mark.parametrize("enable_support", ["1", "0"])
def test_makerworld_designer_supports_and_orientation_honored_without_question_when_slice_confirms(
    precheck_env, monkeypatch, enable_support  # noqa: F811
):
    """Unchanged MakerWorld designer support/orientation skips the support question when slice confirms it."""
    src = _bridge_with_designer_supports(precheck_env.tmp, enable_support)
    selected = _stub_makerworld(monkeypatch, src)
    clearance_report = support_clearance.analyze(str(src), first_layer_mm=0.2)
    assert support_clearance.risky(clearance_report)

    slice_calls = []

    def confirmed_slice(job_path, recipe_sha256=None, supports=None, **kwargs):
        before_data = json.loads(Path(job_path).read_text())
        slice_calls.append({
            "supports": supports,
            "recipe_sha256": recipe_sha256,
            "job_support_decision": before_data.get("support_decision"),
        })
        gcode = Path(job_path).parent / "sliced" / "plate_1.gcode"
        gcode.parent.mkdir(parents=True, exist_ok=True)
        gcode.write_text("; estimated printing time (normal mode) = 1h 0m 0s\nG1 X1\n")
        data = json.loads(Path(job_path).read_text())
        data["derived_plates"] = [{"gcode": str(gcode), "plate_id": 1, "slot": 1}]
        data["gcode"] = str(gcode)
        data["provenance"] = {
            "supports_on": enable_support == "1",
            "slice_warnings": {"support_needed": False},
            "conversion_provenance": {
                "settings": {
                    "enable_support": {
                        "project_value": enable_support,
                        "selected_value": enable_support,
                        "selected_reason": "designer",
                    }
                }
            },
        }
        jobs_store.write_job(Path(job_path).parent, data)
        precheck_env.sliced.append(str(gcode))
        return [gcode]

    setattr_bound(monkeypatch, jobs_slice, "slice_job", confirmed_slice)

    # Picks: slot 1 White PLA (0) -> Slice and Download (1) -> Done (2)
    adapter = Adapter([0, 1, 2])
    event = S(
        source=S(chat_id="c1", thread_id=None, user_id="u"),
        message_id=f"mw-designer-sup-{enable_support}",
        text=MAKERWORLD_URL,
    )
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), precheck_env.root, timeout=1))

    assert selected == [3848581]
    assert len(slice_calls) == 1
    assert slice_calls[0]["supports"] is None
    assert slice_calls[0]["job_support_decision"] is None
    assert not any("Re-slice with supports" in q["choices"] for q in adapter.questions)
    assert not any("Extend underside to plate" in q["choices"] for q in adapter.questions)
    assert not any("Rotate" in q["question"] for q in adapter.questions)
    assert adapter.questions[1]["choices"][:2] == ["Slice and print now", "Slice and Download"]

    job_path = next((precheck_env.tmp / "archive").glob("*/JOB.json"))
    job = json.loads(job_path.read_text())
    assert support_flow.authored_makerworld_clearance_decided(job, clearance_report) is True
    show, _reason, _inputs = support_flow.supports_decision(False, None, clearance_report, job=job)
    assert show is False
    setting = job["provenance"]["conversion_provenance"]["settings"]["enable_support"]
    assert setting == {
        "project_value": enable_support,
        "selected_value": enable_support,
        "selected_reason": "designer",
    }
    assert not job.get("clearance_acknowledgement")
    assert precheck_env.starts == []

    # Bind artifact and verify launch gate honors the authored MakerWorld clearance decision without waiver.
    gcode_path = Path(job["gcode"])
    recipe = {"recipe_version": RECIPE_VERSION}
    recipe_sha = recipe_sha256(recipe)
    source_sha = gcode_artifact.file_sha256(job["downloaded_file"])
    decision_sha = jobs_slice.decisions_digest(job.get("color_decisions"))
    gcode_sha = gcode_artifact.file_sha256(gcode_path)
    job["gcode_verified"] = True
    job["slice_recipe"] = {"version": RECIPE_VERSION, "recipe": recipe, "sha256": recipe_sha}
    job["artifact_binding"] = {
        "recipe_version": RECIPE_VERSION,
        "recipe_sha256": recipe_sha,
        "source_sha256": source_sha,
        "decisions_sha256": decision_sha,
        "gcode_sha256": {"1": gcode_sha},
    }
    monkeypatch.setattr(launch_gates, "_recipe_changed", lambda *a, **k: False)
    launch_gates.require_current_artifact(job, gcode_path)


@pytest.mark.parametrize(
    "case",
    ["floating_region", "supports_on_mismatch", "inherited_not_designer", "orientation_changed"],
)
def test_makerworld_designer_supports_asks_when_slice_disagrees(precheck_env, monkeypatch, case):  # noqa: F811
    """When the slice disagrees with designer settings or orientation changes, the support gate asks."""
    src = _bridge_with_designer_supports(precheck_env.tmp, "1")
    _stub_makerworld(monkeypatch, src)
    clearance_report = support_clearance.analyze(str(src), first_layer_mm=0.2)
    assert support_clearance.risky(clearance_report)

    if case == "orientation_changed":
        job = {
            "site": "makerworld",
            "selected_source": {"instance_id": 3848581},
            "orientation": {"rotation": [90, 0, 0]},
            "provenance": {
                "supports_on": True,
                "slice_warnings": {"support_needed": False},
                "conversion_provenance": {
                    "settings": {
                        "enable_support": {
                            "project_value": "1",
                            "selected_value": "1",
                            "selected_reason": "designer",
                        }
                    }
                },
            },
        }
        assert support_flow.authored_makerworld_clearance_decided(job, clearance_report) is False
        show, _reason, _inputs = support_flow.supports_decision(False, None, clearance_report, job=job)
        assert show is True
        return

    def disagreeing_slice(job_path, recipe_sha256=None, supports=None, **kwargs):
        is_sup = bool(supports)
        tag = "supports" if is_sup else "first"
        gcode = Path(job_path).parent / "sliced" / f"plate_1_{tag}.gcode"
        gcode.parent.mkdir(parents=True, exist_ok=True)
        gcode.write_text("; estimated printing time (normal mode) = 1h 0m 0s\nG1 X1\n")
        data = json.loads(Path(job_path).read_text())
        data["derived_plates"] = [{"gcode": str(gcode), "plate_id": 1, "slot": 1}]
        data["gcode"] = str(gcode)
        if case == "floating_region":
            warnings = {"support_needed": not is_sup, "objects": ["Body"], "support_texts": ["floating"]}
            supports_on = is_sup
            reason = "designer"
        elif case == "supports_on_mismatch":
            warnings = {"support_needed": False}
            supports_on = False  # disagrees with designer enable_support='1'
            reason = "designer"
        else:  # inherited_not_designer
            warnings = {"support_needed": False}
            supports_on = True
            reason = "template"
        data["provenance"] = {
            "supports_on": supports_on,
            "slice_warnings": warnings,
            "conversion_provenance": {
                "settings": {
                    "enable_support": {
                        "project_value": "1",
                        "selected_value": "1",
                        "selected_reason": reason,
                    }
                }
            },
        }
        jobs_store.write_job(Path(job_path).parent, data)
        precheck_env.sliced.append(str(gcode))
        return [gcode]

    setattr_bound(monkeypatch, jobs_slice, "slice_job", disagreeing_slice)

    # Picks: slot 1 White PLA (0), then Cancel at the support/clearance Ready question (-1)
    adapter = Adapter([0, -1])
    event = S(
        source=S(chat_id="c1", thread_id=None, user_id="u"),
        message_id=f"mw-disagree-{case}",
        text=MAKERWORLD_URL,
    )
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), precheck_env.root, timeout=1))

    ready = next(q for q in adapter.questions if q["question"].startswith("Ready to slice"))
    assert "Slice and print without supports" in ready["choices"]
    job_path = next((precheck_env.tmp / "archive").glob("*/JOB.json"))
    job = json.loads(job_path.read_text())
    assert support_flow.authored_makerworld_clearance_decided(job, clearance_report) is False
    assert precheck_env.starts == []
