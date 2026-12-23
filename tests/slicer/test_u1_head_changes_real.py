"""What the pinned real Orca writes for a Snapmaker U1: head changes, the coin and the clip (#2230 section 1).

P13/P14: one, two and four heads through the production slice (jobs.slice.slice_job), read with
tests/slicer/u1_head_changes.py and compared with the Snapmaker Orca files in
tests/printers/fixtures/u1_native. The same reader and checks run offline on those files, and on broken
copies of them, in tests/slicer/test_u1_head_changes_2230.py.

The coin and the clip are procedural substitutes for the archived private jobs (the facts in
tests/pipeline/fixtures/u1_archive_fingerprints.json): one coin part merged onto one head, and seven clip
parts split at full size over two plates on one head.

Skipped unless PRINT_HANDY_REAL_SLICER=1 (CI's Slicer test jobs). Offline: no printer is contacted.
"""
import json
import os
import re
import tempfile
from pathlib import Path

import pytest

from print_handy.core import model_job, source_colors, spoolman_client
from print_handy.jobs import filament as jobs_filament
from print_handy.jobs import slice as jobs_slice
from tests.corpus import make_models as mm
from tests.corpus.large_painted import make_job
from tests.pipeline.test_generic_runtime import use_model
from tests.slicer import u1_head_changes as u1
from tests.slicer.test_orca_real import WORK
from tests.slicer.test_u1_split_real import _show_slicer_logs_on_failure, _slice_approved_split

REAL = os.environ.get("PRINT_HANDY_REAL_SLICER") == "1"
pytestmark = pytest.mark.skipif(not REAL, reason="set PRINT_HANDY_REAL_SLICER=1 to slice with the real Orca CLI")

COIN = (23.5, 49.5, 2.2)
# Seven different sizes, so a swapped, repeated or rescaled part cannot pass for another one.
CLIP = {str(i): (92 + 2 * i, 108 - 2 * i, 4 + 0.4 * i) for i in range(1, 8)}
# Each part its own footprint and height, for the same reason.
BLOCKS = [(30, 22, 2.0), (34, 24, 2.4), (38, 26, 2.8), (42, 28, 3.2)]


@pytest.fixture
def work():
    WORK.mkdir(exist_ok=True)  # Flatpak Orca has a private /tmp: work inside the checkout
    with tempfile.TemporaryDirectory(dir=WORK) as path:
        yield Path(path)


def _slice(work, monkeypatch, sizes, heads):
    """Slice one box per size on the U1, part i on heads[i]: (G-code text, saved job)."""
    adapter = use_model(monkeypatch, "snapmaker.u1")
    state = make_job.hardware("u1")
    colors = sorted(set(heads))
    source = work / "source.3mf"
    mm.write_3mf(source, [(f"Part {i + 1}", colors.index(head) + 1, mm.box(*size), (20 + 55 * i, 30))
                          for i, (size, head) in enumerate(zip(sizes, heads, strict=True))],
                 [("Plate 1", list(range(len(sizes))))],
                 [("#" + state["filament_slots"][str(head + 1)]["hex"], "PLA") for head in colors])
    manifest = source_colors.inventory(source)
    picks = {head: jobs_filament.resolve_filament_selection(
        state, dict(state["filament_slots"][str(head + 1)], slot=head + 1)) for head in colors}
    decisions = {"schema": "part_slots_v1", "source_sha256": manifest["source_sha256"]}
    if len(colors) == 1:
        decisions.update(mode="single_color", selection=picks[colors[0]])
    else:
        decisions.update(mode="per_part", choices={
            row["key"]: picks[colors[row["source_extruder"] - 1]]
            for row in source_colors.canonical_prompts(manifest)})
    job_path = work / "JOB.json"
    job_path.write_text(json.dumps({"downloaded_file": str(source), "printer_model": adapter.key,
                                    "audit": {"plates": 1}, "color_decisions": decisions}))
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: state)
    monkeypatch.setattr(spoolman_client, "get_spool", lambda *a, **k: None)
    with _show_slicer_logs_on_failure(monkeypatch):
        output = jobs_slice.slice_job(job_path)
    saved = json.loads(job_path.read_text())
    assert saved["gcode_verified"] is True
    assert saved["tool_mapping"] == {str(head): head + 1 for head in colors}
    return Path(output).read_text(errors="replace"), saved


def _check(text, heads):
    """The whole-file checks every U1 slice must pass; returns the reading."""
    reading = u1.read(text)
    print("\n" + u1.describe(reading))
    assert u1.head_problems(reading, heads) == []
    assert u1.change_problems(reading, u1.sliced_temperatures(text)) == []
    assert u1.unprimed_changes(reading) == []
    assert u1.end_problems(reading) == []
    assert u1.foreign_problems(reading, u1.reference_vocabulary()) == []
    return reading


