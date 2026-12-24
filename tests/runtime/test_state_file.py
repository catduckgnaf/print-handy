"""#1585: one shared state-file helper, corrupt quarantine, locked claims,
and the alert store under two processes."""
import logging
import multiprocessing as mp
import os
import threading
import time
import types
from pathlib import Path

import pytest

from print_handy.runtime import moonraker_discord_announcements as announcer
from print_handy.runtime import moonraker_event_listener as listener
from print_handy.runtime import print_alert_buttons as pab
from print_handy.runtime import state_file


# -- write_atomic / read_object ------------------------------------------------


def test_write_atomic_fsyncs_and_round_trips(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "state.json"
    fsynced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (fsynced.append(fd), real_fsync(fd)))
    state_file.write_atomic(target, {"b": 1, "a": [1, 2]})
    assert fsynced, "the staged file must be fsynced before the rename"
    assert state_file.read_object(target) == {"b": 1, "a": [1, 2]}
    assert [p.name for p in target.parent.iterdir()] == ["state.json"]  # no temp left


def test_read_object_missing_file_is_empty_and_silent(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="print_handy.runtime.state_file"):
        assert state_file.read_object(tmp_path / "nope.json") == {}
    assert caplog.records == []
    assert list(tmp_path.iterdir()) == []


def test_corrupt_state_file_is_quarantined_and_warned_once(tmp_path, caplog):
    target = tmp_path / "claims.json"
    target.write_text("{not json")
    with caplog.at_level(logging.WARNING, logger="print_handy.runtime.state_file"):
        assert listener.read_json_object(target) == {}
        assert not target.exists()
        assert (tmp_path / "claims.json.corrupt").read_text() == "{not json"
        # A second corruption of the same path is quarantined too, but
        # the warning fires only once per path.
        target.write_text("[1, 2]")
        assert listener.read_json_object(target) == {}
        assert (tmp_path / "claims.json.corrupt").read_text() == "[1, 2]"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_announcer_corrupt_state_is_quarantined(tmp_path, monkeypatch):
    state = tmp_path / "announcements.json"
    monkeypatch.setattr(announcer, "STATE_PATH", state)
    state.write_text("{broken")
    assert announcer.load_state() == {}
    assert not state.exists()
    assert (tmp_path / "announcements.json.corrupt").read_text() == "{broken"
    announcer.save_state({"job_key": "a.gcode"})
    assert announcer.load_state() == {"job_key": "a.gcode"}


def test_alert_store_corrupt_state_is_quarantined(tmp_path, monkeypatch):
    store = tmp_path / "alerts.json"
    monkeypatch.setattr(pab, "STATE", store)
    store.write_text("not json at all")
    assert pab._load() == {}
    assert (tmp_path / "alerts.json.corrupt").read_text() == "not json at all"
    aid = pab.record("paused", "a.gcode")
    assert pab.take(aid)["filename"] == "a.gcode"


# -- locked --------------------------------------------------------------------


def test_locked_raises_on_timeout_when_asked(tmp_path):
    target = tmp_path / "registry.json"
    lock = Path(str(target) + ".lock")
    lock.write_text("")  # another holder, fresh (not stale)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        with state_file.locked(target, wait_s=0.2, stale_s=60.0, raise_on_timeout=True):
            pass
    assert time.monotonic() - started < 5
    lock.unlink()


def test_locked_is_reentrant_per_thread(tmp_path):
    target = tmp_path / "registry.json"
    with state_file.locked(target):
        with state_file.locked(target):
            pass
    assert not Path(str(target) + ".lock").exists()


class _WatchedLock:
    """The real per-path thread lock; notes each wait and can charge it to a fake clock."""

    def __init__(self, on_wait):
        self.real, self.on_wait = threading.RLock(), on_wait

    def acquire(self, timeout=-1):
        self.on_wait(timeout)
        return self.real.acquire(timeout=timeout)

    def release(self):
        self.real.release()


def _watch(monkeypatch, target, on_wait):
    lock = _WatchedLock(on_wait)
    monkeypatch.setitem(state_file._thread_locks, state_file.locked(target).key, lock)
    return lock


