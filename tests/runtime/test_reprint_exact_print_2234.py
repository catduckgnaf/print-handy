"""'print N' repeats exactly what print N ran (#2234). Offline; no printer.

Before this, resolve_print took the printer from the job's CURRENT
JOB.json and, when print N's own slice was no longer current, silently
substituted the job's newest slice — possibly made for another printer.
Now the registry records the printer and G-code hash per print number at
mint time, and 'print N' either returns N's own artifact on N's printer or
raises ReprintNeedsReslice naming what changed. Old registry entries
without a recorded printer still resolve as before.
"""
import copy
import json
import os

import pytest

from print_handy import settings
from print_handy.runtime import _config, print_control
from print_handy.runtime.print_next import NextPlateError, ReprintNeedsReslice

U1 = "snapmaker-u1"
AD5X = "flashforge-ad5x"


@pytest.fixture(autouse=True)
def two_printers(tmp_path, monkeypatch):
    data = copy.deepcopy(_config.cfg())
    base = copy.deepcopy(data["printers"][0])
    data["printers"] = [{**base, "id": U1, "name": "U1"}, {**base, "id": AD5X, "name": "AD5X"}]
    monkeypatch.setattr(_config, "_override", data)
    monkeypatch.setattr(settings, "_override", data)  # the roster the launch path reads
    monkeypatch.setattr(print_control, "PRINT_NUMBERS", tmp_path / "print_numbers.json")
    monkeypatch.setenv("REPRINT_QUEUE_STATE", str(tmp_path / "reprint_queue.json"))
    return data


def _launched(tmp_path, printer_id, *, mint=True):
    """One job sliced for ``printer_id`` and launched once; returns (job_json, gcode, number)."""
    run = tmp_path / "wall-hook--a"
    d = run / "sliced/orca/first"
    d.mkdir(parents=True)
    g = d / "plate_1.gcode"
    g.write_text(f"; sliced for {printer_id}\nG1 X1\n")
    job_json = run / "JOB.json"
    job_json.write_text(json.dumps({"title": "Wall Hook", "gcode": str(g), "printer_id": printer_id}))
    launch = d / "plate_1.launch.json"
    launch.write_text(json.dumps({"file": "wall-hook.gcode"}))
    sliced_at = launch.stat().st_mtime - 60  # sliced before it launched
    os.utime(g, (sliced_at, sliced_at))
    number = print_control.mint_launch_number(job_json.resolve(), artifact=g.resolve()) if mint else None
    return job_json, g, number


def _reslice_for(job_json, printer_id):
    """Re-slice the job for another printer after it printed (no launch of the new slice)."""
    d = job_json.parent / "sliced/orca/second"
    d.mkdir(parents=True)
    g2 = d / "plate_1.gcode"
    g2.write_text(f"; sliced for {printer_id}\nG1 X2\n")
    job = json.loads(job_json.read_text())
    job.update(gcode=str(g2), printer_id=printer_id)
    job_json.write_text(json.dumps(job))
    return g2


def test_mint_records_the_printer_and_gcode_hash(tmp_path):
    _job_json, g, number = _launched(tmp_path, U1)
    entry = next(e for e in print_control._load_number_registry()["launches"] if e["number"] == number)
    assert entry["printer_id"] == U1
    assert entry["gcode_sha256"] == print_control.hashlib.sha256(g.read_bytes()).hexdigest()


def test_print_n_targets_its_own_gcode_on_its_own_printer(tmp_path):
    _job_json, g, number = _launched(tmp_path, U1)
    target = print_control.resolve_print(str(number), tmp_path)
    assert target["gcode"] == str(g.resolve())
    assert target["printer_id"] == U1 and target["index"] == number
    assert target["resliced"] is False
    assert "again from the start on " in print_control.again_question(target)


def test_reslice_for_another_printer_never_moves_print_n_there(tmp_path):
    """(a) The job was re-sliced for the AD5X after print N ran on the U1."""
    job_json, _g, number = _launched(tmp_path, U1)
    new = _reslice_for(job_json, AD5X)
    with pytest.raises(ReprintNeedsReslice) as caught:
        print_control.resolve_print(str(number), tmp_path)
    exc = caught.value
    assert exc.number == number and exc.printer_id == U1
    assert "ran on" in exc.reason
    assert exc.job_json == str(job_json.resolve())
    assert str(new) not in str(exc)


