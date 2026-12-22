"""#2230 (from #2209, #2191): a refused start offers a real Retry on Telegram, Matrix and the Web UI.

Discord draws a receipt-bound Retry button on its start prompt. The other platforms ask Retry
as an intake question under the refusal post; choosing it claims the receipt and re-runs the
same start (print_next.start, every guard). These run the real prepare_link flow with a source
from each platform; tests/bot/test_chat_retry_transports_2230.py drives the same question
through each platform's own press entry point.
"""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from threading import Event
from types import SimpleNamespace as S

import pytest

from print_handy.core import intake_retry, prepared_intake, spoolman_client
from .helpers import external  # noqa: E402
from .test_color_intake import state  # noqa: E402
from . import test_prepared_intake as _intake_tests  # noqa: E402

Adapter = _intake_tests.Adapter
env = _intake_tests.env  # the real-flow fixture: offline slice, stubbed print-now

print_next = external("print_next")

OFFLINE = 'REFUSED: printer is offline/unreachable. Nothing uploaded or started.'
MATERIAL = ('REFUSED: material warning, your answer is needed: sliced for PLA but slot 1 holds PETG '
            '[accept material|1|PETG]. Nothing uploaded or started.')
# single color, slot 1, slice and print now
PRINT_NOW = [2, 0, 0]
scopes = []  # the Spoolman read scope file active at each start, in order


def _scripted_start(monkeypatch, outcomes):
    """print_next.start answers from ``outcomes`` in order; returns the targets it was given."""
    calls = []
    scopes.clear()

    async def start(target):
        calls.append(dict(target))
        scopes.append(spoolman_client.active_scope_file())
        return outcomes[len(calls) - 1]
    monkeypatch.setattr(print_next, 'start', start)
    return calls


def _run(env, platform, picks, adapter=None):
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u', platform=S(value=platform)),
              message_id='m1', text='https://www.printables.com/model/1-ghost')
    adapter = adapter or Adapter(picks)
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    return adapter, result, receipt


def _retry_questions(adapter):
    return [q for q in adapter.questions if q['question'] == intake_retry.RETRY_QUESTION]


@pytest.mark.parametrize('platform', ['telegram', 'matrix', 'webui'])
def test_a_refused_start_offers_retry_and_retry_reruns_the_same_start(env, monkeypatch, platform):
    calls = _scripted_start(monkeypatch, [(False, OFFLINE), (True, 'started plate_1.gcode')])

    adapter, result, receipt = _run(env, platform, PRINT_NOW + [0])

    asked = _retry_questions(adapter)
    assert len(asked) == 1 and asked[0]['choices'] == [intake_retry.RETRY_LABEL, 'Cancel']
    assert len(calls) == 2, calls
    # The retry is the refused start itself: the same plate and the exact same G-code.
    assert calls[1]['gcode'] == calls[0]['gcode'] and calls[1]['gcode_sha256'] == calls[0]['gcode_sha256']
    assert calls[1]['plan_id'] == calls[0]['plan_id'] and calls[1]['part_id'] == calls[0]['part_id']
    # The first start runs inside the intake's Spoolman read cache; the retry reads fresh.
    assert scopes[0] is not None and scopes[1] is None
    # Whoever chose Retry is the starter of the retried print.
    assert calls[1]['started_by']['user_id'] == 'u'
    refusal = next(m for m in adapter.sent if m.startswith("Didn't start"))
    assert 'press Retry' not in refusal and refusal.endswith('then choose Retry below.')
    tail = adapter.sent[adapter.sent.index(refusal) + 1:]
    # The retried start posts the same start card a first start posts, not a bare "accepted".
    assert tail[0] == intake_retry.CHECKING_TEXT and tail[1].startswith('Print started:') and len(tail) == 2
    assert receipt['status'] == 'STARTED' and receipt['started'] is True and receipt['uploaded'] is True
    assert result == {'action': 'skip', 'reason': 'start refused; Retry offered in chat'}


def test_a_retry_refused_again_asks_again_and_cancel_starts_nothing(env, monkeypatch):
    calls = _scripted_start(monkeypatch, [(False, OFFLINE), (False, OFFLINE)])

    # Retry once (refused again), then Cancel the second offer.
    adapter, _result, receipt = _run(env, 'telegram', PRINT_NOW + [0, 1])

    assert len(_retry_questions(adapter)) == 2
    assert len(calls) == 2
    refusals = [m for m in adapter.sent if m.startswith("Didn't start")]
    assert len(refusals) == 2 and all(m.endswith('then choose Retry below.') for m in refusals)
    assert adapter.sent[-1] == intake_retry.CLOSED_TEXT
    assert receipt['status'] == 'START_REFUSED' and receipt['started'] is False


