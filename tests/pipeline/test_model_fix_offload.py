"""A model fix is built in the heavy worker, not in a thread of the bot.

In a thread the whole-file XML parses and numpy sorts held the interpreter lock, so the
chat stood still for up to 1.4 s. What is pinned: every flow sends the build to the worker,
the answer is the one a direct call gives, a refusal stays a plain refusal, and a Stop or a
dead worker leaves no staging folder and does not touch the source or the job.
"""
import asyncio
import json
import logging
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from print_handy.bot import edit_chat
from print_handy.core import ai_fix, heavy_worker, owned_worker, prepared_intake
from print_handy.core.threemf_canonical import CORE_NS, default_core_namespace
from print_handy.intake import worker as intake_worker
from tests.handler_namespace import plugin
from tests.test_ai_fix_chat_978 import _event, _open_cube, fix_env  # noqa: F401
from .test_intake_support_precheck import env, run_flow  # noqa: F401
from .test_low_gap_repairs_postslice import bridge, bridge_file  # noqa: F401
from .test_support_clearance_phase2 import box, write_3mf

STEP = 'fixed_copy_step'


@pytest.fixture
def requests(monkeypatch):
    """Every build request sent to the worker; the real worker still answers it."""
    seen, real = [], owned_worker.run

    async def run(argv, payload, **kwargs):
        request = json.loads(payload)
        if request['func'] == STEP:
            seen.append((request, kwargs['lane'], kwargs['label']))
        return await real(argv, payload, **kwargs)
    monkeypatch.setattr(owned_worker, 'run', run)
    return seen


def _leftovers(folder):
    return [p.name for p in Path(folder).glob(ai_fix.STAGING_PREFIX + '*')]


def test_no_flow_builds_a_fix_in_this_process():
    assert ('ai_fix', STEP) in heavy_worker.ALLOWED and ('ai_fix', STEP) in intake_worker._OFFLOAD
    for module in (edit_chat, prepared_intake):
        source = Path(module.__file__).read_text(encoding='utf-8')
        assert 'ai_fix.build_fixed_copy' not in source, module.__name__


def test_the_chat_fix_and_its_rebuild_go_to_the_worker(fix_env, requests):  # noqa: F811
    fix_env.answers = [ai_fix.APPLY_KEEP_OPENINGS_LABEL]
    asyncio.run(plugin.edit_dispatch(_event('fix this'), fix_env.gateway))
    assert [r['kwargs'].get('fill_openings', True) for r, _lane, _label in requests] == [True, False]
    for request, lane, label in requests:
        assert request['args'] == [str(fix_env.folder / 'model.stl'), None, True, str(fix_env.folder)]
        assert lane is owned_worker.GENERAL and label == 'the model fix'


def test_the_intake_low_gap_repair_goes_to_the_worker(bridge, requests):  # noqa: F811
    _adapter, _result, receipt = run_flow(bridge, [0, 3, 0, 2])
    assert [(r['args'][1]['kind'], r['kwargs']['stem']) for r, _lane, _label in requests] == [
        ('extend', 'gap-repair')]
    folder = Path(receipt['job_json']).parent
    assert not _leftovers(folder) and list(folder.glob('*.gap-repair-*'))


def _content(path):
    """A model's bytes, its 3MF parts as the slicer gets them.

    A painted export registers the core namespace for its whole process. ElementTree writes no
    prefix after that, so this process and a fresh worker may spell the same tags differently.
    """
    if path.suffix != '.3mf':
        return path.read_bytes()
    with zipfile.ZipFile(path) as archive:
        return [(name, default_core_namespace(archive.read(name))) for name in archive.namelist()]


