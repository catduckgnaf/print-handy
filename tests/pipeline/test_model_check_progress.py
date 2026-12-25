"""A small model's check says that it is running once it outlasts the quiet window.

Models under 20 MB of mesh have no large-model notice, so their check had no
progress line at all, however long it ran. Every wait here is on an event: the
check is held until the test lets it end, never timed.
"""
import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.core import prepared_intake, running_jobs, status_voice
from print_handy.core import prompts as prompt_registry
from print_handy.intake import fit_flow as intake_fit_flow
from print_handy.intake import link_prefetch
from print_handy.intake import worker as intake_worker
from print_handy.jobs import audit as jobs_audit
from print_handy.jobs import common as jobs_common
from print_handy.jobs import sources as jobs_sources
from print_handy.runtime import _config as runtime_config
from tests.bound_names import setattr_bound
from .test_color_intake import state
from .test_running_job_cancel import _grid_stl

URL = 'https://www.printables.com/model/1-small-model'
LINE = 'Checking the model. Press Stop to cancel.'
CANCELLED = 'Cancelled. Nothing was sliced, uploaded or started.'
#: The held check ends with this finding, so an intake that goes on stops right after it.
EMPTY = {'plates': 1, 'no_printable_volume': True, 'geometry_error': 'This model has no printable volume.'}


class _Chat:
    """Records every message, prompt and edit; a Stop prompt stays open until pressed."""

    def __init__(self):
        self.sent, self.stops, self.edits = [], [], []
        self.shown = asyncio.Event()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return S(success=True, message_id='m-sent')

    async def send_clarify(self, **kw):
        assert list(kw['choices']) == ['Stop'], kw['question']
        self.show(kw['question'], kw['clarify_id'])
        return S(success=True, message_id='m-stop')

    async def edit_message(self, chat_id, message_id, content, metadata=None):
        self.edits.append(content)
        return S(success=True, message_id=message_id)

    def show(self, text, clarify_id):
        self.stops.append((text, clarify_id))
        self.shown.set()

    def press_stop(self):
        return prompt_registry.resolve_gateway_clarify(self.stops[-1][1], 'Stop')


@pytest.fixture
def intake(tmp_path, monkeypatch):
    """Runs one small-model intake whose check is held; ``during(chat, check)`` drives it."""
    running_jobs.clear()
    setattr_bound(monkeypatch, jobs_common, 'ARCHIVE', tmp_path / 'archive')
    monkeypatch.setattr(runtime_config, 'cache_dir', lambda: tmp_path / 'cache')
    monkeypatch.setattr(jobs_sources, 'printables_inventory', lambda url: {
        'site': 'printables', 'slug': 'small-model', 'title': 'Small Model', 'model_id': 1,
        'sources': [{'id': 1, 'name': 'part.stl', 'kind': 'stls'}]})
    monkeypatch.setattr(jobs_sources, 'printables_download',
                        lambda job, chosen, dest: str(_grid_stl(Path(dest) / chosen['name'], 4, 4)))
    monkeypatch.setattr(prepared_intake, 'STEP_QUIET_S', 3600.0)
    monkeypatch.setattr(prepared_intake, 'STOP_SENDER', None)
    real_notice = intake_fit_flow.large_model_notice

    def run(during=None, *, discord=False, prefetched=False):
        async def main():
            chat = _Chat()
            check = S(release=asyncio.Event(), cancelled=0, runs=0)

            async def heavy(func, *args, **kwargs):
                if func is not jobs_audit.audit:
                    return None  # the clearance and fit probes that run beside the check
                check.runs += 1
                try:
                    if during is not None:
                        await check.release.wait()
                except asyncio.CancelledError:
                    check.cancelled += 1
                    raise
                return dict(EMPTY)

            def notice(path):
                # Asked for right before the check: from here on a held step outlasts its window.
                if during is not None:
                    monkeypatch.setattr(prepared_intake, 'STEP_QUIET_S', 0.001)
                return real_notice(path)

            async def stop_view(source, text, clarify_id):
                async def edit(content=None, view=None):
                    if content is not None:
                        chat.edits.append(content)
                chat.show(text, clarify_id)
                return S(id='m-stop', edit=edit)

            setattr_bound(monkeypatch, intake_worker, '_heavy', heavy)
            setattr_bound(monkeypatch, intake_fit_flow, 'large_model_notice', notice)
            if discord:
                monkeypatch.setattr(prepared_intake, 'STOP_SENDER', stop_view)
            event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='small', text=URL)
            prefetch = link_prefetch.start(URL, tmp_path / 'scratch') if prefetched else None
            task = asyncio.create_task(prepared_intake.prepare_link(
                event, chat, state(), tmp_path / 'receipts', timeout=30, prefetch=prefetch))
            if during is not None:
                try:
                    await asyncio.wait_for(chat.shown.wait(), 15)
                except TimeoutError:
                    pytest.fail(f'the held check showed no progress line; messages: {chat.sent}')
                during(chat, check)
            result = await asyncio.wait_for(task, 30)
            receipt = json.loads(next((tmp_path / 'receipts').glob('*.json')).read_text())
            assert running_jobs.lookup_for_source(event.source) is None
            return S(chat=chat, check=check, result=result, receipt=receipt)
        return asyncio.run(main())
    yield run
    running_jobs.clear()


