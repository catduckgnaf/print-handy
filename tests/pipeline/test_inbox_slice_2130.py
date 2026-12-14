"""#2130: the unattended inbox slice behind the Web UI print API.

The slicer, the audit and the intake questions are stubbed: these tests pin
what the job records (printer, slot, per-job bed target) and that every
question the pipeline would ask is a refusal, never an answer.
"""
import json

import pytest

from print_handy import settings
from print_handy.core import printer_state, threemf_canonical
from print_handy.jobs import audit as jobs_audit
from print_handy.jobs import common as jobs_common
from print_handy.jobs import filament as jobs_filament
from print_handy.jobs import inbox_slice
from print_handy.jobs import prompts as jobs_prompts
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from print_handy.jobs import store as jobs_store

PRINTER = "flashforge-ad5x"


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    local = tmp_path / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp_path}/hermes\n")
    data = settings.load(local=local, environ={})
    monkeypatch.setattr(settings, "current", lambda: data)
    source = tmp_path / "inbox" / "benchy.stl"
    source.parent.mkdir()
    source.write_bytes(b"solid benchy\nendsolid benchy\n")
    seen = {"colors": None, "sliced": None}
    monkeypatch.setattr(jobs_common, "ARCHIVE", tmp_path / "archive")
    monkeypatch.setattr(printer_state, "load", lambda printer_id=None: {"filament_slots": {}})
    monkeypatch.setattr(jobs_filament, "resolve_filament_selection",
                        lambda state, sel: {"slot": sel["slot"], "material": "PLA", "color": "black"})

    def copy(job, chosen, target):
        target.mkdir(parents=True, exist_ok=True)
        out = target / chosen["name"]
        out.write_bytes(source.read_bytes())
        return out

    monkeypatch.setattr(jobs_sources, "download_for_site", copy)
    monkeypatch.setattr(threemf_canonical, "intake_working_copy", lambda path: path)
    monkeypatch.setattr(jobs_audit, "audit", lambda path, printer_model=None: {"plates": 1})
    monkeypatch.setattr(jobs_prompts, "intake_unit_confirmation", lambda *a, **k: True)

    def colors(job_path, state, mode, slots, interactive):
        seen["colors"] = (mode, slots, interactive)
        return True

    monkeypatch.setattr(jobs_prompts, "intake_color_choices", colors)

    def fake_slice(job_path):
        job = json.loads(job_path.read_text())
        seen["sliced"] = job
        gcode = job_path.parent / "benchy.gcode"
        gcode.write_text("G28\n")
        job["gcode"] = str(gcode)
        jobs_store.write_job(job_path.parent, job)
        return gcode

    monkeypatch.setattr(jobs_slice, "slice_job", fake_slice)
    monkeypatch.setattr(jobs_store, "unverified_artifact", lambda job: None)
    return type("P", (), {"source": source, "seen": seen, "archive": tmp_path / "archive"})


def test_records_printer_slot_and_bed_target_and_returns_the_gcode_hash(pipeline):
    result = inbox_slice.inbox_slice(pipeline.source, PRINTER, 3, 40.0, archive=pipeline.archive)
    job = pipeline.seen["sliced"]
    assert job["printer_id"] == PRINTER
    assert job["filament_selection"]["slot"] == 3
    assert job["bed_override_c"] == 40 and isinstance(job["bed_override_c"], int)
    assert pipeline.seen["colors"] == ("single_color", [3], False)
    import hashlib
    assert result["gcode_sha256"] == hashlib.sha256(b"G28\n").hexdigest()
    assert (result["printer_id"], result["slot"], result["bed_c"]) == (PRINTER, 3, 40)


def test_no_bed_target_leaves_the_job_without_one(pipeline):
    inbox_slice.inbox_slice(pipeline.source, PRINTER, 3, None, archive=pipeline.archive)
    assert "bed_override_c" not in pipeline.seen["sliced"]


@pytest.mark.parametrize("change,reason", [
    ({"printer_id": "nope"}, "no printer with id"),
    ({"bed_c": 0}, "invalid job bed temperature"),
    ({"bed_c": 400}, "invalid job bed temperature"),
    ({"missing": True}, "not in the inbox"),
])
def test_refusals_before_slicing(pipeline, change, reason):
    source = pipeline.source.with_name("gone.stl") if change.get("missing") else pipeline.source
    with pytest.raises(inbox_slice.InboxSliceRefused, match=reason):
        inbox_slice.inbox_slice(source, change.get("printer_id", PRINTER), 3, change.get("bed_c", 40),
                                archive=pipeline.archive)
    assert pipeline.seen["sliced"] is None


def test_every_pipeline_question_is_a_refusal(pipeline, monkeypatch):
    monkeypatch.setattr(jobs_prompts, "intake_unit_confirmation", lambda *a, **k: False)
    with pytest.raises(inbox_slice.InboxSliceRefused, match="inch or mm"):
        inbox_slice.inbox_slice(pipeline.source, PRINTER, 3, 40, archive=pipeline.archive)
    monkeypatch.setattr(jobs_prompts, "intake_unit_confirmation", lambda *a, **k: True)
    monkeypatch.setattr(jobs_prompts, "intake_color_choices", lambda *a, **k: False)
    with pytest.raises(inbox_slice.InboxSliceRefused, match="color choices"):
        inbox_slice.inbox_slice(pipeline.source, PRINTER, 3, 40, archive=pipeline.archive)
    from print_handy.core.filament_warnings import FilamentWarningPending
    monkeypatch.setattr(jobs_prompts, "intake_color_choices", lambda *a, **k: True)

    def warn(job_path):
        raise FilamentWarningPending(["slot 3 holds PETG, the job asks for PLA"])

    monkeypatch.setattr(jobs_slice, "slice_job", warn)
    with pytest.raises(inbox_slice.InboxSliceRefused, match="filament warnings.*PETG"):
        inbox_slice.inbox_slice(pipeline.source, PRINTER, 3, 40, archive=pipeline.archive)


def test_an_unverified_or_multi_plate_slice_is_refused(pipeline, monkeypatch):
    monkeypatch.setattr(jobs_store, "unverified_artifact", lambda job: "the G-code failed its check")
    with pytest.raises(inbox_slice.InboxSliceRefused, match="did not verify"):
        inbox_slice.inbox_slice(pipeline.source, PRINTER, 3, 40, archive=pipeline.archive)


def test_cli_prints_one_result_line_or_refuses(pipeline, capsys):
    inbox_slice.command(pipeline.source, PRINTER, 3, 40)
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert line.startswith(inbox_slice.RESULT_PREFIX)
    assert json.loads(line[len(inbox_slice.RESULT_PREFIX):])["bed_c"] == 40
    with pytest.raises(SystemExit, match="^REFUSED: .*Nothing uploaded or started"):
        inbox_slice.command(pipeline.source, "nope", 3, 40)