def test_an_unanswered_retry_expires_and_starts_nothing(env, monkeypatch):
    calls = _scripted_start(monkeypatch, [(False, OFFLINE)])

    class Silent(Adapter):
        async def send_clarify(self, **kw):
            if kw['question'] == intake_retry.RETRY_QUESTION:
                self.questions.append(kw)
                return S(success=True)  # asked, never answered
            return await super().send_clarify(**kw)

    adapter, _result, receipt = _run(env, 'matrix', PRINT_NOW, adapter=Silent(PRINT_NOW))

    assert len(_retry_questions(adapter)) == 1 and len(calls) == 1
    assert adapter.sent[-1] == intake_retry.CLOSED_TEXT
    assert receipt['status'] == 'START_REFUSED'


@pytest.mark.parametrize('stale, said', [
    ({'status': 'STARTED', 'started': True, 'uploaded': True}, 'Retry unavailable: this is not a confirmed'),
    ({'status': 'RETRYING'}, intake_retry.ALREADY_RUNNING_TEXT),
])
def test_a_stale_retry_starts_nothing(env, monkeypatch, stale, said):
    """The receipt moved on while the question was open (another press claimed it, or the
    print started some other way): choosing Retry then starts nothing."""
    calls = _scripted_start(monkeypatch, [(False, OFFLINE)])

    class Stale(Adapter):
        async def send_clarify(self, **kw):
            if kw['question'] == intake_retry.RETRY_QUESTION:
                path = next(env.root.glob('*.json'))
                path.write_text(json.dumps({**json.loads(path.read_text()), **stale}))
            return await super().send_clarify(**kw)

    adapter, _result, receipt = _run(env, 'webui', None, adapter=Stale(PRINT_NOW + [0]))

    assert len(calls) == 1, 'a stale Retry reached print_next.start'
    assert adapter.sent[-1].startswith(said)
    assert receipt['status'] == stale['status']


def test_discord_keeps_its_own_retry_button_and_gets_no_chat_question(env, monkeypatch):
    calls = _scripted_start(monkeypatch, [(False, OFFLINE)])

    adapter, _result, receipt = _run(env, 'discord', PRINT_NOW)

    assert _retry_questions(adapter) == []
    assert len(calls) == 1 and receipt['status'] == 'START_REFUSED'


def test_an_uncertain_start_is_never_offered_a_retry(env, monkeypatch):
    calls = _scripted_start(monkeypatch, [(False, 'UNCERTAIN: the printer did not answer after upload.')])

    adapter, _result, _receipt = _run(env, 'telegram', PRINT_NOW)

    assert _retry_questions(adapter) == [] and len(calls) == 1


def test_a_start_the_printer_rejected_after_upload_is_not_offered_a_retry(env, monkeypatch):
    rejected = 'REFUSED: the printer rejected the start request (HTTP 400). Nothing started.'
    calls = _scripted_start(monkeypatch, [(False, rejected)])

    adapter, _result, receipt = _run(env, 'telegram', PRINT_NOW)

    assert _retry_questions(adapter) == [] and len(calls) == 1
    assert receipt['uploaded'] is True
    refusal = next(m for m in adapter.sent if m.startswith("Didn't start"))
    assert refusal.endswith('then send the model link or file again to retry.')


def test_a_retry_that_ends_uncertain_is_not_offered_again(env, monkeypatch):
    calls = _scripted_start(monkeypatch, [(False, OFFLINE)])

    async def boom(target):
        calls.append(dict(target))
        if len(calls) == 1:
            return False, OFFLINE
        raise RuntimeError('connection reset')
    monkeypatch.setattr(print_next, 'start', boom)

    adapter, _result, receipt = _run(env, 'telegram', PRINT_NOW + [0])

    assert len(_retry_questions(adapter)) == 1 and len(calls) == 2
    assert adapter.sent[-1] == intake_retry.UNCERTAIN_TEXT
    assert receipt['status'] == 'START_UNCERTAIN' and receipt['started'] is None


