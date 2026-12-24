"""The hashes that bind a slice to its approval, and the split plan's plates, are read off the bot's event loop.

After every slice and before every start the intake hashes the whole sliced file, up to
hundreds of MB, and did it on the loop. The hash decides which bytes a start may print, so
these tests also pin what is bound, in which order, and that nothing slips into the wait.
"""
import asyncio
import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.core import ai_fix, delivery, prepared_intake, support_clearance
from print_handy.gcode import artifact as gcode_artifact
from print_handy.jobs import slice as jobs_slice
from tests.bound_names import setattr_bound

from .test_ai_fix_intake_978 import _ai_on, _coverage_sequence
from .test_color_intake import state
from .test_intake_support_precheck import (Adapter, _coverage_only_report, _warning_slice, env,  # noqa: F401
                                           run_flow)
from .test_low_gap_repairs_postslice import bridge  # noqa: F401
from .test_prepared_intake import _split_env

EVENT = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='m1',
          text='https://www.printables.com/model/1-ghost')


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _on_loop():
    return threading.current_thread() is threading.main_thread()  # asyncio.run runs the loop there


def _receipt(env_):
    return json.loads(next(env_.root.glob('*.json')).read_text())


@pytest.fixture
def hashed(monkeypatch):
    """Every G-code hash as (what, path, on the loop): the receipt's and the start target's."""
    calls = []
    for what, module, name in (('receipt', delivery, 'sha256'), ('target', gcode_artifact, 'file_sha256')):
        real = getattr(module, name)

        def spy(path, what=what, real=real):
            if str(path).endswith('.gcode'):
                calls.append((what, str(path), _on_loop()))
            return real(path)
        monkeypatch.setattr(module, name, spy)
    return calls


def test_slice_and_start_hashes_are_read_off_the_loop_and_bind_the_file(env, hashed):  # noqa: F811
    _adapter, _result, receipt = run_flow(env, [2, 0, 0])  # one color, slot 1, Slice and print now
    gcode, digest = env.starts[0]['gcode'], _sha(env.starts[0]['gcode'])
    assert hashed == [('receipt', gcode, False), ('target', gcode, False)]
    assert receipt['status'] == 'STARTED' and receipt['gcode_sha256'] == {gcode: digest}
    assert env.starts[0]['gcode_sha256'] == receipt['bed_clear_approval']['gcode_sha256'] == digest


def test_every_plate_of_a_split_slice_is_hashed_off_the_loop_in_order(env, hashed, monkeypatch):  # noqa: F811
    event = _split_env(env, monkeypatch, 'hash-split')
    adapter = Adapter([1, 0, 0, 0, 1])  # color, slot, 100% split, Slice and print now, plate 2
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    receipt = _receipt(env)
    first, second = receipt['gcodes']
    assert hashed == [('receipt', first, False), ('receipt', second, False), ('target', second, False)]
    assert list(receipt['gcode_sha256'].items()) == [(first, _sha(first)), (second, _sha(second))]
    assert env.starts[0]['gcode'] == second and env.starts[0]['gcode_sha256'] == _sha(second)


def _reslice_with_supports(env, monkeypatch):  # noqa: F811
    setattr_bound(monkeypatch, jobs_slice, 'slice_job', _warning_slice(env))
    return [2, 0, 2, 0, 0, 0]  # color, slot, slice only, Re-slice with supports, then the start questions


def _reslice_with_ai_fix(env, monkeypatch):  # noqa: F811
    setattr_bound(monkeypatch, jobs_slice, 'slice_job', _warning_slice(env))
    _coverage_sequence(monkeypatch)
    _ai_on(monkeypatch, ai_fix.FixProposal(plans=[{'kind': 'supports', 'enabled': True, 'type': 'tree'}]))
    return [2, 0, 0, 0, 0]  # color, slot, with supports, Fix, Apply


@pytest.mark.parametrize('flow', [_reslice_with_supports, _reslice_with_ai_fix])
def test_a_reslice_is_hashed_again_off_the_loop(env, hashed, monkeypatch, flow):  # noqa: F811
    monkeypatch.setattr(support_clearance, 'safe_analyze', _coverage_only_report)
    if flow is _reslice_with_supports:
        monkeypatch.setattr(support_clearance, 'verify_coverage_by_plate',
                            lambda regions, plates: {'checked': True, 'ok': True, 'unverified': []})
    _adapter, _result, receipt = run_flow(env, flow(env, monkeypatch))
    receipts = [call for call in hashed if call[0] == 'receipt']
    assert len(receipts) == 2 and not any(on_loop for _what, _path, on_loop in receipts), receipts
    (gcode,) = receipt['gcodes']
    assert receipt['gcode_sha256'] == {gcode: _sha(gcode)}


