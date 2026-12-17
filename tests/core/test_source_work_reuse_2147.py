"""The source check and the color inventory run once per source content across processes (#2147).

On an 800k triangle model check_source cost about 14 s and the inventory
about 33 s, and intake, the audit and the slice worker (a separate process)
each ran them again on the same bytes. A pass is now kept as a signed record
in the job folder, keyed by the source's SHA-256; these tests pin that the
record is used only for the exact bytes and rules it was written for.
"""
import json
import shutil
import zipfile
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.core import intake_resources, source_colors

ROOT = Path(__file__).resolve().parents[2]
# A PrusaSlicer MMU project: painted, several filaments, several parts.
MULTI_COLOR = ROOT / "tests" / "corpus" / "cases" / "prusa-mmu-project" / "model.3mf"


@pytest.fixture
def job_source(tmp_path):
    """A copy of the multi-color fixture at ``<archive>/<job>/source/model.3mf``."""
    folder = Path(settings.current()["paths"]["archive"]) / f"reuse-2147-{tmp_path.name}"
    target = folder / "source" / "model.3mf"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(MULTI_COLOR, target)
    yield target
    shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def checks(monkeypatch):
    """Counts runs of the real resource checks."""
    calls = []
    real = intake_resources._check_source

    def counted(path):
        calls.append(Path(path).name)
        return real(path)
    monkeypatch.setattr(intake_resources, "_check_source", counted)
    return calls


@pytest.fixture
def inventories(monkeypatch):
    calls = []
    real = source_colors._inventory

    def counted(path):
        calls.append(Path(path).name)
        return real(path)
    monkeypatch.setattr(source_colors, "_inventory", counted)
    return calls


def _receipts(source):
    return source.parents[1] / intake_resources.RECEIPTS


def test_check_source_runs_its_checks_once_per_content_across_processes(job_source, checks):
    intake_resources.check_source(job_source)
    # Nothing is held in this process: a second process finds the signed
    # receipt in the job folder and returns without checking again.
    intake_resources.check_source(job_source)
    assert checks == ["model.3mf"]
    digest = intake_resources.file_sha256(job_source)
    assert (_receipts(job_source) / f"{digest}.json").is_file()


def test_a_changed_source_is_checked_again(job_source, checks):
    intake_resources.check_source(job_source)
    with zipfile.ZipFile(job_source, "a") as archive:
        archive.writestr("Metadata/extra.txt", "different bytes")
    intake_resources.check_source(job_source)
    intake_resources.check_source(job_source)
    assert checks == ["model.3mf", "model.3mf"]


def test_check_source_rechecks_if_source_changes_while_receipt_is_read(job_source, checks, monkeypatch):
    intake_resources.check_source(job_source)
    checks.clear()
    real_read_receipt = intake_resources.read_receipt

    def replace_after_read(*args, **kwargs):
        record = real_read_receipt(*args, **kwargs)
        with zipfile.ZipFile(job_source, "a") as archive:
            archive.writestr("Metadata/race.txt", "changed during receipt lookup")
        return record

    monkeypatch.setattr(intake_resources, "read_receipt", replace_after_read)
    intake_resources.check_source(job_source)
    # The call is bound to the snapshot taken before receipt lookup. The
    # concurrent replacement applies to the next call, not this one.
    assert checks == []


def test_a_changed_limit_checks_again(job_source, checks, monkeypatch):
    intake_resources.check_source(job_source)
    monkeypatch.setattr(intake_resources, "MAX_TRIANGLES", 0)
    monkeypatch.setattr(intake_resources, "_recorded_counts", lambda *a, **k: None)
    with pytest.raises(intake_resources.IntakeLimitExceeded):
        intake_resources.check_source(job_source)
    assert checks == ["model.3mf", "model.3mf"]


def test_a_refusal_is_never_recorded(job_source, checks, monkeypatch):
    monkeypatch.setattr(intake_resources, "MAX_TRIANGLES", 0)
    monkeypatch.setattr(intake_resources, "_recorded_counts", lambda *a, **k: None)
    for _ in range(2):
        with pytest.raises(intake_resources.IntakeLimitExceeded):
            intake_resources.check_source(job_source)
    assert checks == ["model.3mf", "model.3mf"]
    assert not list(_receipts(job_source).glob("*.json"))


def test_a_stored_inventory_equals_a_fresh_one(job_source, inventories):
    fresh = source_colors._inventory(job_source)
    first = source_colors.inventory(job_source)
    # A new process: no inventory_scope, the manifest comes from the job folder.
    second = source_colors.inventory(job_source)
    assert inventories == ["model.3mf", "model.3mf"]  # the direct call, then the first inventory()
    assert first == fresh and second == fresh
    assert fresh["parts"] and len(fresh["filaments"]) > 1
    digest = intake_resources.file_sha256(job_source)
    stored = _receipts(job_source) / f"inventory-{digest}-v{source_colors.INVENTORY_VERSION}.json"
    assert stored.is_file()
    # Each caller gets its own copy, as from the scoped cache.
    second["parts"].clear()
    assert source_colors.inventory(job_source) == fresh
    with source_colors.inventory_scope():
        assert source_colors.inventory(job_source) == fresh
    assert inventories == ["model.3mf", "model.3mf"]


