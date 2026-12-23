"""#2230 P19 and P20: what a start leaves on record: who pressed it, and what became of it.

The intake receipt holds the start's own outcome (refused, possibly submitted, started) and
the print record what the printer then did (printing, failed, canceled, complete). These run
the real prepare_link flow and the real record writers; print_next.start is a stand-in.
"""
import asyncio
import json
from types import SimpleNamespace as S

import pytest

from print_handy.core import intake_retry, prepared_intake, prompts
from print_handy.runtime import print_records
from .helpers import external
from .test_color_intake import state
from . import test_prepared_intake as _intake_tests
from . import test_yolo as _yolo_tests

env = _intake_tests.env
gcode_env = _yolo_tests.gcode_env
print_next = external("print_next")

OFFLINE = 'REFUSED: printer is offline/unreachable. Nothing uploaded or started.'
REJECTED = 'REFUSED: the printer rejected the start request (HTTP 400). Nothing started.'
PRINTING = 'START READBACK {"phase": "executing", "outcome": "printing"}'
PRINT_NOW = [2, 0, 0]  # single color, slot 1, slice and print now
DOWNLOAD_THEN_START = [2, 0, 1, 0]


class PressedBy(_intake_tests.Adapter):
    """Answers every question as the requester, except those ``other`` is named for."""

    def __init__(self, picks, other_answers=lambda kw: False):
        super().__init__(picks)
        self.other_answers = other_answers

    async def send_clarify(self, **kw):
        self.questions.append(kw)
        user, name = ('boss', 'Boss') if self.other_answers(kw) else ('u', 'Kid')
        prompts.resolve_gateway_clarify(kw['clarify_id'], kw['choices'][next(self.picks)],
                                        user_id=user, display_name=name)
        return S(success=True)


def _starts(monkeypatch, *outcomes):
    calls = []

    async def start(target):
        calls.append(dict(target))
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    monkeypatch.setattr(print_next, 'start', start)
    return calls


def _run(env, adapter, platform='telegram'):
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u', display_name='Kid', platform=S(value=platform)),
              message_id='m1', text='https://www.printables.com/model/1-ghost')
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    return json.loads(next(env.root.glob('*.json')).read_text())



# ---------------------------------------------------------------- who started it

@pytest.mark.parametrize('platform', ['discord', 'telegram', 'matrix', 'webui'])
@pytest.mark.parametrize('picks', [PRINT_NOW, DOWNLOAD_THEN_START])
def test_the_first_start_names_whoever_pressed_it(env, monkeypatch, platform, picks):
    calls = _starts(monkeypatch, (True, PRINTING))
    start_label = 'Slice and print now' if picks is PRINT_NOW else print_next.START_LABEL
    receipt = _run(env, PressedBy(picks, lambda kw: start_label in kw['choices']), platform)
    assert calls[0]['started_by'] == {'platform': platform, 'user_id': 'boss', 'display_name': 'Boss'}
    # The approval still covers this job's printer, and the requester is not lost.
    job = json.loads(open(receipt['job_json']).read())
    assert calls[0]['printer_id'] == print_next.job_printer_id(job)
    assert job['requested_by']['user_id'] == 'u'


def test_a_start_the_requester_pressed_names_the_requester(env, monkeypatch):
    calls = _starts(monkeypatch, (True, PRINTING))
    _run(env, PressedBy(PRINT_NOW))
    assert calls[0]['started_by'] == {'platform': 'telegram', 'user_id': 'u', 'display_name': 'Kid'}


@pytest.mark.parametrize('platform', ['telegram', 'matrix', 'webui'])
def test_a_retry_names_whoever_pressed_retry(env, monkeypatch, platform):
    calls = _starts(monkeypatch, (False, OFFLINE), (True, PRINTING))
    receipt = _run(env, PressedBy(PRINT_NOW + [0], lambda kw: intake_retry.RETRY_LABEL in kw['choices']), platform)
    assert [call['started_by']['user_id'] for call in calls] == ['u', 'boss']
    assert calls[1]['gcode_sha256'] == calls[0]['gcode_sha256'] and calls[1]['printer_id'] == calls[0]['printer_id']
    assert 'started_by' not in receipt['retry_target']  # the next Retry names its own presser