def test_a_repaired_reslice_is_hashed_again_off_the_loop(bridge, hashed):  # noqa: F811
    # Color, with supports, Extend underside at the gate, then Cancel.
    _adapter, _result, receipt = run_flow(bridge, [0, 3, 0, 2])
    receipts = [call for call in hashed if call[0] == 'receipt']
    assert len(receipts) == 2 and not any(on_loop for _what, _path, on_loop in receipts), receipts
    (gcode,) = receipt['gcodes']
    assert receipt['gcode_sha256'] == {gcode: _sha(gcode)} and bridge.starts == []


def _hold(monkeypatch, which):
    """Hold the receipt's or the start target's hash in its thread until ``release`` is set."""
    held = S(reading=threading.Event(), release=threading.Event())
    module, name = {'receipt': (delivery, 'sha256'), 'target': (gcode_artifact, 'file_sha256')}[which]
    real = getattr(module, name)

    def slow(path):
        digest = real(path)
        if str(path).endswith('.gcode') and not _on_loop():
            held.reading.set()
            assert held.release.wait(30), 'the test never released the hash'
        return digest
    monkeypatch.setattr(module, name, slow)
    return held


async def _until_reading(held, task):
    while not held.reading.is_set():
        assert not task.done(), 'the hash was not read in a thread'
        await asyncio.sleep(0.005)


@pytest.mark.parametrize('which', ['receipt', 'target'])
def test_a_cancel_during_the_hash_waits_for_the_read_and_starts_nothing(env, monkeypatch, which):  # noqa: F811
    held = _hold(monkeypatch, which)

    async def main():
        task = asyncio.create_task(
            prepared_intake.prepare_link(EVENT, Adapter([2, 0, 0]), state(), env.root, timeout=1))
        await _until_reading(held, task)
        task.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not task.done(), 'the cancel left the thread reading the file'
        held.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(main())
    receipt = _receipt(env)
    assert env.starts == [] and 'bed_clear_approval' not in receipt and 'retry_target' not in receipt
    if which == 'receipt':
        assert receipt['status'] == 'SLICE_APPROVED' and 'gcode_sha256' not in receipt
    else:
        assert receipt['status'] == 'SLICED'


def _cancellable(adapter):
    """The adapter, taking part in the cancel race: one with ``picks`` skips it, as the simplest fakes do."""
    answers, adapter.__dict__['answers'] = adapter.__dict__.pop('picks'), None

    async def send_clarify(**kw):
        import tools.clarify_gateway as cm
        adapter.questions.append(kw)
        if len(kw['choices']) > 1:  # a lone Stop button is left alone
            cm.resolve_gateway_clarify(kw['clarify_id'], kw['choices'][next(answers)])
        return S(success=True)
    adapter.send_clarify = send_clarify
    return adapter


@pytest.mark.parametrize('which', ['receipt', 'target'])
def test_a_typed_cancel_during_the_hash_starts_nothing(env, monkeypatch, which):  # noqa: F811
    from print_handy.core import running_jobs
    held = _hold(monkeypatch, which)
    adapter = _cancellable(Adapter([2, 0, 0]))

    async def main():
        task = asyncio.create_task(prepared_intake.prepare_link(EVENT, adapter, state(), env.root, timeout=5))
        await _until_reading(held, task)
        assert await running_jobs.handle_owner_text(adapter, EVENT.source, 'cancel') == 'cancel'
        for _ in range(5):
            await asyncio.sleep(0)
        assert not task.done(), 'the cancel left the thread reading the file'
        held.release.set()
        assert (await task)['reason'] == 'cancelled by operator'
    asyncio.run(main())
    receipt = _receipt(env)
    assert env.starts == [] and receipt['status'] == 'CANCELLED' and 'bed_clear_approval' not in receipt


@pytest.mark.parametrize('which', ['receipt', 'target'])
def test_the_same_message_again_during_the_hash_starts_nothing_more(env, monkeypatch, which):  # noqa: F811
    held = _hold(monkeypatch, which)

    async def main():
        task = asyncio.create_task(
            prepared_intake.prepare_link(EVENT, Adapter([2, 0, 0]), state(), env.root, timeout=1))
        await _until_reading(held, task)
        again = await prepared_intake.prepare_link(EVENT, Adapter([]), state(), env.root, timeout=1)
        assert again['reason'] == 'duplicate model-link event' and env.starts == []
        held.release.set()
        await task
    asyncio.run(main())
    assert len(env.starts) == 1 and _receipt(env)['status'] == 'STARTED'