def _fake_clock(monkeypatch):
    clock = types.SimpleNamespace(now=100.0)

    def sleep(seconds):
        clock.now += seconds
    monkeypatch.setattr(state_file, "time", types.SimpleNamespace(
        monotonic=lambda: clock.now, time=time.time, sleep=sleep))
    return clock


def _free_for_another_thread(lock):
    got = []

    def attempt():
        got.append(lock.acquire(timeout=0))
        if got[0]:
            lock.release()
    thread = threading.Thread(target=attempt)
    thread.start()
    thread.join()
    return got[0]


def test_a_limited_wait_covers_the_thread_lock_and_the_lock_file_together(tmp_path, monkeypatch):
    target = tmp_path / "registry.json"
    Path(str(target) + ".lock").write_text("")  # another process holds it, fresh
    clock = _fake_clock(monkeypatch)

    def six_seconds_behind_another_thread(_timeout):
        clock.now += 6.0
    lock = _watch(monkeypatch, target, six_seconds_behind_another_thread)
    with pytest.raises(TimeoutError, match="state file is locked"):
        with state_file.locked(target, wait_s=10.0, stale_s=60.0, limit_thread_wait=True):
            pytest.fail("entered without the lock file")
    assert clock.now - 100.0 == pytest.approx(10.0, abs=0.05)  # not 6 + 10
    assert not state_file._held_counts()
    assert _free_for_another_thread(lock)
    assert Path(str(target) + ".lock").exists()  # the other process's lock is left alone


def test_a_limited_wait_that_wins_the_thread_lock_late_still_tries_the_file_once(tmp_path, monkeypatch):
    target = tmp_path / "registry.json"
    clock = _fake_clock(monkeypatch)

    def the_whole_limit(_timeout):
        clock.now += 10.0
    _watch(monkeypatch, target, the_whole_limit)
    with state_file.locked(target, wait_s=10.0, limit_thread_wait=True):
        assert Path(str(target) + ".lock").exists()
    assert not Path(str(target) + ".lock").exists()


def test_a_limited_wait_ends_while_another_thread_still_holds_the_lock(tmp_path):
    target = tmp_path / "registry.json"
    ended, seen = threading.Event(), []

    def read():
        try:
            with state_file.locked(target, wait_s=0.05, limit_thread_wait=True):
                seen.append("entered")
        except TimeoutError as exc:
            seen.append(str(exc))
        seen.append(dict(state_file._held_counts()))
        ended.set()
    with state_file.locked(target):
        with state_file.locked(target, wait_s=0.0, limit_thread_wait=True):  # re-entrant: nothing to wait for
            thread = threading.Thread(target=read)
            thread.start()
            in_time = ended.wait(20)
        assert Path(str(target) + ".lock").exists()  # the refused reader did not take the holder's lock away
    thread.join()
    assert in_time
    assert seen == [f"state file is locked: {target}.lock", {}]
    assert _free_for_another_thread(state_file._thread_locks[state_file.locked(target).key])


@pytest.mark.parametrize("limit", [False, True])
def test_a_stop_during_the_file_wait_leaves_no_lock_behind(tmp_path, monkeypatch, limit):
    target = tmp_path / "registry.json"
    Path(str(target) + ".lock").write_text("")

    def stop(_seconds):
        raise KeyboardInterrupt
    monkeypatch.setattr(state_file, "time", types.SimpleNamespace(
        monotonic=time.monotonic, time=time.time, sleep=stop))
    lock = _watch(monkeypatch, target, lambda _timeout: None)
    with pytest.raises(KeyboardInterrupt):
        with state_file.locked(target, limit_thread_wait=limit):
            pytest.fail("entered without the lock file")
    assert not state_file._held_counts()
    assert _free_for_another_thread(lock)


@pytest.mark.parametrize("raises", [False, True])
def test_other_callers_wait_for_another_thread_without_a_limit(tmp_path, monkeypatch, raises):
    """A refused write can lose data, and an unlocked one must still hold the thread lock."""
    target = tmp_path / "registry.json"
    waits = []
    _watch(monkeypatch, target, waits.append)
    with state_file.locked(target, wait_s=0.01, raise_on_timeout=raises):
        pass
    assert waits == [-1]


