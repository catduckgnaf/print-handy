"""#2230 (from #2209, #2191): the Retry after a refused start, pressed through each platform.

Telegram draws it as an inline-keyboard button, the Web UI chat as a prompt button, and
Matrix (no buttons) as its numbered choice list. prepare_link is replaced by a stand-in that
does what the real flow does after a confirmed pre-upload refusal on these platforms: the
receipt is on disk as START_REFUSED with its retry_target, the refusal is posted, and
intake_retry.offer asks Retry (tests/pipeline/test_chat_retry_2230.py proves the real flow
gets there). Each test then presses Retry through that platform's own entry point, again
after it was used, and as someone who may not start prints. print_next.start is a recorder,
so nothing reaches a printer.
"""
import asyncio
import copy
import json
import time
from unittest import mock

import pytest

from print_handy.bot import runtime, web
from print_handy.core import intake_retry
from print_handy.jobs import store as jobs_store
from print_handy.runtime import _config
from print_handy.runtime import discord_print_summary, print_next

from . import test_matrix as mx_tests
from . import test_telegram as tg_tests

REFUSAL = 'REFUSED: printer is offline/unreachable. Nothing uploaded or started.'
REFUSAL_POST = "Didn't start: the printer is unreachable. Then choose Retry below."
LINK = 'https://makerworld.com/en/models/931302-holder'
STARTED = 'Print started: Holder'


class Rig:
    def __init__(self, tmp_path, monkeypatch):
        self.root = tmp_path / 'model-link-intakes'
        self.root.mkdir(parents=True)
        self.starts = []
        self.outcome = None
        self.receipt_path = None
        self.target = None

        async def start(target):
            self.starts.append(dict(target))
            return True, 'started plate_1.gcode'
        monkeypatch.setattr(print_next, 'start', start)
        monkeypatch.setattr(discord_print_summary, 'format_started', lambda job, plate: STARTED)

    def receipt(self):
        return json.loads(self.receipt_path.read_text())

    async def prepare(self, event, adapter, state, root, reuse=None, **kwargs):
        source = event.source
        rid = jobs_store.intake_id_from_message(source, getattr(event, 'message_id', None) or 'm1')
        gcode = self.root.parent / 'plate_1.gcode'
        gcode.write_text('G28\n')
        self.target = {'plan_id': 'plan', 'part_id': 'p1', 'gcode': str(gcode), 'gcode_sha256': 'e' * 64}
        self.receipt_path = self.root / f'{rid}.json'
        self.receipt_path.write_text(json.dumps({
            'intake_id': rid, 'status': 'START_REFUSED', 'uploaded': False, 'started': False,
            'start_refusal_detail': REFUSAL, 'retry_target': self.target}))
        await adapter.send(chat_id=source.chat_id, content=REFUSAL_POST)
        self.outcome = await intake_retry.offer(adapter, source, runtime.session_key(source), None,
                                                self.receipt_path, 10, job={}, plate={})
        return {'action': 'skip', 'reason': 'start refused; Retry offered in chat'}

    def started_targets(self):
        """What print_next.start was given, without the starter stamp."""
        return [{k: v for k, v in target.items() if k != 'started_by'} for target in self.starts]


async def _wait_retry_prompt(adapter):
    for _ in range(500):
        cid = next((c for c, row in adapter._prompts.items()
                    if row['question'] == intake_retry.RETRY_QUESTION), None)
        if cid is not None:
            return cid
        await asyncio.sleep(0.01)
    raise AssertionError(f'no Retry prompt: {adapter._prompts}')


# ---------------------------------------------------------------------- Telegram


OTHER = '555555'  # allowed in the chat, but not the approval user


@pytest.fixture
def telegram_cfg(tmp_path):
    data = copy.deepcopy(_config.cfg())
    data['bot'].update(platform='telegram')
    data['telegram'].update(chat_id=tg_tests.CHAT, allowed_user_ids=f'{tg_tests.USER},{OTHER}',
                            approval_user_id=tg_tests.USER)
    data['paths']['cache'] = tmp_path / 'cache'
    data['llm'].update(chat_url='', model='')
    return data


def test_retry_on_telegram_is_an_inline_button_that_reruns_the_refused_start_once(telegram_cfg, tmp_path,
                                                                                   monkeypatch):
    stub = tg_tests.BotApiStub()
    client, core = tg_tests.make_core(telegram_cfg, stub)
    rig = Rig(tmp_path, monkeypatch)
    link = {'update_id': 1, 'message': {'message_id': 42, 'from': {'id': int(tg_tests.USER), 'is_bot': False},
                                       'chat': {'id': int(tg_tests.CHAT)}, 'text': LINK}}

    def press(cid, update_id, **kw):
        return client.handle_update({'update_id': update_id, 'callback_query': tg_tests._callback(cid, 0, **kw)})

    async def flow():
        task = asyncio.create_task(client.handle_update(link))
        cid = await _wait_retry_prompt(core.adapter)
        # Someone outside the allow-list, then an allowed user who is not the approval
        # user: neither may start a print, so neither press starts anything.
        await press(cid, 2, user='999', query_id='q-stranger')
        await press(cid, 3, user=OTHER, query_id='q-other')
        assert rig.starts == []
        await press(cid, 4, query_id='q-retry')
        await task
        # The same button pressed again after it was used: stale, nothing more starts.
        await press(cid, 5, query_id='q-again')

    with mock.patch('print_handy.core.prepared_intake.prepare_link', rig.prepare), \
            mock.patch('print_handy.core.printer_state.load', return_value={}):
        tg_tests.run(flow())
    keyboard = next(p['reply_markup']['inline_keyboard'] for p in stub.payloads('sendMessage')
                    if p.get('text') == intake_retry.RETRY_QUESTION)
    assert [row[0]['text'] for row in keyboard] == ['Retry', 'Cancel']
    assert all(len(row[0]['callback_data'].encode()) <= 64 for row in keyboard)  # Telegram's limit
    answers = {p['callback_query_id']: p['text'] for p in stub.payloads('answerCallbackQuery')}
    assert answers['q-stranger'] == answers['q-other'] == 'Not allowed. Nothing changed.'
    assert answers['q-retry'] == ''
    assert answers['q-again'] == 'That question already closed. Nothing changed.'
    assert rig.started_targets() == [rig.target] and rig.outcome == 'started'
    assert rig.starts[0]['started_by']['user_id'] == tg_tests.USER
    assert rig.receipt()['status'] == 'STARTED'
    texts = [p.get('text', '') for p in stub.payloads('sendMessage')]
    assert texts[-2:] == [intake_retry.CHECKING_TEXT, STARTED]