def test_a_file_replaced_after_the_start_hash_is_refused(env, monkeypatch):  # noqa: F811
    real = gcode_artifact.file_sha256
    approved = []

    def replaced_after(path):
        digest = real(path)
        if str(path).endswith('.gcode'):
            approved.append(digest)
            Path(path).write_text('; another file\n')
        return digest
    monkeypatch.setattr(gcode_artifact, 'file_sha256', replaced_after)
    _adapter, _result, receipt = run_flow(env, [2, 0, 0])
    assert [target['gcode_sha256'] for target in env.starts] == approved[:1]
    assert receipt['status'] == 'START_REFUSED' and receipt['started'] is False


@pytest.fixture
def plans(tmp_path, monkeypatch):
    from print_handy.runtime import print_records
    folder = tmp_path / 'Plans'
    monkeypatch.setattr(print_records, 'PLANS_DIR', folder)
    return folder


def _spy_estimates(monkeypatch, during=None):
    """Whether each reading of the plates' estimates ran on the loop. The breakdown reads them first and the
    split plan second; ``during`` runs inside that second one when it is in a thread."""
    summary = prepared_intake.print_summary
    real, calls = summary.plate_estimates, []

    def spy(job):
        calls.append(_on_loop())
        if during is not None and len(calls) == 2 and not calls[-1]:
            during()
        return real(job)
    monkeypatch.setattr(summary, 'plate_estimates', spy)
    return calls


def test_the_split_plan_reads_its_plates_off_the_loop_and_stays_the_same(env, plans, monkeypatch):  # noqa: F811
    event = _split_env(env, monkeypatch, 'plan-split')
    calls = _spy_estimates(monkeypatch)
    adapter = Adapter([1, 0, 0, 0, 1])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert calls[:2] == [False, False], 'the split plan read its plates on the loop'
    (written,) = plans.glob('*.json')
    plan = json.loads(written.read_text())
    assert [part['plate_estimate_seconds'] for part in plan['parts']] == [3600, 7200]
    receipt = _receipt(env)
    job_json = Path(receipt['job_json'])
    assert json.loads(job_json.read_text())['multipart_plan'] == plan
    # The plan with the estimates handed over is the plan write_split_plan reads for itself.
    job = json.loads(job_json.read_text())
    again = prepared_intake.write_split_plan(
        job_json, job, {'parts': job['color_manifest']['parts']}, receipt['gcodes'], plan['plan_id'],
        plans_dir=plans / 'again', scope=plan.get('request_scope'))
    assert again == plan
    assert len(env.starts) == 1 and receipt['status'] == 'STARTED'


@pytest.mark.parametrize('how', ['typed cancel', 'task cancel'])
def test_a_cancel_while_the_split_plan_reads_its_plates_leaves_no_plan(env, plans, monkeypatch, how):  # noqa: F811
    from print_handy.core import running_jobs
    event = _split_env(env, monkeypatch, 'plan-cancel')
    held = S(reading=threading.Event(), release=threading.Event())

    def during():
        held.reading.set()
        assert held.release.wait(30), 'the test never released the read'
    _spy_estimates(monkeypatch, during)
    adapter = _cancellable(Adapter([1, 0, 0, 0, 1]))

    async def main():
        task = asyncio.create_task(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=5))
        while not held.reading.is_set():
            assert not task.done(), 'the split plan did not read its plates in a thread'
            await asyncio.sleep(0.005)
        if how == 'typed cancel':
            assert await running_jobs.handle_owner_text(adapter, event.source, 'cancel') == 'cancel'
        else:
            task.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        # A typed cancel waits for the read; a cancelled task may leave it to finish, as it only reads.
        assert how != 'typed cancel' or not task.done(), 'the cancel left the thread reading the plates'
        held.release.set()
        if how == 'typed cancel':
            assert (await task)['reason'] == 'cancelled by operator'
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
    asyncio.run(main())
    receipt = _receipt(env)
    assert env.starts == [] and not list(plans.glob('*.json')) and 'split_plan' not in receipt
    assert 'multipart_plan' not in json.loads(Path(receipt['job_json']).read_text())
    assert receipt['status'] == ('CANCELLED' if how == 'typed cancel' else 'SLICED')
