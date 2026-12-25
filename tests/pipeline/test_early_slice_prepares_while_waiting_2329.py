"""An early first slice prepares its input while the bed fit check still holds the slicer (#2329).

The worker processes are fakes that use the real slicer_gate. No slicer and no printer is used.
"""
import asyncio
import io
import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.core import heavy_worker, orca_adapter, owned_worker, preview_parallel, slicer_gate
from print_handy.core.background_slice import BackgroundSlice
from print_handy.intake import worker as intake_worker
from print_handy.jobs import common as jobs_common
from print_handy.jobs import slice as jobs_slice
from tests.bound_names import setattr_bound
from tests.pipeline.test_orca_adapter import _allow_post
from tests.pipeline.test_preview_geometry_reuse_2166 import _decisions, _members, _painted_3mf, _state

posix_only = pytest.mark.skipif(os.name == "nt", reason="worker process groups are POSIX")

FAKE = r"""
import json, os, sys
from pathlib import Path
sys.path.insert(0, os.environ['FAKE_ROOT'])
from print_handy.core import slicer_gate
request = json.loads(sys.stdin.read())
gate = request.get('slicer_gate')
def note(what):
    with open(os.path.join(os.environ['FAKE_DIR'], 'log'), 'a') as f:
        f.write(f"{what} {'early' if gate else 'normal'} {os.getpid()}\n")
if gate:
    slicer_gate.use(gate)
note('prepared')
if gate and os.environ.get('FAKE_FAIL'):
    sys.exit(3)
slicer_gate.wait()
note('slicer')
job_path = Path(request['args'][0])
gcode = job_path.parent / 'sliced' / 'plate_1.gcode'
gcode.parent.mkdir(parents=True, exist_ok=True)
gcode.write_text('; estimated printing time (normal mode) = 1m 0s\nG1 X1\n')
job = json.loads(job_path.read_text())
job['gcode'] = str(gcode)
job_path.write_text(json.dumps(job))
sys.stdout.write('\n' + json.dumps({'ok': True, 'path': False, 'result': [str(gcode)]}))
"""


class Box:
    def __init__(self, tmp_path):
        self.dir = tmp_path / "box"
        self.dir.mkdir()
        self.folder = tmp_path / "archive" / "intake"
        self.folder.mkdir(parents=True)
        self.job_path = self.folder / "JOB.json"
        self.job_path.write_text(json.dumps({"copies": 1}))

    def log(self):
        path = self.dir / "log"
        return [tuple(line.split()) for line in path.read_text().splitlines()] if path.exists() else []

    def seen(self):
        return [(what, kind) for what, kind, _pid in self.log()]

    async def wait_for(self, what, kind):
        for _ in range(800):
            if (what, kind) in self.seen():
                return
            await asyncio.sleep(0.025)
        raise AssertionError(f"no {kind} worker reached {what}: {self.seen()}")


