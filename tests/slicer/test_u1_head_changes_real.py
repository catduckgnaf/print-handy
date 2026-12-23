"""What the pinned real Orca writes for a Snapmaker U1: head changes, the coin and the clip (#2230 section 1).

P13/P14: one, two and four heads through the production slice (jobs.slice.slice_job), read with
tests/slicer/u1_head_changes.py and compared with the Snapmaker Orca files in
tests/printers/fixtures/u1_native. The same reader and checks run offline on those files, and on broken
copies of them, in tests/slicer/test_u1_head_changes_2230.py.

The coin and the clip are procedural substitutes for the archived private jobs (the facts in
tests/pipeline/fixtures/u1_archive_fingerprints.json): one coin part merged onto one head, and seven clip
parts split at full size over two plates on one head.

P10/P11: one, two and four heads whose spools differ in material label, temperature, density and vendor flow.
Each head's own values are read back from the G-code: the config block, the heater commands in force while it
prints, the filament its walls push and the usage Orca reports. The settings files are checked offline in
tests/printers/test_u1_per_tool_material_2230.py.

Skipped unless PRINT_HANDY_REAL_SLICER=1 (CI's Slicer test jobs). Offline: no printer is contacted.
"""
import json
import math
import os
import re
import tempfile
from pathlib import Path

import pytest

from print_handy.core import model_job, source_colors, spoolman_client
from print_handy.jobs import filament as jobs_filament
from print_handy.jobs import slice as jobs_slice
from print_handy.printers import job_checks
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


def _spool(material, name, vendor, density, nozzle):
    """A Spoolman filament of the PETG family; one bed temperature, since the heads share the bed."""
    return {"material": material, "name": name, "vendor": {"name": vendor}, "density": density,
            "settings_extruder_temp": nozzle, "settings_bed_temp": 80}


# head: its spool, and what its G-code must carry. The stainless nozzles scale the vendor flow by 0.95; their
# temperature offset is 0 in this suite (tests/conftest.py). Vendor flows, head 1 to 4: Generic PETG 1,
# PolyLite PETG 0.92, Snapmaker PETG HF 0.95, Generic PETG 1.
SPOOLS = {0: _spool("PETG", "Black", "Overture", 1.21, 235),
          1: _spool("PET", "Clear", "Polymaker", 1.29, 245),
          2: _spool("PETG", "PETG HF Red", "Snapmaker", 1.37, 255),
          3: _spool("PETG Pro", "Blue", "Overture", 1.45, 265)}
SLICED = {0: u1.HeadSettings("PETG", 235, 235, 0.95, 1.21),
          1: u1.HeadSettings("PET", 245, 245, 0.874, 1.29),
          2: u1.HeadSettings("PETG", 255, 255, 0.9025, 1.37),
          3: u1.HeadSettings("PETG Pro", 265, 265, 0.95, 1.45)}


@pytest.fixture
def work():
    WORK.mkdir(exist_ok=True)  # Flatpak Orca has a private /tmp: work inside the checkout
    with tempfile.TemporaryDirectory(dir=WORK) as path:
        yield Path(path)


def _slice(work, monkeypatch, sizes, heads, spools=None):
    """Slice one box per size on the U1, part i on heads[i]: (G-code text, saved job).

    spools is {head: Spoolman filament}; without it every head holds the fixture's plain PLA. Head 1's is
    the printer's active spool, whichever heads the job uses.
    """
    adapter = use_model(monkeypatch, "snapmaker.u1")
    state = make_job.hardware("u1")
    on_file = {}
    for head, filament in (spools or {}).items():
        slot = state["filament_slots"][str(head + 1)]
        slot.update(material=filament["material"], name=filament["name"])
        on_file[slot["spoolman_id"]] = {"id": slot["spoolman_id"], "filament": filament}
        if head == 0:
            state["spool"].update({key: filament[key] for key in ("material", "name", "density")})
    colors = sorted(set(heads))
    source = work / "source.3mf"
    mm.write_3mf(source, [(f"Part {i + 1}", colors.index(head) + 1, mm.box(*size), (20 + 55 * i, 30))
                          for i, (size, head) in enumerate(zip(sizes, heads, strict=True))],
                 [("Plate 1", list(range(len(sizes))))],
                 [("#" + state["filament_slots"][str(head + 1)]["hex"],
                   state["filament_slots"][str(head + 1)]["material"]) for head in colors])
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
    monkeypatch.setattr(spoolman_client, "get_spool", lambda spool_id, **k: on_file.get(int(spool_id)))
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


@pytest.mark.parametrize("heads", [[2], [1, 2], [3, 0, 2, 1]], ids=["one-head", "two-heads", "four-heads"])
def test_real_orca_prints_each_head_with_its_own_spools_material_temperature_flow_and_density(work, monkeypatch, heads):
    text, saved = _slice(work, monkeypatch, [(20, 20, 2.0)] * len(heads), heads, SPOOLS)
    reading = _check(text, heads)
    settings_, usage = u1.head_settings(text), u1.filament_usage(text, reading)
    width, height = u1.outer_wall_width(text), float(job_checks._config(text, "layer_height"))
    flow = {head: u1.printed_flow(reading, head, wall_width=width, layer_height=height) for head in heads}
    print("settings", settings_, "\nusage", usage, "\nprinted flow", flow)
    assert {head: settings_[head] for head in heads} == {head: SLICED[head] for head in heads}
    # The heater commands: every printed move of a head runs at that head's target, after an M109 for it.
    assert u1.printing_targets(reading) == {head: {SLICED[head].nozzle} for head in heads}
    assert saved["provenance"]["tool_temperatures"] == {
        str(head): {"nozzle": SLICED[head].nozzle, "nozzle_initial_layer": SLICED[head].nozzle} for head in heads}
    # The moves themselves, not only the config block, carry each head's flow.
    assert flow == pytest.approx({head: SLICED[head].flow_ratio for head in heads}, rel=0.005)
    # A head that does not print is never heated (the start may name it, with a target of 0) and uses nothing.
    heated = {heat[0] for heat in map(u1.heater, reading.commands) if heat is not None and heat[1] > 0}
    assert heated == set(heads)
    assert {head for head, used in usage.items() if used.mm > 0} == set(heads)
    for head in heads:
        used = usage[head]
        assert used.cm3 == pytest.approx(used.mm * math.pi * (1.75 / 2) ** 2 / 1000, abs=0.011)
        # Orca rounds both to 0.01; the densities are 6% apart, more than that rounding on these parts.
        assert used.grams == pytest.approx(used.mm * math.pi * (1.75 / 2) ** 2 / 1000 * SLICED[head].density,
                                           abs=0.011)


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
    # Its two plain PLA slots keep the AD5X's own tuned PLA flow and one shared hotend target.
    assert [job_checks._config_numbers(text, key) for key in ("filament_flow_ratio", "filament_density")] == [
        [0.98, 0.98], [1.24, 1.24]]
    assert len(set(job_checks._config_numbers(text, "nozzle_temperature"))) == 1
