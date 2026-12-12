"""A repaired copy is checked in code, and resliced, before the reply calls it fixed (#1777, #1778).

Before this, a fix session reported "The repaired file is ..." after any tool
that wrote a changed copy. Nothing measured the copy, and nothing sliced it
until the owner typed accept, so a repair that left two bodies or a new
floating region read the same as a good one.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from print_handy.bot import fix_session
from print_handy.bot.handlers import fix as handler
from print_handy.core import support_clearance
from print_handy.core.cost_parse import ParsedUsage
from print_handy.skills.print_repair import tools
from tests.bot.test_fix_session_1778 import (  # noqa: F401 - autouse fixture
    _clear_sessions, _discord_source, _gateway, _Recorder, _session, _workspace)
from tests.core.test_layer_scan import box

SINK = {'name': 'sink', 'arguments': {'mesh': 'source/part.stl', 'mm': 1}}
FLOAT = 'Floating regions found on object part.stl'
# The shared autouse fixture stubs these out for every chat test; the tests
# of the hook itself use the real ones, taken before any test runs.
REAL_ATTACH = handler._attach_slicer
REAL_PROBE = handler._probe_slicer


def _plan(*plans):
    seen = []

    def complete(session, message, schemas):
        seen.append(message)
        return plans[min(len(seen), len(plans)) - 1]
    return complete, seen


class _Slicer:
    """A fake slicer: one answer per file name, and a record of what it sliced."""

    def __init__(self, answers):
        self.answers = answers
        self.sliced = []

    def __call__(self, path):
        self.sliced.append(path.name)
        answer = self.answers[path.name]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _probe(warnings=(), time_s=3600, grams=40.0):
    return {'sliced': True, 'support_needed': False, 'supports_on': False,
            'time_s': time_s, 'grams': grams, 'warnings': list(warnings)}


# ------------------------------------------------------------------ slice_probe


def test_probe_result_keeps_each_slicer_warning_once_with_time_and_grams():
    meta = {'slice_warnings': {'support_needed': True, 'support_texts': [FLOAT],
                               'info': ['Bridge too long', FLOAT]},
            'slice_guard': {'warnings': ['Bridge too long', 'tool change near the end']},
            'supports_on': False}
    out = tools.probe_result(meta, ParsedUsage(time_seconds=4321.4, total_grams=48.26))
    assert out == {'sliced': True, 'support_needed': True, 'supports_on': False,
                   'time_s': 4321, 'grams': 48.3,
                   'warnings': [FLOAT, 'Bridge too long', 'tool change near the end']}
    json.dumps(out)


def test_probe_result_without_usage_or_warnings():
    out = tools.probe_result({'slice_warnings': None}, None)
    assert out['warnings'] == [] and out['time_s'] is None and out['grams'] is None


def test_slice_probe_needs_a_slicer(tmp_path):
    folder, _job, _stl = _workspace(tmp_path)
    reply = tools.Session(folder).run('slice_probe', {'mesh': 'source/part.stl'})
    assert reply == {'ok': False, 'error': 'slicing is not available in this session'}


def test_slice_probe_slices_once_per_file_version(tmp_path):
    folder, _job, stl = _workspace(tmp_path)
    slicer = _Slicer({'part.stl': _probe([FLOAT])})
    session = tools.Session(folder, slicer=slicer)
    first = session.run('slice_probe', {'mesh': 'source/part.stl'})
    second = session.run('slice_probe', {'mesh': 'source/part.stl'})
    assert first == second == {'ok': True, 'result': _probe([FLOAT])}
    assert slicer.sliced == ['part.stl']
    support_clearance._write_binary_stl(stl, box(0, 0, 0, 10, 10, 12))
    session.run('slice_probe', {'mesh': 'source/part.stl'})
    assert slicer.sliced == ['part.stl', 'part.stl']


def test_slice_probe_refuses_a_path_outside_the_workspace_before_slicing(tmp_path):
    folder, _job, _stl = _workspace(tmp_path)
    slicer = _Slicer({})
    reply = tools.Session(folder, slicer=slicer).run('slice_probe', {'mesh': '../elsewhere.stl'})
    assert reply['ok'] is False and 'inside the job folder' in reply['error']
    assert slicer.sliced == []


def test_a_slicer_error_reaches_the_model_as_a_tool_error(tmp_path):
    folder, _job, _stl = _workspace(tmp_path)
    slicer = _Slicer({'part.stl': tools.ToolError('the slicer could not slice this file: bad mesh')})
    reply = tools.Session(folder, slicer=slicer).run('slice_probe', {'mesh': 'source/part.stl'})
    assert reply == {'ok': False, 'error': 'the slicer could not slice this file: bad mesh'}


def test_slice_probe_is_offered_and_its_results_go_back_to_the_model():
    names = [schema['function']['name'] for schema in tools.openai_tools()]
    assert 'slice_probe' in names
    assert 'slice_probe' in tools.DIAGNOSIS_TOOLS


def test_a_probe_alone_goes_back_to_the_model_before_it_repairs(tmp_path):
    _folder, _job, _stl, session = _session(tmp_path)
    session.skill_session.slicer = _Slicer({'part.stl': _probe([FLOAT]),
                                            'part-sunk.stl': _probe()})
    seen_rounds = []

    def complete(bound, message, schemas):
        seen_rounds.append(list(bound.rounds))
        if len(seen_rounds) == 1:
            return {'content': 'Slicing it first.',
                    'tool_calls': [{'name': 'slice_probe', 'arguments': {'mesh': 'source/part.stl'}}]}
        return {'content': 'Sinking it 1 mm.', 'tool_calls': [SINK]}

    fix_session.process_turn(session, 'why does it need supports', ai_complete=complete)
    sent_back = json.loads(seen_rounds[1][0][1])
    assert sent_back[0]['tool'] == 'slice_probe'
    assert sent_back[0]['result']['warnings'] == [FLOAT]


# ------------------------------------------------------------- check after repair


def test_a_good_repair_passes_with_the_estimate_before_and_after(tmp_path):
    _folder, _job, stl, session = _session(tmp_path)
    original = stl.read_bytes()
    slicer = _Slicer({'part.stl': _probe([FLOAT], time_s=7800, grams=55),
                      'part-sunk.stl': _probe(time_s=7200, grams=48)})
    session.skill_session.slicer = slicer
    complete, _seen = _plan({'content': 'Sinking it 1 mm.', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'sink it 1 mm', ai_complete=complete)
    assert out['reply'] == (
        'Sinking it 1 mm. The repaired file is source/part-sunk.stl. Check after the repair: '
        'passed. One watertight body, no new slicer warnings and no risky clearance. '
        'The slicer estimates 2 h 0 min and 48 g, was 2 h 10 min and 55 g.')
    assert slicer.sliced == ['part-sunk.stl', 'part.stl']
    assert stl.read_bytes() == original


def test_a_new_slicer_warning_fails_the_check(tmp_path):
    _folder, _job, _stl, session = _session(tmp_path)
    session.skill_session.slicer = _Slicer({'part.stl': _probe(),
                                            'part-sunk.stl': _probe([FLOAT, 'Bridge too long'])})
    complete, _seen = _plan({'content': '', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'sink it', ai_complete=complete)
    assert 'Check after the repair: not passed, because the slicer has new warnings: ' in out['reply']
    assert FLOAT in out['reply'] and 'Bridge too long' in out['reply']
    assert 'passed.' not in out['reply'].replace('not passed', '')


def test_a_warning_the_original_already_had_does_not_fail_the_check(tmp_path):
    _folder, _job, _stl, session = _session(tmp_path)
    session.skill_session.slicer = _Slicer({'part.stl': _probe([FLOAT]),
                                            'part-sunk.stl': _probe([FLOAT])})
    complete, _seen = _plan({'content': '', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'sink it', ai_complete=complete)
    assert 'Check after the repair: passed.' in out['reply']


def test_a_copy_the_slicer_cannot_slice_fails_the_check(tmp_path):
    _folder, _job, _stl, session = _session(tmp_path)
    session.skill_session.slicer = _Slicer({
        'part.stl': _probe(),
        'part-sunk.stl': tools.ToolError('the slicer could not slice this file: empty layers')})
    complete, _seen = _plan({'content': '', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'sink it', ai_complete=complete)
    assert ('Check after the repair: not passed, because the slicer could not slice the copy '
            '(the slicer could not slice this file: empty layers).') in out['reply']


def test_an_original_that_cannot_be_sliced_never_lets_the_copy_pass(tmp_path):
    """No baseline: a clean copy is "not compared", never "passed" (#2106 review)."""
    _folder, _job, _stl, session = _session(tmp_path)
    session.skill_session.slicer = _Slicer({
        'part.stl': tools.ToolError('the slicer could not slice this file: floating regions'),
        'part-sunk.stl': _probe(time_s=3600, grams=40)})
    complete, _seen = _plan({'content': '', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'sink it', ai_complete=complete)
    assert ('Check after the repair: not compared. The copy is one watertight body, has no risky '
            'clearance and slices with no warnings, but the original could not be sliced (the '
            'slicer could not slice this file: floating regions), so there is nothing to compare '
            'it with. The slicer estimates 1 h 0 min and 40 g.') in out['reply']
    assert 'passed' not in out['reply']


def test_without_a_baseline_every_warning_on_the_copy_fails_the_check(tmp_path):
    _folder, _job, _stl, session = _session(tmp_path)
    session.skill_session.slicer = _Slicer({
        'part.stl': tools.ToolError('the slicer could not slice this file'),
        'part-sunk.stl': _probe([FLOAT])})
    complete, _seen = _plan({'content': '', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'sink it', ai_complete=complete)
    assert f'not passed, because the slicer has a new warning: {FLOAT}' in out['reply']


def test_a_copy_with_two_bodies_fails_the_check(tmp_path, monkeypatch):
    _folder, _job, _stl, session = _session(tmp_path)
    real = session.skill_session.run

    def run(name, arguments=None):
        reply = real(name, arguments)
        if name == 'bodies' and reply.get('ok'):
            reply['result']['count'] = 2
        return reply

    monkeypatch.setattr(session.skill_session, 'run', run)
    complete, _seen = _plan({'content': '', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'sink it', ai_complete=complete)
    assert 'not passed, because the copy has 2 separate bodies' in out['reply']


def test_without_a_slicer_the_reply_says_the_copy_was_not_resliced(tmp_path):
    _folder, _job, _stl, session = _session(tmp_path)
    complete, _seen = _plan({'content': '', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'sink it', ai_complete=complete)
    assert out['reply'].endswith(
        'Check after the repair: one watertight body and no risky clearance. It was not '
        'resliced here; normal intake slices it when you accept.')


def test_a_broken_check_is_reported_as_not_passed(tmp_path, monkeypatch):
    _folder, _job, _stl, session = _session(tmp_path)
    monkeypatch.setattr(fix_session, 'check_repair', lambda _s: 1 / 0)
    complete, _seen = _plan({'content': '', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'sink it', ai_complete=complete)
    assert out['reply'].endswith('Check after the repair: not passed, because the check '
                                 'could not run.')


def test_no_check_when_nothing_changed(tmp_path):
    _folder, _job, _stl, session = _session(tmp_path)
    slicer = _Slicer({})
    session.skill_session.slicer = slicer
    complete, _seen = _plan({'content': 'It looks fine as it is.', 'tool_calls': []})
    out = fix_session.process_turn(session, 'is it ok', ai_complete=complete)
    assert out['reply'] == 'It looks fine as it is. The original file is unchanged.'
    assert slicer.sliced == []


def test_the_check_is_kept_for_the_next_turn(tmp_path):
    _folder, _job, _stl, session = _session(tmp_path)
    complete, _seen = _plan({'content': '', 'tool_calls': [SINK]})
    fix_session.process_turn(session, 'sink it', ai_complete=complete)
    assert 'Check after the repair' in session.history[-1]['content']


@pytest.mark.parametrize('seconds,text', [(59, '1 min'), (2700, '45 min'), (3600, '1 h 0 min'),
                                          (7830, '2 h 10 min')])
def test_durations(seconds, text):
    assert fix_session._duration(seconds) == text


# ------------------------------------------------------------- the real slicer hook


def test_a_session_started_in_chat_gets_a_slicer_for_the_routed_printer(tmp_path, monkeypatch):
    _folder, job_path, stl = _workspace(tmp_path)
    adapter = _Recorder()
    monkeypatch.setattr(handler.ai_routes, 'ready', lambda _tier, *_a: True)
    monkeypatch.setattr(handler, '_new_session', lambda _event: fix_session.start_session(
        'owner', 'channel-1', 'thread-9', job_path, stl))
    monkeypatch.setattr(handler, '_attach_slicer', REAL_ATTACH)
    monkeypatch.setattr(handler, '_routed_printer_id', lambda _source, _gateway: 'shop-2')
    made = []
    monkeypatch.setattr(handler, '_probe_slicer', lambda pid: made.append(pid) or 'slicer')
    event = SimpleNamespace(source=_discord_source(), text='/fix', media_urls=[str(stl)],
                            internal=False, metadata={})
    asyncio.run(handler.fix_dispatch(event, _gateway(adapter)))
    session = fix_session.get_session('owner', 'channel-1', 'thread-9')
    assert made == ['shop-2']
    assert session.skill_session.slicer == 'slicer'


def test_the_probe_slicer_slices_with_the_printer_state_and_cleans_up(tmp_path, monkeypatch):
    from print_handy.core import orca_adapter, printer_state
    from print_handy.jobs import store
    folder, _job, stl = _workspace(tmp_path)
    calls = {}

    def fake_slice(source, out_folder, state, *, adapter):
        calls.update(source=source, state=state, adapter=adapter)
        out_folder.mkdir(parents=True)
        gcode = out_folder / 'plate_1.gcode'
        gcode.write_text('; estimated printing time (normal mode) = 1h 2m 3s\n'
                         '; total filament used [g] = 12.34\n')
        return gcode, {'slice_warnings': {'support_texts': [FLOAT], 'info': [],
                                          'support_needed': True}}, []

    monkeypatch.setattr(printer_state, 'load', lambda **kw: {'state_for': kw.get('printer_id')})
    monkeypatch.setattr(store, '_job_adapter', lambda job: ('adapter', job.get('printer_id')))
    monkeypatch.setattr(orca_adapter, 'slice_model', fake_slice)
    before = sorted(p.name for p in folder.rglob('*'))
    out = REAL_PROBE('shop-2')(stl)
    assert out['warnings'] == [FLOAT] and out['time_s'] == 3723 and out['grams'] == 12.3
    assert calls['state'] == {'state_for': 'shop-2'} and calls['adapter'] == ('adapter', 'shop-2')
    assert calls['source'] == stl
    assert sorted(p.name for p in folder.rglob('*')) == before


def test_the_probe_slicer_turns_a_slicer_failure_into_a_readable_tool_error(tmp_path, monkeypatch):
    from print_handy.core import orca_adapter, printer_state
    from print_handy.jobs import store
    folder, _job, stl = _workspace(tmp_path)

    def boom(*_a, **_k):
        raise RuntimeError(f'orca exited 1 for {stl}')

    monkeypatch.setattr(printer_state, 'load', lambda **kw: {})
    monkeypatch.setattr(store, '_job_adapter', lambda job: None)
    monkeypatch.setattr(orca_adapter, 'slice_model', boom)
    with pytest.raises(tools.ToolError) as caught:
        REAL_PROBE(None)(stl)
    assert str(caught.value).startswith('the slicer could not slice this file: orca exited 1 for')
    assert str(tmp_path) not in str(caught.value)
    assert not list((folder / 'source').glob('probe-*'))


def test_a_reoriented_copy_is_checked_like_any_repair(tmp_path):
    """reorient (#1777) goes through the same session, copy and check as the other repairs."""
    _folder, _job, stl, session = _session(tmp_path)
    original = stl.read_bytes()
    session.skill_session.slicer = _Slicer({'part.stl': _probe([FLOAT], time_s=3600, grams=40),
                                            'part-reoriented.stl': _probe(time_s=3000, grams=38)})
    turn = {'name': 'reorient', 'arguments': {'mesh': 'source/part.stl', 'axis': 'y', 'degrees': 45}}
    complete, _seen = _plan({'content': 'Tilting it 45 degrees.', 'tool_calls': [turn]})
    out = fix_session.process_turn(session, 'try it tilted', ai_complete=complete)
    assert out['reply'].startswith('Tilting it 45 degrees. The repaired file is '
                                   'source/part-reoriented.stl. Check after the repair: passed.')
    assert out['reply'].endswith('The slicer estimates 50 min and 38 g, was 1 h 0 min and 40 g.')
    assert stl.read_bytes() == original
