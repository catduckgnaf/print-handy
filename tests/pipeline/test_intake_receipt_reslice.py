"""A re-sliced intake job's verified artifact brings its SLICE_FAILED receipt up to date.

Seen live: an intake slice failed (receipt SLICE_FAILED, sliced false), the
operator re-sliced the job's JOB.json and started it with print-now, and the
run logged "receipt ... records no hash for ...; receipt left unchanged".
The receipt stayed SLICE_FAILED for a print that was running.
"""
import json
import logging
import tempfile
from pathlib import Path
from unittest import mock

from print_handy.gcode import artifact as gcode_artifact
from print_handy.launch import print_now as launch_print_now

IID = "b" * 64


def _setup(d, *, binding_sha=None):
    folder = Path(d) / "job"
    (folder / "sliced").mkdir(parents=True)
    gcode = folder / "sliced" / "plate_1.gcode"
    gcode.write_text("PRINT_START\nM190 S50\nM109 S220\nPRINT_END\n")
    sha = gcode_artifact.file_sha256(gcode)
    job_path = folder / "JOB.json"
    job = {"title": "X", "intake_id": IID, "gcode": str(gcode), "gcode_verified": True,
           "artifact_binding": {"gcode_sha256": binding_sha or sha}}
    job_path.write_text(json.dumps(job))
    receipts = Path(d) / "model-link-intakes"
    receipts.mkdir()
    receipt_path = receipts / f"{IID}.json"
    receipt_path.write_text(json.dumps({
        "intake_id": IID, "status": "SLICE_FAILED", "sliced": False, "uploaded": False, "started": False,
        "job_json": str(job_path.resolve()), "slice_error": "slicer exited -5"}, indent=2) + "\n")
    return job, job_path, gcode.resolve(), sha, receipt_path, receipts


def _start(d, job, job_path, gcode, sha, receipts):
    with mock.patch.object(launch_print_now, "INTAKE_RECEIPTS", receipts), \
            mock.patch.object(launch_print_now, "_settle_intake_start_claim"):
        return launch_print_now._record_intake_receipt_started(
            job, job_path, gcode, sha, {"started": True, "print_number": 161})


def test_reslice_of_failed_intake_records_artifact_and_start():
    with tempfile.TemporaryDirectory() as d:
        job, job_path, gcode, sha, receipt_path, receipts = _setup(d)
        assert _start(d, job, job_path, gcode, sha, receipts) == receipt_path
        receipt = json.loads(receipt_path.read_text())
        assert receipt["gcode_sha256"] == {str(gcode): sha}
        assert str(gcode) in receipt["gcodes"]
        assert receipt["sliced"] is True and "slice_error" not in receipt
        assert receipt["status"] == "STARTED" and receipt["started"] is True
        assert receipt["print_number"] == 161


def test_artifact_not_matching_the_jobs_verified_hash_leaves_receipt_alone(caplog):
    with tempfile.TemporaryDirectory() as d:
        job, job_path, gcode, sha, receipt_path, receipts = _setup(d, binding_sha="0" * 64)
        before = receipt_path.read_text()
        with caplog.at_level(logging.WARNING, logger="print_handy.launch.print_now"):
            assert _start(d, job, job_path, gcode, sha, receipts) is None
        assert receipt_path.read_text() == before
        assert any("records no hash" in record.getMessage() for record in caplog.records)


def test_unverified_job_artifact_leaves_receipt_alone():
    with tempfile.TemporaryDirectory() as d:
        job, job_path, gcode, sha, receipt_path, receipts = _setup(d)
        job["gcode_verified"] = False
        before = receipt_path.read_text()
        assert _start(d, job, job_path, gcode, sha, receipts) is None
        assert receipt_path.read_text() == before