def test_a_retry_refused_on_a_material_warning_offers_print_as_sliced_for_one_attempt(env, monkeypatch):
    from print_handy.core import material_accept
    calls = _scripted_start(monkeypatch, [(False, OFFLINE), (False, MATERIAL), (True, 'started plate_1.gcode')])

    # Retry (material warning), then Print as sliced.
    adapter, _result, receipt = _run(env, 'telegram', PRINT_NOW + [0, 1])

    asked = _retry_questions(adapter)
    assert [q['choices'] for q in asked] == [
        [intake_retry.RETRY_LABEL, 'Cancel'],
        [intake_retry.RETRY_LABEL, material_accept.PRINT_AS_SLICED_LABEL, 'Cancel']]
    assert 'accept_material' not in calls[1]
    assert calls[2]['accept_material'] == ['material|1|PETG']
    assert calls[2]['gcode_sha256'] == calls[0]['gcode_sha256']
    assert receipt['status'] == 'STARTED'
    # The answer was for that attempt only: the saved target never carries it.
    assert 'accept_material' not in receipt['retry_target']


def test_a_retry_claim_is_single_use(tmp_path):
    """A second press while the first retry runs starts nothing (shared with Discord's button)."""
    rid = 'ab' * 32
    refused = {'intake_id': rid, 'status': 'START_REFUSED', 'uploaded': False, 'started': False,
               'start_refusal_detail': OFFLINE, 'start_prompt_message_id': '77',
               'retry_target': {'gcode': 'plate_1.gcode', 'gcode_sha256': 'f' * 64}}
    path = tmp_path / f'{rid}.json'
    path.write_text(json.dumps(refused))
    receipt, target = intake_retry.claim(path, rid)
    assert target['gcode'] == 'plate_1.gcode' and receipt['status'] == 'RETRYING'
    assert json.loads(path.read_text())['status'] == 'RETRYING'
    assert intake_retry.claim(path, rid)[1] is None
    # Another intake's id, an uploaded start, an uncertain one, a target without its G-code
    # hash, or (Discord) a button on another message is never retried.
    for bad in ({'intake_id': 'cd' * 32}, {'uploaded': True}, {'started': True}, {'status': 'STARTED'},
                {'start_refusal_detail': 'UNCERTAIN: no answer.'},
                {'retry_target': {'gcode': 'plate_1.gcode'}}):
        path.write_text(json.dumps({**refused, **bad}))
        with pytest.raises(intake_retry.RetryUnavailable):
            intake_retry.claim(path, rid)
        assert json.loads(path.read_text())['status'] == {**refused, **bad}['status']
    path.write_text(json.dumps(refused))
    with pytest.raises(intake_retry.RetryUnavailable, match='no longer matches'):
        intake_retry.claim(path, rid, prompt_message_id='78')
    assert intake_retry.claim(path, rid, prompt_message_id='77')[1]['gcode_sha256'] == 'f' * 64


def test_discord_and_chat_cannot_claim_the_same_refusal_concurrently(tmp_path, monkeypatch):
    rid = 'ab' * 32
    target = {'gcode': 'plate_1.gcode', 'gcode_sha256': 'f' * 64}
    path = tmp_path / f'{rid}.json'
    path.write_text(json.dumps({'intake_id': rid, 'status': 'START_REFUSED',
                                'start_refusal_detail': OFFLINE, 'start_prompt_message_id': '77',
                                'retry_target': target}))
    writing, competing, release = Event(), Event(), Event()
    write = intake_retry._write

    def pause_first_write(receipt_path, receipt):
        if not writing.is_set():
            writing.set()
            assert release.wait(10), 'first claim did not get released'
        write(receipt_path, receipt)

    def chat_claim():
        competing.set()
        return intake_retry.claim(path, rid)

    monkeypatch.setattr(intake_retry, '_write', pause_first_write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        discord = pool.submit(intake_retry.claim, path, rid, '77')
        try:
            assert writing.wait(5), 'Discord did not reach its claim write'
            chat = pool.submit(chat_claim)
            assert competing.wait(5), 'chat claim did not start'
            # Without isolation, chat reads the same refusal and completes before Discord writes.
            try:
                chat.result(timeout=1)
            except FutureTimeout:
                pass
        finally:
            release.set()
        assert discord.result(timeout=5)[1] == target
        observed, second_target = chat.result(timeout=5)
    assert second_target is None
    assert observed['status'] == 'RETRYING'