@pytest.mark.parametrize('exported', [False, True], ids=['fresh', 'after-export'])
@pytest.mark.parametrize('kind,fields,options', [
    ('3mf', {'geometry': {'kind': 'sink', 'mm': 0.4}}, {'measured_gap_mm': 0.562}),
    ('3mf', {'geometry': {'kind': 'extend', 'mm': 0.562}}, {'stem': 'gap-repair'}),
    ('box', {'geometry': {'kind': 'split', 'axis': 'x', 'at_mm': 5.0}}, {}),
    ('3mf', {'geometry': {'kind': 'offset', 'mm': 0.1}}, {}),
    ('stl', {'geometry': {'kind': 'sink', 'mm': 0.4}, 'mesh_repair': True}, {}),
])
def test_the_worker_answers_what_a_direct_build_does(tmp_path, monkeypatch, exported, kind, fields, options):
    if exported:  # a painted export ran in this process before
        monkeypatch.setattr(ET, '_namespace_map', {**ET._namespace_map, CORE_NS: ''})
    else:
        monkeypatch.setattr(ET, '_namespace_map', {k: v for k, v in ET._namespace_map.items() if k != CORE_NS})
    if kind == 'stl':
        src = _open_cube(tmp_path / 'model.stl')
    elif kind == 'box':  # a cut needs one closed solid
        src = write_3mf(tmp_path / 'box.3mf', [('Body', box(0, 0, 0, 10, 10, 10), '', None)])
    else:
        src = bridge_file(tmp_path)
    before = Path(src).read_bytes()
    proposal = ai_fix.FixProposal(**fields)
    here, there = (tmp_path / side / (ai_fix.STAGING_PREFIX + 'same') for side in ('here', 'there'))
    here.mkdir(parents=True)
    there.mkdir(parents=True)
    direct, report = ai_fix.build_fixed_copy(src, proposal, here.parent, staging=here, **options)
    monkeypatch.setattr(ai_fix, 'new_staging', lambda dest_dir: there)
    fixed, answer = asyncio.run(intake_worker.build_fixed_copy(src, proposal, there.parent, **options))
    assert fixed == there / direct.name and isinstance(fixed, Path)
    assert _content(fixed) == _content(direct)
    assert repr(answer).replace(str(there), str(here)) == repr(report)
    assert Path(src).read_bytes() == before


def test_a_refusal_keeps_its_type_and_words_and_is_not_logged_as_a_crash(tmp_path, requests, caplog):
    src = _open_cube(tmp_path / 'model.stl')
    proposal = ai_fix.FixProposal(mesh_repair=True)
    with pytest.raises(ai_fix.FixError) as direct:
        ai_fix.build_fixed_copy(src, proposal, tmp_path, fill_openings=False)
    with caplog.at_level(logging.INFO), pytest.raises(ai_fix.FixError) as sent:
        asyncio.run(intake_worker.build_fixed_copy(src, proposal, tmp_path, fill_openings=False))
    assert len(requests) == 1
    assert type(sent.value) is type(direct.value) and str(sent.value) == str(direct.value)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not _leftovers(tmp_path)


def test_a_stop_during_the_build_leaves_the_job_as_it_was(fix_env, monkeypatch):  # noqa: F811
    model = fix_env.folder / 'model.stl'

    async def scenario():
        started = asyncio.Event()
        seen = {}

        async def run(argv, payload, **kwargs):  # a worker stopped with half a file written
            staging = Path(json.loads(payload)['kwargs']['staging'])
            (staging / 'half.stl').write_bytes(b'half')
            seen.update(model=model.read_bytes(), job=fix_env.job_path.read_bytes())
            started.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(owned_worker, 'run', run)
        flow = asyncio.ensure_future(plugin.edit_dispatch(_event('fix this'), fix_env.gateway))
        entered = asyncio.ensure_future(started.wait())
        await asyncio.wait({flow, entered}, return_when=asyncio.FIRST_COMPLETED)
        entered.cancel()
        assert started.is_set(), 'the fix was built without the worker'
        assert _leftovers(fix_env.folder)
        flow.cancel()
        with pytest.raises(asyncio.CancelledError):
            await flow
        return seen
    seen = asyncio.run(scenario())
    assert not _leftovers(fix_env.folder)
    assert model.read_bytes() == seen['model'] and fix_env.job_path.read_bytes() == seen['job']
    assert fix_env.confirms == [] and fix_env.reentered == []


def test_a_worker_that_dies_changes_nothing_and_leaves_no_folder(fix_env, monkeypatch):  # noqa: F811
    async def run(argv, payload, **kwargs):
        (Path(json.loads(payload)['kwargs']['staging']) / 'half.stl').write_bytes(b'half')
        return b'', b'Killed'
    monkeypatch.setattr(owned_worker, 'run', run)
    result = asyncio.run(plugin.edit_dispatch(_event('fix this'), fix_env.gateway))
    assert result['reason'] == 'repair could not be built'
    assert fix_env.adapter.sent[-1] == 'That fix could not be built, so nothing was changed.'
    assert not _leftovers(fix_env.folder) and fix_env.confirms == []
