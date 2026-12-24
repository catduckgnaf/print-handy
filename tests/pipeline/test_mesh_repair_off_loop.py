"""The "Extend underside" and "Flatten (sink)" answers rewrite the model off the chat loop.

The repair, the new source hash and the re-analysis ran on the event loop and froze every chat
for as long as the mesh took. They now run in a worker on a copy that replaces the source only
when all three succeeded, so a Stop or a killed worker leaves the source and JOB.json as they
were. When JOB.json cannot be written, the original source goes back. Thread identity and worker requests are checked here, never timing.
"""
import asyncio
import json
import os
import sys
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.core import heavy_worker, owned_worker, prepared_intake, support_clearance
from print_handy.gcode import artifact as gcode_artifact
from print_handy.intake import worker as intake_worker
from print_handy.intake.support_flow import EXTEND_LABEL, SINK_LABEL
from print_handy.jobs import sources as jobs_sources
from print_handy.jobs import store as jobs_store
from . import test_intake_support_precheck as _precheck
from .test_color_intake import state
from .test_intake_support_precheck import Adapter
from .test_support_clearance_phase2 import box, write_3mf, write_stl

env = _precheck.env  # re-exported pytest fixture

LABELS = {'extend_underside': EXTEND_LABEL, 'sink_model': SINK_LABEL}
repairs = pytest.mark.parametrize('repair', sorted(LABELS))
formats = pytest.mark.parametrize('ext', ['stl', '3mf'])

# A worker that ruins the file it was given, leaves a scratch file beside it, and then dies or waits.
RUIN = '''
import json, os, signal, sys
target = json.loads(sys.stdin.read())['args'][0]
os.truncate(target, 10)
open(target + '.tmp_ext_1.3mf', 'wb').write(b'half')
'''
DIE = RUIN + 'os.kill(os.getpid(), signal.SIGKILL)\n'
WAIT = RUIN + "open(sys.argv[1], 'w').close()\nsignal.pause()\n"


@pytest.fixture
def fresh_namespaces(monkeypatch):
    """The XML prefixes a new process has: a color export in this one registers the 3MF namespace for good."""
    monkeypatch.delitem(ET._namespace_map, 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02', raising=False)


def _model(folder, ext):
    """A 60 x 40 x 5.6 mm slab whose whole underside floats 0.4 mm above the plate."""
    folder.mkdir()
    path, slab = folder / f'ghost.{ext}', box(0, 0, 0.4, 60, 40, 6)
    if ext == 'stl':
        write_stl(path, slab)
    else:
        write_3mf(path, [('Slab', slab, '', None)])
    return path


class Flow:
    """One prepare_link run that answers the Ready menu with ``repair``, then cancels the next menu."""

    def __init__(self, env, monkeypatch, repair, ext):
        self.env, self.repair = env, repair
        self.original = _model(env.tmp / 'original', ext).read_bytes()

        def download(job, chosen, dest):
            path = Path(dest) / f'ghost.{ext}'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.original)
            return path
        monkeypatch.setattr(jobs_sources, 'printables_inventory', lambda url: {
            'site': 'printables', 'slug': 'ghost', 'title': 'Ghost Stand',
            'sources': [{'name': f'ghost.{ext}', 'instance_id': 1}]})
        monkeypatch.setattr(jobs_sources, 'printables_download', download)
        self.adapter = Adapter(self._picks())

    def _picks(self):
        yield 0  # the first filament for the one color
        yield self.adapter.questions[-1]['choices'].index(LABELS[self.repair])
        yield len(self.adapter.questions[-1]['choices']) - 1  # Cancel is always last

    def start(self):
        event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='m1',
                  text='https://www.printables.com/model/1-ghost')
        return prepared_intake.prepare_link(event, self.adapter, state(), self.env.root, timeout=5)

    @property
    def job(self):
        return json.loads(next((self.env.tmp / 'archive').rglob('JOB.json')).read_text())

    @property
    def source(self):
        return Path(self.job['downloaded_file'])

    def notices(self):
        return [m for m in self.adapter.sent if m.startswith(('Extended underside', 'Flattened model'))]

    def assert_untouched(self, before):
        assert self.source.read_bytes() == self.original
        assert self.job == before
        assert self.job['color_decisions']['source_sha256'] == gcode_artifact.file_sha256(self.source)
        assert list(self.source.parent.iterdir()) == [self.source], 'the repair left scratch files behind'


