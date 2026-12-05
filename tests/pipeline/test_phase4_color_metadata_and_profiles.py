"""Phase 4 regressions: lossless source color metadata and Bambu/Orca profile color cases (#1947)."""
import asyncio
import json
import zipfile
from types import SimpleNamespace as S

import pytest

from print_handy.core import prepared_intake, source_colors
from print_handy.jobs import prompts as jobs_prompts
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from print_handy.printers.base import MultiColorUnsupported
from tests.pipeline.test_prepared_intake import Adapter, _copy, env  # noqa: F401


def _build_multicolor_3mf(
    tmp_path,
    filename,
    *,
    colors,
    materials,
    part_names,
    profile_ids=None,
    printer_model="OrcaSlicer",
):
    """Build a synthetic redistributable 3MF with distinct designer hex colors and per-part extruders."""
    path = tmp_path / filename
    project_cfg = {
        "filament_colour": list(colors),
        "filament_type": list(materials),
        "printer_model": printer_model,
    }
    if profile_ids is not None:
        project_cfg["filament_settings_id"] = list(profile_ids)

    part_xml = "".join(
        f'<part id="{idx + 1}">'
        f'<metadata key="name" value="{name}"/>'
        f'<metadata key="extruder" value="{idx + 1}"/>'
        f"</part>"
        for idx, name in enumerate(part_names)
    )
    model_cfg = (
        '<config><object id="1"><metadata key="name" value="Assembly"/>'
        f"{part_xml}"
        '</object><plate><metadata key="plater_id" value="1"/>'
        '<model_instance><metadata key="object_id" value="1"/></model_instance>'
        "</plate></config>"
    )

    obj_elems = "".join(
        f'<object id="{idx + 1}"><mesh/></object>' for idx in range(len(part_names))
    )
    comp_elems = "".join(
        f'<component objectid="{idx + 1}"/>' for idx in range(len(part_names))
    )
    root_id = len(part_names) + 1
    # Remap object id="1" in model_settings when root assembly is root_id.
    model_cfg = model_cfg.replace('<object id="1">', f'<object id="{root_id}">').replace(
        '<metadata key="object_id" value="1"/>',
        f'<metadata key="object_id" value="{root_id}"/>',
    )
    model_xml = (
        "<model><resources>"
        f"{obj_elems}"
        f'<object id="{root_id}"><components>{comp_elems}</components></object>'
        f'</resources><build><item objectid="{root_id}"/></build></model>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/project_settings.config", json.dumps(project_cfg))
        zf.writestr("Metadata/model_settings.config", model_cfg)
        zf.writestr("3D/3dmodel.model", model_xml)
    return path


def _four_slot_state():
    return {
        "nozzle": {"diameter_mm": 0.4, "type": "brass"},
        "z_offset_mm": 0.0,
        "temps_c": {"nozzle": 220, "bed": 60},
        "spool": {"material": "PLA", "spoolman_id": 10, "name": "orange"},
        "filament_slots": {
            "1": {"color": "orange", "material": "PLA", "spoolman_id": 10},
            "2": {"color": "blue", "material": "PETG", "spoolman_id": 11},
            "3": {"color": "green", "material": "PLA", "spoolman_id": 12},
            "4": {"color": "white", "material": "PLA", "spoolman_id": 13},
        },
    }


def test_source_color_names_and_hex_survive_conversion_confirmation_and_receipt(env, monkeypatch):  # noqa: F811
    """Designer hex colors and human names survive inventory, prompts, confirmation, and slice receipt."""
    hexes = ["#FF6B35", "#1E3A8A", "#2E8B57"]
    materials = ["PLA", "PETG", "PLA"]
    parts = ["OrangeBracket", "NavyFrame", "ForestCap"]
    src = _build_multicolor_3mf(
        env.tmp,
        "distinct_hexes.3mf",
        colors=hexes,
        materials=materials,
        part_names=parts,
    )

    manifest = source_colors.inventory(src)
    assert [f["color"] for f in manifest["filaments"]] == hexes
    prompts = source_colors.canonical_prompts(manifest)
    expected_labels = [source_colors.author_color_label(h) for h in hexes]
    for prompt, part_name, hex_val, expected_label in zip(prompts, parts, hexes, expected_labels, strict=True):
        assert part_name in prompt["question"]
        assert hex_val in prompt["question"]
        assert expected_label in prompt["question"]
    # Distinct hexes remain distinct color groups rather than collapsing.
    assert len(source_colors.color_groups(manifest)) == 3

    monkeypatch.setattr(jobs_sources, "printables_download", lambda job, chosen, dest: _copy(src, dest))
    # Picks: Change colors (1) -> slot 1 (0) -> slot 2 (1) -> slot 3 (2) -> Slice and Download (1) -> Done (2)
    adapter = Adapter([1, 0, 1, 2, 1, 2])
    event = S(
        source=S(chat_id="c1", thread_id=None, user_id="u"),
        message_id="hex-roundtrip",
        text="https://www.printables.com/model/1-ghost",
    )
    asyncio.run(prepared_intake.prepare_link(event, adapter, _four_slot_state(), env.root, timeout=1))

    # First offer & confirmation card keep all three designer hexes and color names intact.
    offer_q = adapter.questions[0]["question"]
    confirm_q = adapter.questions[4]["question"]
    for part_name, hex_val, expected_label in zip(parts, hexes, expected_labels, strict=True):
        assert part_name in offer_q and hex_val in offer_q and expected_label in offer_q
        assert part_name in confirm_q and hex_val in confirm_q and expected_label in confirm_q

    job_path = next((env.tmp / "archive").glob("*/JOB.json"))
    job = json.loads(job_path.read_text())
    assert [f["color"] for f in job["color_manifest"]["filaments"]] == hexes
    assert job["color_decisions"]["mode"] == "per_part"
    part_map = {p["name"]: f"part:{p['key']}" for p in job["color_manifest"]["parts"]}
    assert job["color_decisions"]["choices"][part_map["OrangeBracket"]]["slot"] == 1
    assert job["color_decisions"]["choices"][part_map["NavyFrame"]]["slot"] == 2
    assert job["color_decisions"]["choices"][part_map["ForestCap"]]["slot"] == 3

    receipt = json.loads(next(env.root.glob("*.json")).read_text())
    assert receipt["status"] == "SLICED_NOT_STARTED"
    assert receipt["color_decisions"] == job["color_decisions"]
    assert receipt["color_decisions"]["mode"] == "per_part"
    rec_choices = receipt["color_decisions"]["choices"]
    assert rec_choices[part_map["OrangeBracket"]]["slot"] == 1
    assert rec_choices[part_map["OrangeBracket"]]["color"] == "orange"
    assert rec_choices[part_map["OrangeBracket"]]["material"] == "PLA"
    assert rec_choices[part_map["NavyFrame"]]["slot"] == 2
    assert rec_choices[part_map["NavyFrame"]]["color"] == "blue"
    assert rec_choices[part_map["NavyFrame"]]["material"] == "PETG"
    assert rec_choices[part_map["ForestCap"]]["slot"] == 3
    assert rec_choices[part_map["ForestCap"]]["color"] == "green"
    assert rec_choices[part_map["ForestCap"]]["material"] == "PLA"
    assert receipt["slice_approval"]["decisions_sha256"] == jobs_slice.decisions_digest(receipt["color_decisions"])
    assert len(env.sliced) == 1 and env.starts == []


@pytest.mark.parametrize(
    "slicer,printer_model,colors,materials,profile_ids",
    [
        (
            "bambu",
            "Bambu Lab X1 Carbon",
            ["#E63946", "#457B9D"],
            ["PLA", "PETG"],
            ["Bambu PLA Basic @BBL X1C", "Bambu PETG Basic @BBL X1C"],
        ),
        (
            "orca",
            "OrcaSlicer Generic",
            ["#FF6B35", "#2A9D8F"],
            ["PLA", "PLA"],
            ["Orca Generic PLA", "Orca Matte PLA"],
        ),
    ],
)
def test_bambu_and_orca_multicolor_profile_overrides_preserve_slots_and_colors(
    env, monkeypatch, slicer, printer_model, colors, materials, profile_ids  # noqa: F811
):
    """Bambu Studio and Orca Slicer multi-filament projects preserve designer colors and slot mappings."""
    parts = ["PrimaryBody", "AccentTrim"]
    src = _build_multicolor_3mf(
        env.tmp,
        f"{slicer}_project.3mf",
        colors=colors,
        materials=materials,
        part_names=parts,
        profile_ids=profile_ids,
        printer_model=printer_model,
    )

    manifest = source_colors.inventory(src)
    assert [f["color"] for f in manifest["filaments"]] == colors
    assert [f["material"] for f in manifest["filaments"]] == materials
    assert manifest["requires_choices"] is True

    monkeypatch.setattr(jobs_sources, "printables_download", lambda job, chosen, dest: _copy(src, dest))
    # Picks: Change colors (1) -> PrimaryBody slot 1 (0) -> AccentTrim slot 2 (1) -> Slice and Download (1) -> Done (2)
    adapter = Adapter([1, 0, 1, 1, 2])
    event = S(
        source=S(chat_id="c1", thread_id=None, user_id="u"),
        message_id=f"profile-{slicer}",
        text="https://www.printables.com/model/1-ghost",
    )
    asyncio.run(prepared_intake.prepare_link(event, adapter, _four_slot_state(), env.root, timeout=1))

    confirm_q = adapter.questions[3]["question"]
    for hex_val in colors:
        assert hex_val in confirm_q
        assert source_colors.author_color_label(hex_val) in confirm_q

    job_path = next((env.tmp / "archive").glob("*/JOB.json"))
    job = json.loads(job_path.read_text())
    decisions = job["color_decisions"]
    assert decisions["mode"] == "per_part"
    part_map = {p["name"]: f"part:{p['key']}" for p in job["color_manifest"]["parts"]}
    assert decisions["choices"][part_map["PrimaryBody"]]["slot"] == 1
    assert decisions["choices"][part_map["AccentTrim"]]["slot"] == 2
    assert len(env.sliced) == 1 and env.starts == []


def test_bambu_ams_destination_still_refuses_source_color_choices(tmp_path):
    """Bambu AMS models refuse record-bound per-slot color choices on multi-color Bambu/Orca projects."""
    src = _build_multicolor_3mf(
        tmp_path,
        "bambu_ams_source.3mf",
        colors=["#E63946", "#457B9D"],
        materials=["PLA", "PLA"],
        part_names=["PrimaryBody", "AccentTrim"],
        profile_ids=["Bambu PLA Basic", "Bambu PLA Basic"],
        printer_model="Bambu Lab P1S",
    )
    jp = tmp_path / "JOB.json"
    jp.write_text(json.dumps({
        "downloaded_file": str(src),
        "audit": {"plates": 1},
        "printer_model": "bambulab.p1s",
    }))
    with pytest.raises(MultiColorUnsupported, match="single extruder"):
        jobs_prompts.intake_color_choices(jp, {})