@pytest.fixture
def box(tmp_path, monkeypatch):
    b = Box(tmp_path)
    script = tmp_path / "fake-worker"
    script.write_text(f"#!{sys.executable}\n" + FAKE)
    script.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(script))
    monkeypatch.setenv("FAKE_DIR", str(b.dir))
    monkeypatch.setenv("FAKE_ROOT", str(settings.ROOT))
    monkeypatch.setattr(preview_parallel, "slicer_slots", lambda: 1)
    monkeypatch.setattr(preview_parallel, "host_has_room", lambda *a, **k: True)
    yield b
    for _what, _kind, pid in b.log():
        try:
            os.kill(int(pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.fixture
def gate_state():
    yield
    slicer_gate.use(None)


def _alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return False


async def _slice(job_path, _work, _runner):
    return await intake_worker._heavy(jobs_slice.slice_job, str(job_path))


async def _early(job_path):
    token = intake_worker.SPECULATIVE_SLICE.set(True)
    try:
        return await _slice(job_path, None, None)
    finally:
        intake_worker.SPECULATIVE_SLICE.reset(token)


def _run(coro):
    return asyncio.run(asyncio.wait_for(coro, 60))


@posix_only
def test_the_early_slice_prepares_beside_the_fit_check_and_slices_after_it(box):
    async def run():
        async with owned_worker.SLICER.slot():  # the fit check
            task = asyncio.ensure_future(_early(box.job_path))
            await box.wait_for("prepared", "early")
            await asyncio.sleep(0.3)
            assert box.seen() == [("prepared", "early")]  # no slicer while the fit check has the lane
        result = await task
        async with owned_worker.SLICER.slot(limit_s=5):  # the lane is free again
            pass
        return result

    result = _run(run())
    assert box.seen() == [("prepared", "early"), ("slicer", "early")]
    assert Path(result[0]).is_file()
    assert not (box.folder / "SLICER_TURN").exists() and not (box.folder / "WORKER.json").exists()


@posix_only
def test_a_stop_while_waiting_ends_the_worker_and_leaves_nothing(box):
    async def run():
        async with owned_worker.SLICER.slot():
            task = asyncio.ensure_future(_early(box.job_path))
            await box.wait_for("prepared", "early")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not _alive(int(box.log()[0][2]))
        async with owned_worker.SLICER.slot(limit_s=5):
            pass
        assert not owned_worker._LIVE

    _run(run())
    assert box.seen() == [("prepared", "early")]
    assert sorted(p.name for p in box.folder.iterdir()) == ["JOB.json"]


@posix_only
def test_an_early_slice_for_other_answers_is_dropped(box):
    async def run():
        runner = BackgroundSlice()
        async with owned_worker.SLICER.slot():
            await runner.start_speculative(box.job_path, {"copies": 1}, "guessed answers", _slice)
            await box.wait_for("prepared", "early")
            pid = int(box.log()[0][2])
            await runner.start(box.job_path, "real answers", _slice)
            assert not _alive(pid)
            assert not (box.folder / "speculative_first").exists()
        await runner.settle()
        return runner

    runner = _run(run())
    assert box.seen() == [("prepared", "early"), ("prepared", "normal"), ("slicer", "normal")]
    assert runner.error is None
    assert Path(runner.result[0]) == box.folder / "sliced" / "plate_1.gcode"


@posix_only
def test_an_early_worker_that_dies_falls_back_to_the_normal_slice(box, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "1")

    async def run():
        runner = BackgroundSlice()
        async with owned_worker.SLICER.slot():
            await runner.start_speculative(box.job_path, {"copies": 1}, "answers", _slice)
            await box.wait_for("prepared", "early")
            await runner.start(box.job_path, "answers", _slice)
        await runner.settle()
        return runner

    runner = _run(run())
    assert box.seen() == [("prepared", "early"), ("prepared", "normal"), ("slicer", "normal")]
    assert runner.error is None
    assert Path(runner.result[0]).is_file()
    assert not (box.folder / "speculative_first").exists()


@posix_only
def test_a_full_queue_refuses_the_early_slice_before_a_process_starts(box, monkeypatch):
    monkeypatch.setattr(owned_worker.SLICER, "waiting", 0)

    async def run():
        async with owned_worker.SLICER.slot():
            with pytest.raises(owned_worker.WorkerBusy):
                await _early(box.job_path)

    _run(run())
    assert box.seen() == []


@posix_only
def test_a_small_host_still_waits_for_the_lane_first(box, monkeypatch):
    monkeypatch.setattr(preview_parallel, "host_has_room", lambda *a, **k: False)

    async def run():
        async with owned_worker.SLICER.slot():
            task = asyncio.ensure_future(_early(box.job_path))
            await asyncio.sleep(0.5)
            assert box.seen() == []
        await task

    _run(run())
    assert box.seen() == [("prepared", "normal"), ("slicer", "normal")]


def test_early_start_needs_one_taken_slot_and_no_other_early_worker(monkeypatch):
    monkeypatch.setattr(preview_parallel, "host_has_room", lambda *a, **k: True)

    async def run():
        one, two = owned_worker.Lane("one", 1, 4), owned_worker.Lane("two", 2, 4)
        assert not owned_worker.may_start_early(one)  # free: the slice simply starts
        async with one.slot(), two.slot(), two.slot():
            assert owned_worker.may_start_early(one)
            assert not owned_worker.may_start_early(two)  # two steps already run
            waiting = asyncio.ensure_future(one.slot().__aenter__())
            await asyncio.sleep(0)
            assert not owned_worker.may_start_early(one)  # a normal request is next
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            owned_worker._EARLY[asyncio.get_running_loop()] = True
            assert not owned_worker.may_start_early(one)

    asyncio.run(run())


def test_the_worker_takes_the_gate_from_its_request(tmp_path, monkeypatch, gate_state):
    source = Path(__file__).parents[1] / "corpus/cases/single-part/model.3mf"
    seen = []
    monkeypatch.setattr(slicer_gate, "use", seen.append)
    for extra in ({}, {"slicer_gate": str(tmp_path / "turn")}):
        request = {"module": "source_colors", "func": "inventory", "args": [str(source)], **extra}
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
        monkeypatch.setattr(sys, "stdout", io.StringIO())
        heavy_worker.main([])
    assert seen == [str(tmp_path / "turn")]


def test_a_worker_whose_parent_is_gone_does_not_wait_for_ever(tmp_path, monkeypatch, gate_state):
    slicer_gate.use(tmp_path / "turn")
    monkeypatch.setattr(slicer_gate, "_parent", -1)
    with pytest.raises(RuntimeError, match="never got its turn"):
        slicer_gate.wait()


class _SlicerCalled(Exception):
    """Raised by the stand-in slicer once it has read its input."""


def test_the_slicer_gets_the_same_input_with_and_without_the_wait(tmp_path, monkeypatch, gate_state):
    setattr_bound(monkeypatch, jobs_common, "ARCHIVE", tmp_path / "archive")
    _allow_post(monkeypatch)
    inputs, pauses = [], []

    def slicer(command, **kwargs):
        folder = str(kwargs["cwd"])
        files = {}
        for name in sorted(p for arg in command for p in str(arg).split(";") if p.startswith(folder)):
            path = Path(name)
            if path.is_file():
                files[path.name] = _members(path) if path.suffix == ".3mf" else path.read_bytes()
        inputs.append(([str(arg).replace(folder, "JOB") for arg in command], files))
        raise _SlicerCalled

    monkeypatch.setattr(orca_adapter.subprocess, "run", slicer)
    state = _state()

    model = _painted_3mf(tmp_path / "model.3mf")

    def slice_once(name):
        folder = tmp_path / "archive" / name
        source = folder / "source" / "model.3mf"
        source.parent.mkdir(parents=True)
        source.write_bytes(model.read_bytes())
        (folder / "JOB.json").write_text(json.dumps({"site": "printables"}))
        with pytest.raises(_SlicerCalled):
            orca_adapter.slice_model(source, folder / "sliced", state,
                                     color_decisions=_decisions(orca_adapter.digest(source), state))

    slice_once("plain")
    turn = tmp_path / "turn"

    def pause():
        assert len(inputs) == 1, "the slicer started before its turn"
        assert (tmp_path / "archive" / "early" / "sliced" / "geometry.3mf").is_file()  # already prepared
        pauses.append(time.monotonic())
        turn.touch()

    monkeypatch.setattr(slicer_gate, "_pause", pause)
    slicer_gate.use(turn)
    slice_once("early")
    assert len(pauses) == 1 and slicer_gate.waited_s() > 0
    assert "geometry.3mf" in inputs[0][1] and len(inputs[0][1]) > 2
    assert inputs[1] == inputs[0]