# ---------------------------------------------------------------------- Matrix


@pytest.fixture
def matrix_cfg(tmp_path):
    data = copy.deepcopy(_config.cfg())
    data['bot'].update(platform='matrix')
    data['matrix'].update(homeserver_url=mx_tests.HOMESERVER, room_id=mx_tests.ROOM,
                          allowed_user_ids=mx_tests.USER, approval_user_id='', bot_user_id=mx_tests.BOT)
    data['paths']['cache'] = tmp_path / 'cache'
    data['llm'].update(chat_url='', model='')
    return data


def test_retry_on_matrix_is_a_numbered_choice_that_reruns_the_refused_start_once(matrix_cfg, tmp_path,
                                                                                  monkeypatch):
    """Matrix has no buttons: Retry is choice 1 of the numbered list its other questions use."""
    stub = mx_tests.HomeserverStub()
    client, core = mx_tests.make_core(matrix_cfg, stub, tmp_path)
    rig = Rig(tmp_path, monkeypatch)

    async def flow():
        task = asyncio.create_task(client.handle_event(mx_tests.text_event(LINK, event_id='$m1')))
        await _wait_retry_prompt(core.adapter)
        # Someone outside the allow-list answering "1" starts nothing.
        await client.handle_event(mx_tests.text_event('1', sender='@stranger:example.org', event_id='$s1'))
        assert rig.starts == []
        await client.handle_event(mx_tests.text_event('1', event_id='$a1'))
        await task
        # The same answer sent again once the question is used: nothing more starts.
        await client.handle_event(mx_tests.text_event('1', event_id='$a2'))
        await client.handle_event(mx_tests.text_event('Retry', event_id='$a3'))

    with mock.patch('print_handy.core.prepared_intake.prepare_link', rig.prepare), \
            mock.patch('print_handy.core.printer_state.load', return_value={}):
        mx_tests.run(flow())
    bodies = stub.sent_bodies()
    question = next(b for b in bodies if b.startswith(intake_retry.RETRY_QUESTION))
    assert '1. Retry\n2. Cancel\nReply with the number, or the choice text.' in question
    assert rig.started_targets() == [rig.target] and rig.outcome == 'started'
    assert rig.receipt()['status'] == 'STARTED'
    assert intake_retry.CHECKING_TEXT in bodies and STARTED in bodies
    assert bodies.index(STARTED) > bodies.index(intake_retry.CHECKING_TEXT)


# ---------------------------------------------------------------------- Web UI chat


def _wait(check, what, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = check()
        if found:
            return found
        time.sleep(0.02)
    raise AssertionError(f'timed out waiting for {what}')


def test_retry_in_web_chat_is_a_prompt_button_that_reruns_the_refused_start_once(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(_config, '_override', cfg)
    rig = Rig(tmp_path, monkeypatch)
    service = web.WebChatService(cfg)
    with mock.patch('print_handy.core.prepared_intake.prepare_link', rig.prepare), \
            mock.patch('print_handy.core.printer_state.load', return_value={}):
        assert service.submit('https://www.printables.com/model/123456-web-chat-widget') is True
        prompt = _wait(lambda: next((p for p in service.open_prompts()
                                     if p['question'] == intake_retry.RETRY_QUESTION), None), 'the Retry prompt')
        assert prompt['choices'] == ['Retry', 'Cancel']
        # The page draws the buttons from this transcript entry.
        entry = next(e for e in service.entries() if e['kind'] == 'prompt'
                     and e['clarify_id'] == prompt['clarify_id'])
        assert entry['choices'] == ['Retry', 'Cancel']
        assert service.answer(prompt['clarify_id'], 0) == 'Retry'
        _wait(lambda: any(e['kind'] == 'message' and e.get('content') == STARTED for e in service.entries()),
              'the start post')
        _wait(lambda: rig.outcome, 'the retry to finish')
        # The same button pressed again after it was used: stale, nothing more starts.
        assert service.answer(prompt['clarify_id'], 0) is None
        assert service.open_prompts() == []
    assert rig.started_targets() == [rig.target] and rig.outcome == 'started'
    assert rig.starts[0]['started_by']['user_id'] == web.OPERATOR_ID
    assert rig.receipt()['status'] == 'STARTED'
    contents = [e.get('content') for e in service.entries() if e['kind'] == 'message']
    assert contents[-2:] == [intake_retry.CHECKING_TEXT, STARTED]