@pytest.mark.parametrize("limit", [False, True])
def test_a_free_lock_reads_the_clock_once(tmp_path, monkeypatch, limit):
    """Tests of other modules hand out a counted list of clock readings while a lock is taken."""
    reads = []
    monkeypatch.setattr(state_file, "time", types.SimpleNamespace(
        monotonic=lambda: reads.append(1) or 100.0, time=time.time, sleep=time.sleep))
    with state_file.locked(tmp_path / "registry.json", limit_thread_wait=limit):
        pass
    assert len(reads) == 1


# -- _claim_notification under two processes ------------------------------------


def _claim_child(path, barrier, queue):
    barrier.wait(timeout=30)
    queue.put(listener._claim_notification("job:7", "started", path))


def test_claim_notification_two_processes_claim_once(tmp_path):
    target = tmp_path / "claims.json"
    ctx = mp.get_context("fork")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    procs = [ctx.Process(target=_claim_child, args=(str(target), barrier, queue))
             for _ in range(2)]
    for proc in procs:
        proc.start()
    results = sorted(queue.get(timeout=30) for _ in procs)
    for proc in procs:
        proc.join(timeout=30)
        assert proc.exitcode == 0
    assert results == [False, True]  # exactly one process claimed the notice
    assert listener._claim_notification("job:7", "started", target) is False


def test_claim_notification_lock_timeout_fails_closed(tmp_path, monkeypatch):
    target = tmp_path / "claims.json"
    lock = Path(str(target) + ".lock")
    lock.write_text("")  # another process holds the claim lock, fresh
    real_locked = state_file.locked

    def quick_locked(path, **kwargs):
        kwargs.setdefault("wait_s", 0.2)
        kwargs.setdefault("stale_s", 60.0)
        return real_locked(path, **kwargs)

    monkeypatch.setattr(state_file, "locked", quick_locked)
    # The claim must not proceed unlocked: it reports not-claimed and
    # records nothing, so no duplicate notice can come from this path.
    assert listener._claim_notification("job:9", "started", target) is False
    assert not target.exists()
    lock.unlink()
    assert listener._claim_notification("job:9", "started", target) is True
    assert listener._claim_notification("job:9", "started", target) is False


# -- the alert store under two processes -----------------------------------------


def _record_child(store, count, queue):
    pab.STATE = Path(store)
    aids = [pab.record("paused", f"file-{i}.gcode") for i in range(count)]
    queue.put(aids)


def _take_child(store, done_flag, queue):
    pab.STATE = Path(store)
    taken = {}
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        rows = pab._load()
        aids = [aid for aid, row in rows.items() if isinstance(row, dict) and "kind" in row]
        progressed = False
        for aid in aids:
            row = pab.take(aid)
            if row is not None:
                taken[aid] = row["filename"]
                progressed = True
        if Path(done_flag).exists() and not aids:
            break
        if not progressed:
            time.sleep(0.01)
    queue.put(taken)


def test_alert_store_two_processes_no_row_lost_or_resurrected(tmp_path, monkeypatch):
    store = tmp_path / "alerts.json"
    monkeypatch.setattr(pab, "STATE", store)
    done_flag = tmp_path / "recording-done"
    count = 25
    ctx = mp.get_context("fork")
    queue = ctx.Queue()
    recorder = ctx.Process(target=_record_child, args=(str(store), count, queue))
    taker = ctx.Process(target=_take_child, args=(str(store), str(done_flag), queue))
    taker.start()
    recorder.start()
    recorder.join(timeout=60)
    assert recorder.exitcode == 0
    done_flag.write_text("done")
    taker.join(timeout=60)
    assert taker.exitcode == 0
    results = [queue.get(timeout=10), queue.get(timeout=10)]
    recorded = next(r for r in results if isinstance(r, list))
    taken = next(r for r in results if isinstance(r, dict))
    assert len(recorded) == count and len(set(recorded)) == count
    # Every recorded row was taken exactly once: none lost (a row the
    # recorder wrote that the taker's older snapshot overwrote) and none
    # resurrected (a taken row coming back for a second take).
    assert set(taken) == set(recorded)
    assert pab._load() == {}
    for aid in recorded:
        assert pab.take(aid) is None
