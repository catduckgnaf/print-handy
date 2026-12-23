"""#2230: a start is recorded under whoever pressed it, through each platform's own press.

Someone who may approve prints can press Start or Retry on another person's job. The press
rules are unchanged; these pin that the approver who pressed, not the requester, is named as
the starter. print_next.start is a recorder, so nothing reaches a printer. The receipt flow
is tests/pipeline/test_start_job_states_2230.py.
"""
import asyncio
from types import SimpleNamespace as S
from unittest import mock

import pytest

from print_handy.bot.adapter import StandaloneAdapter
from print_handy.core import prompts
from print_handy.intake import questions
from print_handy.runtime import print_next

from . import test_chat_retry_transports_2230 as retry_tests
from . import test_color_batch_prompts as discord_tests
from . import test_default_channel_ownership as command_tests
from . import test_matrix as mx_tests
from . import test_telegram as tg_tests

telegram_cfg, matrix_cfg = retry_tests.telegram_cfg, retry_tests.matrix_cfg
two_printer_cfg = command_tests.two_printer_cfg
APPROVER = '555555'


def test_a_discord_press_names_the_approver_and_a_refused_press_names_nobody():
    async def flow():
        channel = discord_tests._Channel()
        adapter = StandaloneAdapter(discord_tests._Client(channel), ['1', APPROVER], approver=APPROVER)
        source = S(chat_id=discord_tests.CHAT, thread_id=None, user_id='1', display_name='Kid',
                   platform=S(value='discord'))
        presser = prompts.Presser()
        asked = asyncio.create_task(questions._ask(adapter, source, 'k', 'Start?', [print_next.START_LABEL, 'Cancel'],
                                                   5, approval=True, presser=presser))
        for _ in range(500):
            if channel.sent:
                break
            await asyncio.sleep(0.01)
        button = channel.sent[-1]['view'].children[0].custom_id

        def press(user, name):
            interaction = discord_tests._Interaction(button, None)
            interaction.data = {'custom_id': button}
            interaction.user = S(id=user, display_name=name)
            return adapter.handle_click(interaction)
        await press('1', 'Kid')  # may chat, may not approve
        assert not asked.done()
        await press(int(APPROVER), 'Boss')
        assert await asked == 0
        return presser.source(source)
    starter = discord_tests.run(flow())
    assert (starter.user_id, starter.display_name, starter.platform.value) == (APPROVER, 'Boss', 'discord')


def test_a_telegram_retry_names_the_approver_who_pressed_it(telegram_cfg, tmp_path, monkeypatch):
    telegram_cfg['telegram']['approval_user_id'] = retry_tests.OTHER
    client, core = tg_tests.make_core(telegram_cfg, tg_tests.BotApiStub())
    rig = retry_tests.Rig(tmp_path, monkeypatch)
    link = {'update_id': 1, 'message': {'message_id': 42, 'from': {'id': int(tg_tests.USER), 'is_bot': False},
                                       'chat': {'id': int(tg_tests.CHAT)}, 'text': retry_tests.LINK}}

    async def flow():
        task = asyncio.create_task(client.handle_update(link))
        cid = await retry_tests._wait_retry_prompt(core.adapter)
        for update, user in ((2, tg_tests.USER), (3, retry_tests.OTHER)):
            assert rig.starts == []
            await client.handle_update({'update_id': update,
                                        'callback_query': tg_tests._callback(cid, 0, user=user)})
        await task

    with mock.patch('print_handy.core.prepared_intake.prepare_link', rig.prepare), \
            mock.patch('print_handy.core.printer_state.load', return_value={}):
        tg_tests.run(flow())
    assert [t['started_by'] for t in rig.starts] == [
        {'platform': 'telegram', 'user_id': retry_tests.OTHER, 'display_name': 'Cat'}]


def test_a_matrix_answer_only_ever_comes_from_the_person_asked(matrix_cfg, tmp_path, monkeypatch):
    """Matrix answers are typed, and a typed answer reaches only its author's own questions."""
    other = '@other:example.org'
    matrix_cfg['matrix']['allowed_user_ids'] = f'{mx_tests.USER},{other}'
    client, core = mx_tests.make_core(matrix_cfg, mx_tests.HomeserverStub(), tmp_path)
    rig = retry_tests.Rig(tmp_path, monkeypatch)

    async def flow():
        task = asyncio.create_task(client.handle_event(mx_tests.text_event(retry_tests.LINK, event_id='$m1')))
        await retry_tests._wait_retry_prompt(core.adapter)
        await client.handle_event(mx_tests.text_event('1', sender=other, event_id='$o1'))
        assert rig.starts == []
        await client.handle_event(mx_tests.text_event('1', event_id='$a1'))
        await task

    with mock.patch('print_handy.core.prepared_intake.prepare_link', rig.prepare), \
            mock.patch('print_handy.core.printer_state.load', return_value={}):
        mx_tests.run(flow())
    assert [t['started_by']['user_id'] for t in rig.starts] == [mx_tests.USER]


@pytest.mark.parametrize('command', ['run_print_next', 'run_print_again'])
def test_a_command_start_names_the_approver_who_pressed_it(two_printer_cfg, tmp_path, monkeypatch, command):
    targets = []

    class Approver(command_tests.PickingAdapter):
        async def send_clarify(self, chat_id, question, choices, clarify_id=None, **_kw):
            prompts.resolve_gateway_clarify(clarify_id, choices[0], user_id=APPROVER, display_name='Boss')
            return S(success=True)

    monkeypatch.setattr(command_tests, 'PickingAdapter', Approver)
    from print_handy.core import prepared_intake
    stamp = prepared_intake.with_starter
    monkeypatch.setattr(prepared_intake, 'with_starter',
                        lambda target, source: targets.append(stamp(target, source)) or targets[-1])
    getattr(command_tests, command)(tmp_path, command_tests.GARAGE)
    assert [t['started_by'] for t in targets] == [
        {'platform': 'discord', 'user_id': APPROVER, 'display_name': 'Boss'}]