@pytest.mark.parametrize("heads", [[2], [1, 3], [3, 0, 2, 1]], ids=["one-head", "two-heads", "four-heads"])
def test_real_orca_changes_heads_as_snapmakers_files_do(work, monkeypatch, heads):
    sizes = BLOCKS[:len(heads)]
    text, _saved = _slice(work, monkeypatch, sizes, heads)
    reading = _check(text, heads)
    assert u1.part_problems(reading, [(*size, head) for size, head in zip(sizes, heads, strict=True)],
                            wall_width=u1.outer_wall_width(text)) == []
    if len(heads) > 1:
        assert {change.head for change in reading.changes} == set(heads)  # changed to, not only started on
        assert all("G1 Z1.5 F600" in change.block for change in reading.changes)  # clears the print first
    else:
        assert reading.changes == ()


def test_real_orca_head_changes_near_the_height_limit_stay_inside_the_build_volume(work, monkeypatch):
    """The lift before a change shrinks at the top: the slice's own bounds check (270 mm) passes it."""
    sizes = [(24, 24, 269.0), (26, 22, 269.0)]
    text, saved = _slice(work, monkeypatch, sizes, [0, 1])
    reading = _check(text, [0, 1])
    print("top Z", saved["offline_check"]["bounds_mm"]["z"])
    assert max(part.top for part in reading.parts.values()) > 268.5  # a full 1.5 mm lift would pass 270 mm
    assert saved["offline_check"]["bounds_mm"]["z"][1] <= 270


@pytest.mark.parametrize("head", [0, 3])
def test_real_orca_slices_the_coin_at_source_size_on_the_picked_head(work, monkeypatch, head):
    text, saved = _slice(work, monkeypatch, [COIN], [head])
    assert saved["plate_merge"]["mode"] == "merge" and saved["plate_merge"]["objects_out"] == 1
    assert u1.part_problems(_check(text, [head]), [(*COIN, head)], wall_width=u1.outer_wall_width(text)) == []


def test_real_orca_slices_every_clip_part_once_at_source_size_on_the_picked_head(work, monkeypatch):
    outputs, saved, _adapter = _slice_approved_split(work, monkeypatch, sizes=CLIP)
    assert len(outputs) == len(saved["derived_plates"]) == 2
    printed = []
    for path, row in zip(outputs, saved["derived_plates"], strict=True):
        text = Path(path).read_text(errors="replace")
        ids = [key.split(":")[0] for key in row["part_keys"]]
        assert u1.part_problems(_check(text, [2]), [(*CLIP[i], 2) for i in ids],
                                wall_width=u1.outer_wall_width(text)) == [], Path(path).name
        printed += ids
    assert sorted(printed) == sorted(CLIP)


def test_real_orca_ad5x_two_color_slice_keeps_the_shared_nozzle_and_gets_no_u1_command(work, monkeypatch):
    use_model(monkeypatch, "flashforge.ad5x")
    from tests.slicer import test_spacing_minimums_real as sp
    state = sp._state()
    source = sp._source(work / "source.3mf", [((30, 22), 2.0, (20, 30)), ((34, 24), 2.4, (80, 30))])
    manifest = source_colors.inventory(source)
    job_path = work / "JOB.json"
    job_path.write_text(json.dumps({"downloaded_file": str(source), "printer_model": "flashforge.ad5x",
                                    "audit": {"plates": 1},
                                    "color_decisions": sp._decisions(state, manifest, second_slot_object=3)}))
    monkeypatch.setattr(model_job.printer_state, "load", lambda *a, **k: state)
    monkeypatch.setattr(spoolman_client, "get_spool", lambda *a, **k: None)
    with _show_slicer_logs_on_failure(monkeypatch):
        text = Path(jobs_slice.slice_job(job_path)).read_text(errors="replace")
    reading = u1.read(text)
    print("\n" + u1.describe(reading))
    names = u1.command_names(reading)
    assert "START_PRINT" in names and "END_PRINT" in names
    assert not [name for name in names if name.startswith("SM_") or name in ("PRINT_START", "PRINT_END")]
    assert reading.printing_heads == {0, 1} and reading.changes
    # One hotend: no heater line names a second one.
    assert not re.search(r"^M10[49]\b[^;\n]*T[1-9]", text, re.M)
    assert re.search(r"^; single_extruder_multi_material = 1\s*$", text, re.M)