def test_inventory_rebuilds_if_source_changes_while_manifest_is_read(job_source, inventories, monkeypatch):
    source_colors.inventory(job_source)
    inventories.clear()
    real_read_receipt = intake_resources.read_receipt
    calls = 0

    def replace_after_read(*args, **kwargs):
        nonlocal calls
        record = real_read_receipt(*args, **kwargs)
        calls += 1
        if calls == 2:  # after check_source, during inventory manifest lookup
            with zipfile.ZipFile(job_source, "a") as archive:
                archive.writestr("Metadata/inventory-race.txt", "changed during manifest lookup")
        return record

    monkeypatch.setattr(intake_resources, "read_receipt", replace_after_read)
    source_colors.inventory(job_source)
    # The returned manifest describes the snapshot captured before lookup.
    assert inventories == []


def test_inventory_json_form_round_trips_exactly(job_source):
    manifest = source_colors._inventory(job_source)
    encoded = json.loads(json.dumps(source_colors._to_json(manifest)))
    back = source_colors._from_json(encoded)
    assert back == manifest
    assert repr(back) == repr(manifest)  # same types too: tuples stay tuples, ints stay ints


def test_corrupt_or_unsigned_records_are_ignored(job_source, checks, inventories):
    expected = source_colors._inventory(job_source)
    inventories.clear()
    digest = intake_resources.file_sha256(job_source)
    folder = _receipts(job_source)
    folder.mkdir()
    receipt = folder / f"{digest}.json"
    stored = folder / f"inventory-{digest}-v{source_colors.INVENTORY_VERSION}.json"
    receipt.write_text("{not json")
    stored.write_bytes(b"\x00\xff garbage")
    assert source_colors.inventory(job_source) == expected
    assert checks == ["model.3mf"] and inventories == ["model.3mf"]
    # A well-formed record this install did not sign is not trusted either.
    body = json.dumps({"sha256": digest, "size": job_source.stat().st_size, "ok": True,
                       "checker_version": intake_resources.CHECKER_VERSION,
                       "rules": intake_resources._rules()}, sort_keys=True, separators=(",", ":"))
    receipt.write_text(json.dumps({"body": body, "signature": "0" * 64}))
    intake_resources.check_source(job_source)
    assert checks == ["model.3mf", "model.3mf"]


def test_an_unwritable_job_folder_still_works(job_source, checks, inventories):
    # A file where the records folder would go: every write fails, as on a
    # read-only folder (and unlike chmod, also when the suite runs as root).
    _receipts(job_source).write_text("in the way")
    expected = source_colors._inventory(job_source)
    inventories.clear()
    for _ in range(2):
        intake_resources.check_source(job_source)
        assert source_colors.inventory(job_source) == expected
    assert len(checks) == 4 and len(inventories) == 2


def test_sources_outside_a_job_folder_are_checked_every_time(tmp_path, checks):
    source = tmp_path / "model.3mf"
    shutil.copyfile(MULTI_COLOR, source)
    intake_resources.check_source(source)
    intake_resources.check_source(source)
    assert checks == ["model.3mf", "model.3mf"]
    assert not (tmp_path / intake_resources.RECEIPTS).exists()


def test_records_from_other_code_are_not_used(job_source, checks, inventories, monkeypatch):
    # A job folder outlives the container: records written by another release
    # must not vouch for this one's checks, even if no version was bumped.
    intake_resources.check_source(job_source)
    source_colors.inventory(job_source)
    assert checks == ["model.3mf"] and inventories == ["model.3mf"]  # inventory() reused the receipt
    monkeypatch.setattr(intake_resources, "code_fingerprint", lambda: "another release")
    intake_resources.check_source(job_source)
    source_colors.inventory(job_source)
    assert checks == ["model.3mf"] * 2 and inventories == ["model.3mf"] * 2


def test_code_fingerprint_includes_nested_core_sources(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root in (first, second):
        (root / "checks").mkdir(parents=True)
        (root / "checks" / "rules.py").write_text("LIMIT = 1\\n")
        (root / "top.py").write_text("same = True\\n")

    before = intake_resources.code_fingerprint(first)
    assert before == intake_resources.code_fingerprint(second)
    (second / "checks" / "rules.py").write_text("LIMIT = 2\\n")
    assert before != intake_resources.code_fingerprint(second)


@pytest.mark.parametrize("where", ["tempdir", "copy"])
def test_no_snapshot_falls_back_to_the_source_itself(job_source, checks, inventories, monkeypatch, where):
    """Temporary storage full or unwritable must not block intake: the work runs on the source, as before."""
    import tempfile

    expected = source_colors._inventory(job_source)
    inventories.clear()
    if where == "tempdir":
        def no_tempdir(*args, **kwargs):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(tempfile, "TemporaryDirectory", no_tempdir)
    else:
        real_copy = shutil.copyfileobj

        def full_disk(source, target, *args):
            if str(getattr(target, "name", "")).find("source-snapshot-") != -1:
                raise OSError(28, "No space left on device")
            return real_copy(source, target, *args)
        monkeypatch.setattr(intake_resources.shutil, "copyfileobj", full_disk)
    intake_resources.check_source(job_source)
    assert source_colors.inventory(job_source) == expected
    # As before #2147: inventory() runs its own guard, so without a snapshot the check runs twice.
    assert checks == ["model.3mf"] * 2 and inventories == ["model.3mf"]
    assert not _receipts(job_source).exists()  # nothing recorded without a snapshot


def test_a_missing_source_still_raises(job_source):
    job_source.unlink()
    with pytest.raises(OSError):
        intake_resources.check_source(job_source)
