"""Per-launch print numbers, follow-ups after #988.

- A reader that only knows the job (a listener render, a confirmation) gets
  the job's NEWEST print, and accepts the job folder or its JOB.json (the
  folder form used to miss every time: "Print number unknown").
- A record without its own number takes the number minted for ITS launch,
  never the job's first print's (a reprint is not the original again).
- Concurrent starts, and a /print-again list during a start, never share or
  drop a number: the registry is locked.
- An old registry's first-print map converts into launch entries, so no
  number it held is ever issued again (#1817).
"""
import json
import threading
from datetime import datetime
from pathlib import Path

import pytest

from print_handy.runtime import discord_print_summary as summary
from print_handy.runtime import print_control as pc
from print_handy.runtime import print_records as records
from print_handy.runtime import state_file


def _ts(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


@pytest.fixture()
def registry(tmp_path, monkeypatch):
    path = tmp_path / "print_numbers.json"
    monkeypatch.setattr(pc, "PRINT_NUMBERS", path)
    return path


@pytest.fixture()
def job(tmp_path):
    d = tmp_path / "archive" / "panel"
    d.mkdir(parents=True)
    (d / "JOB.json").write_text(json.dumps({"title": "Panel"}))
    return d / "JOB.json"


# ---------------------------------------------------------------- readers

def test_job_readers_get_the_newest_print_from_folder_or_job_json(registry, job):
    registry.write_text(json.dumps({"numbers": {str(job.resolve()): 84}}))
    assert summary._print_number({"_job_path": str(job.parent)}) == 84   # legacy: first print
    pc.mint_launch_number(job.resolve(), at=_ts("2026-11-07T03:00:00Z"))   # "print 84 again"
    assert pc.latest_number_for_job(job) == 85
    assert summary._print_number({"_job_path": str(job.parent)}) == 85
    assert summary._print_number({"_job_path": str(job)}) == 85
    assert summary._print_number({"_job_path": str(job), "print_number": 84}) == 84  # its own wins


def test_a_record_without_its_own_number_takes_its_launchs_number(registry, job, tmp_path, monkeypatch):
    monkeypatch.setattr(records, "PRINTS_DIR", tmp_path / "Prints")
    registry.write_text(json.dumps({"numbers": {str(job.resolve()): 84}}))
    pc.mint_launch_number(job.resolve(), at=_ts("2026-11-06T02:42:00Z"))  # first launch mints #85
    pc.mint_launch_number(job.resolve(), at=_ts("2026-11-07T03:28:00Z"))  # reprint mints #86

    def number(started):
        ctx = {"job_key": "panel.gcode", "started_at": started,
               "slicer_settings": {"local_gcode": str(job.parent / "panel.gcode")}}
        return records.build_record_data("panel.gcode", stats={"state": "printing"}, context=ctx)["print_number"]
    assert number("2026-11-07T03:28:30Z") == 86
    assert number("2026-11-06T02:42:10Z") == 85
    assert number("2026-11-09T00:00:00Z") is None  # a launch nobody minted: never another print's number


# ---------------------------------------------------------------- locking

def test_concurrent_starts_never_share_or_drop_a_number(registry, tmp_path):
    jobs = [tmp_path / f"j{i}" / "JOB.json" for i in range(12)]
    got = []

    def start(path):
        got.append(pc.mint_launch_number(path))
    threads = [threading.Thread(target=start, args=(p,)) for p in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(got) == list(range(1, 13))
    launches = json.loads(registry.read_text())["launches"]
    assert sorted(e["number"] for e in launches) == list(range(1, 13))
    assert not registry.with_suffix(".json.lock").exists()


def test_a_held_lock_blocks_another_holder_and_a_stale_one_is_broken(registry):
    lock = registry.with_suffix(".json.lock")
    with pc._RegistryLock(registry):
        with pc._RegistryLock(registry):  # re-entrant in one thread
            assert lock.exists()
        assert lock.exists()
    assert not lock.exists()
    lock.write_text("")
    with pytest.raises(TimeoutError):
        with pc._RegistryLock(registry, wait_s=0.2):
            pass
    with pc._RegistryLock(registry, wait_s=0.2, stale_s=0.0):  # a crashed holder's lock
        pass
    assert not lock.exists()


def _short_waits(monkeypatch):
    real = state_file.locked
    monkeypatch.setattr(state_file, "locked", lambda path, **kwargs: real(path, **{**kwargs, "wait_s": 0.05}))


def test_the_print_list_gives_up_at_its_limit_behind_another_thread(registry, tmp_path, monkeypatch):
    """Several /print-again reads behind a held lock each waited for the ones before them."""
    _short_waits(monkeypatch)
    refused = threading.Semaphore(0)
    results = []

    def read():
        try:
            results.append(pc.printed_jobs(tmp_path))
        except TimeoutError as exc:
            results.append(str(exc))
        refused.release()
    threads = [threading.Thread(target=read) for _ in range(3)]
    with pc._RegistryLock(registry):
        for t in threads:
            t.start()
        in_time = [refused.acquire(timeout=20) for _ in threads]
    for t in threads:
        t.join()
    assert all(in_time)  # every read ended while the lock was still held
    assert results == [f"state file is locked: {registry}.lock"] * 3
    assert pc.printed_jobs(tmp_path) == []  # and the next one reads as usual


def test_a_start_still_waits_its_turn_for_a_number(registry, job, monkeypatch):
    """A mint refused at the limit would send the start out without a number."""
    _short_waits(monkeypatch)
    waiting, waits, got = threading.Event(), [], []
    real_for = state_file._thread_lock_for

    class Watched:
        def __init__(self, lock):
            self.lock, self.release = lock, lock.release

        def acquire(self, timeout=-1):
            waits.append(timeout)
            waiting.set()
            return self.lock.acquire(timeout=timeout)
    with pc._RegistryLock(registry):
        monkeypatch.setattr(state_file, "_thread_lock_for", lambda key: Watched(real_for(key)))
        starter = threading.Thread(target=lambda: got.append(pc.mint_launch_number(job)))
        starter.start()
        assert waiting.wait(20)
    starter.join()
    assert waits == [-1]  # no limit on the wait for the other thread
    assert got == [1]


# ---------------------------------------------------------------- old first-print map

def test_the_old_first_print_map_converts_once_and_never_reissues_a_number(registry, job):
    # A file from before per-launch numbering: #84 is held only by the 'numbers' map.
    other = str((job.parent.parent / "other" / "JOB.json"))
    registry.write_text(json.dumps({"numbers": {str(job.resolve()): 84, other: 3}, "launches": [
        {"number": 3, "job": other, "artifact": "", "at": _ts("2026-11-01T00:00:00Z")}]}))
    loaded = pc._load_number_registry(registry)
    assert "numbers" not in loaded
    assert [(e["number"], e["at"]) for e in loaded["launches"]] == [(3, _ts("2026-11-01T00:00:00Z")), (84, 0.0)]
    assert pc.latest_number_for_job(job, registry) == 84
    assert pc.number_for_launch(job.resolve(), _ts("2026-11-09T00:00:00Z"), registry) == 84  # its one timeless print
    assert pc.mint_launch_number(job.resolve(), at=_ts("2026-11-09T00:00:00Z")) == 85  # never #84 again
    saved = json.loads(registry.read_text())
    assert "numbers" not in saved
    assert sorted(e["number"] for e in saved["launches"]) == [3, 84, 85]