def _spy_worker(monkeypatch, on_request=None):
    """Record each worker request; ``on_request(request)`` may name a script to run in its place."""
    requests, real = [], owned_worker.run

    async def run(argv, payload, **kw):
        request = json.loads(payload)
        requests.append(request)
        script = on_request(request) if on_request else None
        if script:
            argv, kw['warm_argv'] = [sys.executable, '-c', *script], None
        return await real(argv, payload, **kw)
    monkeypatch.setattr(owned_worker, 'run', run)
    return requests


@formats
@repairs
def test_repair_hash_and_analysis_leave_the_loop_thread(env, monkeypatch, repair, ext):
    flow, seen = Flow(env, monkeypatch, repair, ext), []

    def spy(module, name):
        real = getattr(module, name)

        def wrapped(*args, **kwargs):
            seen.append((name, threading.get_ident()))
            return real(*args, **kwargs)
        monkeypatch.setattr(module, name, wrapped)
    spy(support_clearance, repair)
    spy(gcode_artifact, 'file_sha256')
    spy(support_clearance, 'safe_analyze')
    asyncio.run(flow.start())
    first = [name for name, _thread in seen].index(repair)
    steps = seen[first:first + 3]
    assert [name for name, _thread in steps] == [repair, 'file_sha256', 'safe_analyze']
    on_loop = [name for name, thread in steps if thread == threading.get_ident()]
    assert not on_loop, f'{on_loop} ran on the event loop thread'


@formats
@repairs
def test_the_worker_repairs_the_source_exactly_as_a_direct_call_does(env, monkeypatch, fresh_namespaces, repair, ext):
    flow, requests = Flow(env, monkeypatch, repair, ext), _spy_worker(monkeypatch)
    asyncio.run(flow.start())
    steps = [r['func'] for r in requests]
    assert repair in steps, 'the repair never reached a worker'
    at = steps.index(repair)
    assert steps[at:at + 2] == [repair, 'safe_analyze']

    direct = env.tmp / 'original' / f'ghost.{ext}'  # the same bytes under the same name, in another folder
    result = getattr(support_clearance, repair)(direct, **requests[at]['kwargs'])
    assert flow.source.read_bytes() == direct.read_bytes() != flow.original
    report = support_clearance.safe_analyze(direct, **requests[at + 1]['kwargs'])
    assert flow.job['support_clearance'] == report and not support_clearance.risky(report)
    assert flow.job['color_decisions']['source_sha256'] == gcode_artifact.file_sha256(direct)
    assert list(flow.source.parent.iterdir()) == [flow.source]
    said = (f"({result['modified_vertices']} vertices adjusted, added {result['added_volume_mm3']:.0f} mm3)"
            if repair == 'extend_underside' else
            f"by sinking {result['sink_mm']} mm ({result['removed_volume_mm3']:.0f} mm3 ends up below the plate")
    assert len(flow.notices()) == 1 and said in flow.notices()[0]


@formats
@repairs
def test_a_worker_killed_part_way_leaves_the_source_and_job_alone(env, monkeypatch, repair, ext):
    flow, before = Flow(env, monkeypatch, repair, ext), []

    def die(request):
        if request['func'] == repair:
            before.append(flow.job)
            return [DIE]
    _spy_worker(monkeypatch, die)
    result = asyncio.run(flow.start())
    assert before, 'the repair never reached a worker'
    assert result['reason'] == 'source-first intake failed closed'
    assert not flow.notices()
    flow.assert_untouched(before[0])


@formats
@repairs
def test_a_repair_that_raises_part_way_leaves_the_source_and_job_alone(env, monkeypatch, repair, ext):
    flow, before = Flow(env, monkeypatch, repair, ext), []

    def full_disk(path, **kwargs):
        before.append(flow.job)
        os.truncate(path, 10)
        Path(path).with_suffix('.tmp_ext_1.3mf').write_bytes(b'half')
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(support_clearance, repair, full_disk)
    result = asyncio.run(flow.start())
    assert result['reason'] == 'source-first intake failed closed'
    flow.assert_untouched(before[0])