def test_replaced_artifact_is_never_substituted(tmp_path):
    """(b) Print N's own G-code file was rewritten after it ran."""
    _job_json, g, number = _launched(tmp_path, U1)
    g.write_text("; other bytes\nG1 X9\n")
    with pytest.raises(ReprintNeedsReslice, match="changed since it ran"):
        print_control.resolve_print(str(number), tmp_path)


def test_missing_artifact_is_never_substituted(tmp_path):
    _job_json, g, number = _launched(tmp_path, U1)
    g.unlink()
    with pytest.raises(ReprintNeedsReslice, match="gone"):
        print_control.resolve_print(str(number), tmp_path)


def test_printer_removed_from_the_roster_offers_reslice(tmp_path, two_printers):
    _job_json, _g, number = _launched(tmp_path, AD5X)
    two_printers["printers"] = two_printers["printers"][:1]
    with pytest.raises(ReprintNeedsReslice, match="no longer set up"):
        print_control.resolve_print(str(number), tmp_path)


def test_reprint_needs_reslice_is_still_a_next_plate_error(tmp_path):
    job_json, _g, number = _launched(tmp_path, U1)
    _reslice_for(job_json, AD5X)
    with pytest.raises(NextPlateError, match=f"print #{number} cannot be repeated exactly"):
        print_control.resolve_print(str(number), tmp_path)


def test_old_registry_entry_without_a_fingerprint_offers_reslice(tmp_path):
    """(c) An entry numbered before hashes were kept has nothing to verify its bytes against:
    "print N" offers the re-slice on the job's printer instead of an unchecked exact repeat."""
    job_json, g, _ = _launched(tmp_path, AD5X, mint=False)
    registry = {"launches": [{"number": 161, "job": str(job_json.resolve()),
                              "artifact": str(g.resolve()), "at": g.parent.joinpath("plate_1.launch.json").stat().st_mtime}]}
    (tmp_path / "print_numbers.json").write_text(json.dumps(registry))
    with pytest.raises(ReprintNeedsReslice, match="numbered before") as caught:
        print_control.resolve_print("161", tmp_path)
    assert caught.value.number == 161
    assert caught.value.printer_id == AD5X  # the job's printer, for the re-slice defaults
    # The legacy entry is kept as written: no printer is invented for it.
    kept = print_control._load_number_registry()["launches"]
    assert [e.get("printer_id") for e in kept if e["number"] == 161] == [None]


def test_unreadable_artifact_offers_reslice_not_a_failure(tmp_path, monkeypatch):
    """Review of #2245: a read that fails after the file check still lands on the re-slice offer."""
    from print_handy.runtime import print_next
    _job_json, _g, number = _launched(tmp_path, U1)

    def unreadable(path):
        raise PermissionError(13, "Permission denied", str(path))
    monkeypatch.setattr(print_next, "_sha256", unreadable)
    with pytest.raises(ReprintNeedsReslice, match="can no longer be read"):
        print_control.resolve_print(str(number), tmp_path)


def test_a_launch_that_could_not_be_hashed_is_never_repeated_as_exact(tmp_path):
    """Review of #2245: a hash that failed at mint time is recorded as unavailable, and "print N"
    then offers the re-slice even after the file is readable again with other bytes."""
    run = tmp_path / "wall-hook--b"
    d = run / "sliced/orca/first"
    d.mkdir(parents=True)
    g = d / "plate_1.gcode"
    job_json = run / "JOB.json"
    job_json.write_text(json.dumps({"title": "Wall Hook", "gcode": str(g), "printer_id": U1}))
    (d / "plate_1.launch.json").write_text(json.dumps({"file": "wall-hook.gcode"}))
    number = print_control.mint_launch_number(job_json.resolve(), artifact=g.resolve())  # not readable yet
    entry = next(e for e in print_control._load_number_registry()["launches"] if e["number"] == number)
    assert entry["gcode_sha256"] == print_control.GCODE_HASH_UNAVAILABLE
    g.write_text("; other bytes than it ran\nG1 X5\n")
    with pytest.raises(ReprintNeedsReslice, match="fingerprinted"):
        print_control.resolve_print(str(number), tmp_path)


def test_a_discovered_launch_is_never_repeated_as_exact(tmp_path):
    """Review of #2245: a launch nobody minted was never hashed when it ran, and a file time
    cannot prove its bytes are unchanged (a copy can keep an older one), so even an untouched
    file offers the re-slice."""
    _job_json, g, _ = _launched(tmp_path, U1, mint=False)
    [row] = [r for r in print_control.printed_jobs(tmp_path) if r["artifact"] == str(g.resolve())]
    assert row["gcode_sha256"] == print_control.GCODE_HASH_UNAVAILABLE
    with pytest.raises(ReprintNeedsReslice, match="not fingerprinted") as caught:
        print_control.resolve_print(str(row["index"]), tmp_path)
    assert caught.value.printer_id == U1