ROUTES = pytest.mark.parametrize('discord, prefetched', [(True, False), (False, False), (True, True)],
                                 ids=['discord-view', 'prompt', 'prefetched-link'])


@ROUTES
def test_a_check_that_outlasts_the_quiet_window_shows_one_line_with_stop(intake, discord, prefetched):
    run = intake(lambda chat, check: check.release.set(), discord=discord, prefetched=prefetched)
    assert [text for text, _cid in run.chat.stops] == [LINE]
    [done] = run.chat.edits
    assert re.fullmatch(r'Checking the model: done, \d+ s\.', done)
    assert not run.chat.press_stop()  # the finished check's button is dead
    assert run.receipt['status'] == 'FAILED' and CANCELLED not in run.chat.sent  # it went on to the finding
    assert run.check.runs == 1


def test_a_check_inside_the_quiet_window_posts_nothing_and_uses_up_no_quip(intake, monkeypatch):
    stages = []
    monkeypatch.setattr(status_voice, 'quip', lambda stage, **_kw: stages.append(stage) or '')
    run = intake()
    assert run.check.runs == 1 and run.receipt['status'] == 'FAILED'
    assert run.chat.stops == run.chat.edits == []
    assert not any('Checking' in text for text in run.chat.sent)
    assert 'model_audit' not in stages


@ROUTES
def test_stop_on_that_line_cancels_the_intake_and_leaves_no_job(intake, tmp_path, discord, prefetched):
    presses = []

    def press_twice(chat, _check):
        presses.extend([chat.press_stop(), chat.press_stop()])

    run = intake(press_twice, discord=discord, prefetched=prefetched)
    assert presses == [True, False]
    assert run.result == {'action': 'skip', 'reason': 'cancelled by operator'}
    assert run.receipt['status'] == 'CANCELLED'
    assert not run.receipt['sliced'] and not run.receipt['uploaded'] and not run.receipt['started']
    assert run.chat.sent.count(CANCELLED) == 1
    assert run.chat.edits == []  # a stopped check never reads "done"
    assert run.check.cancelled == run.check.runs == 1  # the check itself was stopped, not left running
    assert not list((tmp_path / 'archive').rglob('JOB.json'))
    assert not list((tmp_path / 'scratch').glob('*'))


def test_a_stop_pressed_as_the_check_ends_has_one_outcome(intake):
    def end_and_press(chat, check):
        check.release.set()
        chat.press_stop()

    run = intake(end_and_press)
    went_on = run.receipt['status'] == 'FAILED'
    stopped = run.receipt['status'] == 'CANCELLED'
    assert went_on != stopped
    assert run.chat.sent.count(CANCELLED) == int(stopped)
    assert len(run.chat.edits) == int(went_on)
    assert not run.chat.press_stop()
