"""Accepting a fix checks the whole model once more after intake; that check must not hold the event loop."""
import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from print_handy.bot import fix_session
from print_handy.bot.handlers import fix as handler
from print_handy.bot.handlers import model_link
from print_handy.core import intake_resources
from print_handy.jobs import store

WAIT_S = 10


class Chat:
    """One open session with a repaired copy, a stubbed intake, and a check the test can hold."""

    def __init__(self, tmp_path, monkeypatch):
        folder = tmp_path / 'job'
        (folder / 'source').mkdir(parents=True)
        self.original = folder / 'source' / 'part.3mf'
        self.original.write_bytes(b'original')
        self.job_path = folder / 'JOB.json'
        self.job_path.write_text(json.dumps({'downloaded_file': str(self.original)}), encoding='utf-8')
        self.session = fix_session.start_session('user', 'chat', 'thread', self.job_path, self.original)
        self.session.current_file = folder / 'source' / 'part-sunk.3mf'
        self.session.current_file.write_bytes(b'repaired')
        self.source = SimpleNamespace(user_id='user', chat_id='chat', thread_id='thread')
        self.gateway = SimpleNamespace(_is_user_authorized_for_source=lambda _source: True)
        self.messages, self.intakes, self.checks, self.writes = [], [], [], []
        self.loop_thread = threading.get_ident()
        self.last_check = lambda: None  # what the check after intake does, in its own thread
        self.entered, self.release = threading.Event(), threading.Event()
        real_write = store.write_job

        async def intake(event, _gateway):
            self.intakes.append(event.media_urls)
            return {'action': 'skip', 'reason': 'sliced and start handled by button flow'}

        def check(path):
            self.checks.append((Path(path), threading.get_ident()))
            if self.intakes:
                self.last_check()

        def write(folder, job):
            self.writes.append(job['downloaded_file'])
            return real_write(folder, job)

        monkeypatch.setattr(handler, '_is_print_discord_event', lambda _event: True)
        monkeypatch.setattr(handler, '_adapter_for', lambda _gateway, _source: self)
        monkeypatch.setattr(model_link, 'model_link_dispatch', intake)
        monkeypatch.setattr(intake_resources, 'check_source', check)
        monkeypatch.setattr(store, 'write_job', write)

    async def send(self, **kwargs):
        self.messages.append(kwargs['content'])

    def hold(self):
        """Keep the check after intake running until ``release``. On the loop it is only recorded."""
        self.entered.set()
        if threading.get_ident() != self.loop_thread:
            assert self.release.wait(WAIT_S)

    async def say(self, text):
        event = SimpleNamespace(source=self.source, text=text, media_urls=[], internal=False)
        return (await handler.fix_dispatch(event, self.gateway))['reason']

    async def accept_until_checking(self):
        task = asyncio.create_task(self.say('accept'))
        assert await asyncio.to_thread(self.entered.wait, WAIT_S)
        return task

    def job_file(self):
        return Path(json.loads(self.job_path.read_text(encoding='utf-8'))['downloaded_file'])


@pytest.fixture
def chat(tmp_path, monkeypatch):
    monkeypatch.setattr(fix_session, '_SESSIONS', {})
    monkeypatch.setattr(fix_session, '_TIMEOUT_NOTICES', {})
    chat = Chat(tmp_path, monkeypatch)
    yield chat
    chat.release.set()


def test_accept_never_checks_the_model_on_the_event_loop(chat):
    assert asyncio.run(chat.say('accept')) == 'repair accepted'
    copy = chat.session.current_file
    assert [path for path, _thread in chat.checks] == [copy, copy]  # before and after intake, as before
    assert chat.loop_thread not in [thread for _path, thread in chat.checks]
    assert chat.writes == [str(copy.resolve())]
    assert chat.session.accepted and chat.job_file() == copy.resolve()
    assert chat.messages == [fix_session.SESSION_END_ACCEPT]


def test_messages_during_the_check_cannot_accept_twice_or_end_the_session(chat):
    chat.last_check = chat.hold

    async def run():
        first = await chat.accept_until_checking()
        assert not first.done(), 'the check held the event loop'
        assert await chat.say('accept') == 'repair step still running'
        assert await chat.say('cancel') == 'repair step still running'
        assert await chat.say('sink it 1 mm') == 'repair step still running'
        assert chat.writes == [] and not chat.session.accepted and not chat.session.cancelled
        chat.release.set()
        return await first

    assert asyncio.run(run()) == 'repair accepted'
    assert len(chat.intakes) == 1 and len(chat.writes) == 1
    assert chat.messages[-1] == fix_session.SESSION_END_ACCEPT
    assert [row['content'] for row in chat.session.history if row['role'] == 'user'] == ['accept']


def test_a_refusal_by_the_check_after_intake_keeps_the_original(chat):
    def refuse():
        raise intake_resources.IntakeLimitExceeded('too large')

    chat.last_check = refuse
    assert asyncio.run(chat.say('accept')) == 'repair acceptance refused'
    assert chat.messages == ['The normal intake or job update failed. The fixed file was not accepted.']
    assert chat.writes == [] and chat.job_file() == chat.original
    assert chat.session.active() and not chat.session.lock.locked()


def test_a_session_replaced_during_the_check_is_not_accepted(chat):
    chat.last_check = lambda: fix_session.start_session(
        'user', 'chat', 'thread', chat.job_path, chat.original)
    assert asyncio.run(chat.say('accept')) == 'repair acceptance refused'
    assert chat.messages == ['This repair session already ended; nothing was changed.']
    assert chat.writes == [] and chat.job_file() == chat.original and not chat.session.accepted


def test_a_stop_during_the_check_waits_for_it_and_accepts_nothing(chat):
    chat.last_check = chat.hold

    async def run():
        task = await chat.accept_until_checking()
        assert not task.done(), 'the check held the event loop'
        task.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not task.done() and chat.session.lock.locked()  # the check still reads the copy
        chat.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert chat.writes == [] and chat.messages == [] and chat.job_file() == chat.original
    assert chat.session.active() and not chat.session.lock.locked()
    # The same session can still be accepted, once.
    chat.last_check = lambda: None
    assert asyncio.run(chat.say('accept')) == 'repair accepted'
    assert len(chat.writes) == 1