def test_a_launch_rewritten_before_discovery_is_never_repeated_as_exact(tmp_path):
    import os
    _job_json, g, _ = _launched(tmp_path, U1, mint=False)
    launched_at = g.parent.joinpath("plate_1.launch.json").stat().st_mtime
    g.write_text("; rewritten before anyone numbered it\nG1 X8\n")
    os.utime(g, (launched_at + 60, launched_at + 60))
    [row] = [r for r in print_control.printed_jobs(tmp_path) if r["artifact"] == str(g.resolve())]
    assert row["gcode_sha256"] == print_control.GCODE_HASH_UNAVAILABLE
    with pytest.raises(ReprintNeedsReslice, match="fingerprinted"):
        print_control.resolve_print(str(row["index"]), tmp_path)


def test_a_file_written_at_the_launch_time_itself_is_not_taken_as_the_bytes_that_ran(tmp_path):
    """Review of #2245: an mtime equal to the launch record's cannot prove the bytes predate it
    (coarse filesystem clocks, time-preserving copies), so it is unavailable too."""
    _job_json, g, _ = _launched(tmp_path, U1, mint=False)
    launched_at = g.parent.joinpath("plate_1.launch.json").stat().st_mtime
    g.write_text("; rewritten in the same clock tick as the launch\nG1 X9\n")
    os.utime(g, (launched_at, launched_at))
    [row] = [r for r in print_control.printed_jobs(tmp_path) if r["artifact"] == str(g.resolve())]
    assert row["gcode_sha256"] == print_control.GCODE_HASH_UNAVAILABLE
    with pytest.raises(ReprintNeedsReslice, match="fingerprinted"):
        print_control.resolve_print(str(row["index"]), tmp_path)


def test_a_rewrite_moments_after_launch_is_not_taken_as_the_bytes_that_ran(tmp_path):
    """Review of #2245: no grace window; a write even half a second after launch is unavailable."""
    import os
    _job_json, g, _ = _launched(tmp_path, U1, mint=False)
    launched_at = g.parent.joinpath("plate_1.launch.json").stat().st_mtime
    os.utime(g, (launched_at + 0.5, launched_at + 0.5))
    [row] = [r for r in print_control.printed_jobs(tmp_path) if r["artifact"] == str(g.resolve())]
    assert row["gcode_sha256"] == print_control.GCODE_HASH_UNAVAILABLE


@pytest.mark.parametrize("body", ["[]", "42", '"text"', "null"])
def test_a_job_record_that_is_not_an_object_offers_reslice(tmp_path, body):
    """Review of #2245: valid JSON that is not an object is an unreadable job record, never a crash."""
    job_json, _g, number = _launched(tmp_path, U1)
    job_json.write_text(body)
    with pytest.raises(ReprintNeedsReslice, match="job record can no longer be read") as caught:
        print_control.resolve_print(str(number), tmp_path)
    assert caught.value.number == number and caught.value.printer_id == U1


def test_the_fingerprint_is_the_launch_hash_not_a_later_read(tmp_path):
    """Review of #2245: the mint records the hash the launch took of the bytes it uploaded.
    A file rewritten between the upload and the mint is never certified as what ran."""
    run = tmp_path / "shelf--c"
    d = run / "sliced/orca/first"
    d.mkdir(parents=True)
    g = d / "plate_1.gcode"
    g.write_text("; the bytes that ran\nG1 X1\n")
    uploaded = print_control.hashlib.sha256(g.read_bytes()).hexdigest()
    job_json = run / "JOB.json"
    job_json.write_text(json.dumps({"title": "Shelf", "gcode": str(g), "printer_id": U1}))
    (d / "plate_1.launch.json").write_text(json.dumps({"file": "shelf.gcode"}))
    g.write_text("; rewritten after the upload, before the mint\nG1 X2\n")
    number = print_control.mint_launch_number(job_json.resolve(), artifact=g.resolve(), gcode_sha256=uploaded)
    entry = next(e for e in print_control._load_number_registry()["launches"] if e["number"] == number)
    assert entry["gcode_sha256"] == uploaded
    with pytest.raises(ReprintNeedsReslice, match="changed since it ran"):
        print_control.resolve_print(str(number), tmp_path)