@pytest.mark.parametrize('links', [True, False], ids=['hard-links', 'no-hard-links'])
@formats
@repairs
def test_a_job_write_that_fails_after_the_repair_puts_the_original_source_back(env, monkeypatch, repair, ext, links):
    flow, before = Flow(env, monkeypatch, repair, ext), []
    real = jobs_store.write_job
    if not links:
        def refused(*_args, **_kwargs):
            raise OSError(1, 'Operation not permitted')
        monkeypatch.setattr(os, 'link', refused)

    def full_disk(folder, job):
        if not before and list(Path(folder).rglob('JOB.json')) and flow.source.read_bytes() != flow.original:
            before.append(flow.job)  # the repaired source is in place and this write would record it
            raise OSError(28, 'No space left on device')
        return real(folder, job)
    monkeypatch.setattr(jobs_store, 'write_job', full_disk)
    result = asyncio.run(flow.start())
    assert before, 'the repaired source was never recorded'
    assert result['reason'] == 'source-first intake failed closed'
    assert not env.starts
    flow.assert_untouched(before[0])


@pytest.mark.parametrize('step', ['repair', 'analysis'])
@formats
@repairs
def test_stop_during_the_repair_or_its_analysis_leaves_the_source_and_job_alone(env, monkeypatch, repair, ext, step):
    flow, before = Flow(env, monkeypatch, repair, ext), []
    fifo = env.tmp / 'reached'
    os.mkfifo(fifo)

    def wait(request):
        if request['func'] == repair:
            before.append(flow.job)
        if before and request['func'] == (repair if step == 'repair' else 'safe_analyze'):
            return [WAIT, str(fifo)]
    _spy_worker(monkeypatch, wait)

    async def main():
        reached = asyncio.Event()
        fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        asyncio.get_running_loop().add_reader(fd, reached.set)
        intake, waiting = asyncio.ensure_future(flow.start()), asyncio.ensure_future(reached.wait())
        try:
            await asyncio.wait({intake, waiting}, return_when=asyncio.FIRST_COMPLETED)
            assert reached.is_set(), f'the {step} never reached a worker'
            intake.cancel()
            await asyncio.wait({intake})
        finally:
            asyncio.get_running_loop().remove_reader(fd)
            os.close(fd)
            waiting.cancel()
        assert intake.cancelled() or intake.exception() is None
    asyncio.run(main())
    flow.assert_untouched(before[0])


@formats
@repairs
def test_the_worker_returns_the_same_result_and_errors_as_a_direct_call(tmp_path, fresh_namespaces, repair, ext):
    kwargs = {'gap_mm': 0.4} if repair == 'extend_underside' else {'dz': 0.4}
    func, path = getattr(support_clearance, repair), _model(tmp_path / 'job', ext)
    original = path.read_bytes()
    direct = func(path, **kwargs)
    repaired = path.read_bytes()
    path.write_bytes(original)
    worked = asyncio.run(intake_worker._heavy(func, path, **kwargs))
    assert path.read_bytes() == repaired != original
    assert worked == direct
    assert {k: type(v) for k, v in worked.items()} == {k: type(v) for k, v in direct.items()}

    missing = tmp_path / f'missing.{ext}'
    with pytest.raises(FileNotFoundError) as here:
        func(missing, **kwargs)
    with pytest.raises(FileNotFoundError) as there:
        asyncio.run(intake_worker._heavy(func, missing, **kwargs))
    assert str(there.value) == str(here.value)


def test_the_repairs_are_general_lane_worker_steps():
    for repair in LABELS:
        entry = ('support_clearance', repair)
        assert entry in heavy_worker.ALLOWED and entry in intake_worker._OFFLOAD
        assert entry not in intake_worker._SLICER_STEPS
        assert intake_worker._STEP_LABELS[repair] == 'the underside repair'