def test_the_approval_covers_the_printer_the_question_was_about(env, monkeypatch):
    """A job moved to another printer while its Start question is open keeps the approval it was given."""
    calls = _starts(monkeypatch, (False, "REFUSED: this start was approved for a, but the job now belongs to b. "
                                         "Nothing uploaded or started. Ask for the start again."))
    asked = []

    class Moves(PressedBy):
        async def send_clarify(self, **kw):
            if print_next.START_LABEL in kw['choices']:
                path = next((env.tmp / 'archive').rglob('JOB.json'))
                job = json.loads(path.read_text())
                asked.append(print_next.job_printer_id(job))
                path.write_text(json.dumps({**job, 'printer_id': 'another-printer'}))
            return await super().send_clarify(**kw)
    adapter = Moves(DOWNLOAD_THEN_START + [1])
    _run(env, adapter)
    assert [call['printer_id'] for call in calls] == asked != ['another-printer']
    assert any('no longer belongs to the printer whose bed you confirmed clear' in m for m in adapter.sent)


# ---------------------------------------------------------------- what became of it

def test_a_first_start_that_raises_is_possibly_submitted_not_failed(env, monkeypatch):
    calls = _starts(monkeypatch, RuntimeError('connection reset'))
    adapter = PressedBy(PRINT_NOW)
    receipt = _run(env, adapter)
    assert len(calls) == 1
    assert receipt['status'] == 'START_PENDING' and receipt['start_outcome'] == 'unknown'
    assert receipt['started'] is None and receipt['uploaded'] is None
    assert list((env.tmp / 'archive').rglob('*.gcode'))  # the file the printer may be running is kept
    assert not [q for q in adapter.questions if intake_retry.RETRY_LABEL in q['choices']]
    assert 'Do not send it again' in adapter.sent[-1]


def test_a_yolo_start_that_raises_is_possibly_submitted(gcode_env, monkeypatch):
    calls = _starts(monkeypatch, RuntimeError('connection reset'))
    event = _yolo_tests._gcode_event(gcode_env.tmp, 'yolo')
    asyncio.run(prepared_intake.print_gcode_file(event, _intake_tests.Adapter([]), gcode_env.root,
                                                 event.media_urls[0]))
    receipt = json.loads(next(gcode_env.root.glob('*.json')).read_text())
    assert receipt['status'] == 'START_PENDING'
    assert receipt['started'] is None and receipt['uploaded'] is None
    assert calls[0]['printer_id'] == print_next.job_printer_id(None)


@pytest.mark.parametrize('outcome, status, started, uploaded', [
    ((False, OFFLINE), 'START_REFUSED', False, False),
    ((False, REJECTED), 'START_REFUSED', False, True),
    ((False, 'UNCERTAIN: print-now timed out.'), 'START_PENDING', None, None),
    ((True, 'START READBACK {"phase": "awaiting_confirmation", "outcome": "unconfirmed"}'),
     'START_PENDING', None, None),
    ((True, PRINTING), 'STARTED', True, True),
])
def test_the_receipt_separates_refused_possibly_submitted_and_started(env, monkeypatch, outcome, status,
                                                                      started, uploaded):
    _starts(monkeypatch, outcome)
    receipt = _run(env, _intake_tests.Adapter(PRINT_NOW), 'discord')
    assert (receipt['status'], receipt['started'], receipt['uploaded']) == (status, started, uploaded)


def test_the_print_record_separates_printing_failed_canceled_and_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(print_records, 'PRINTS_DIR', tmp_path)
    seen = {}
    for number, native in enumerate(('complete', 'cancelled', 'error'), 1):
        context = {'job_key': f'plate_{number}.gcode', 'print_number': number,
                   'started_at': '2026-12-22T10:00:00Z', 'title': 'Ghost'}
        path = print_records.write_start_record(context)
        begun = json.loads(open(path).read())
        assert (begun['status'], begun.get('success'), begun.get('completed_at')) == ('printing', None, None)
        done = print_records.write_completed_record(print_records.build_record_data(
            context['job_key'], stats={'state': native, 'print_duration': 60, 'filament_used': 5},
            context={**context, 'record_path': path}, completed_at='2026-12-22T11:00:00Z'))
        assert done['record_path'] == path  # the same print's record, finished in place
        ended = json.loads(open(path).read())
        seen[native] = (ended['status'], ended['success'])
    assert seen == {'complete': ('completed', True), 'cancelled': ('cancelled', False), 'error': ('failed', False)}
