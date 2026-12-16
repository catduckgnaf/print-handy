"""A fix session reads its scans before it repairs, and the owner's own words start one (#1777, #1778).

Before this, a turn made one model call and dropped what a diagnosis tool
returned, so the model chose repair coordinates without seeing the scan. And
"fix this file", the 2026-11-21 message, was taken as a plain print upload.
"""
import asyncio
import json

import pytest

from print_handy.bot import fix_session
from print_handy.skills.print_repair import tools
from tests.bot.test_fix_session_1778 import (  # noqa: F401 - autouse fixture
    _clear_sessions, _discord_source, _gateway, _Recorder, _session, _workspace)

SCAN = {'name': 'bodies', 'arguments': {'mesh': 'source/part.stl'}}
SINK = {'name': 'sink', 'arguments': {'mesh': 'source/part.stl', 'mm': 1}}


def _scripted(*plans):
    """An ai_complete that returns ``plans`` in order and records what it saw."""
    seen = []

    def complete(session, message, schemas):
        seen.append({'message': message, 'rounds': list(session.rounds)})
        return plans[min(len(seen), len(plans)) - 1]
    return complete, seen


def test_the_diagnosis_set_is_the_read_only_tools():
    assert tools.DIAGNOSIS_TOOLS <= set(tools.TOOLS)
    assert {'island_scan', 'overhang_scan', 'underside_profile'} <= tools.DIAGNOSIS_TOOLS
    assert not tools.DIAGNOSIS_TOOLS & {'trim_below_plane', 'gusset_45', 'fill_under_lip',
                                        'straight_base', 'extend_underside', 'sink', 'reorient',
                                        'repair_mesh'}


def test_scan_results_go_back_to_the_model_before_it_repairs(tmp_path):
    _folder, _job, stl, session = _session(tmp_path)
    original = stl.read_bytes()
    complete, seen = _scripted(
        {'content': 'Scanning first.', 'tool_calls': [SCAN]},
        {'content': 'One solid, so sinking it 1 mm.', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'fix this so it prints without supports',
                                   ai_complete=complete)
    assert len(seen) == 2
    assert seen[0]['rounds'] == []
    plan, results = seen[1]['rounds'][0]
    assert json.loads(plan)['tool_calls'] == [SCAN]
    measured = json.loads(results)
    assert measured[0]['tool'] == 'bodies' and measured[0]['ok'] is True
    assert 'result' in measured[0]
    assert out['reply'].startswith('One solid, so sinking it 1 mm. '
                                    'The repaired file is source/part-sunk.stl. Check after the repair:')
    assert stl.read_bytes() == original
    # The measurements stay for the next turn; this turn's rounds are cleared.
    assert [item['role'] for item in session.history] == ['user', 'tool', 'assistant']
    assert session.rounds == []


def test_a_repair_in_the_first_round_ends_the_turn(tmp_path):
    _folder, _job, _stl, session = _session(tmp_path)
    complete, seen = _scripted({'content': '', 'tool_calls': [SCAN, SINK]})
    fix_session.process_turn(session, 'sink it', ai_complete=complete)
    assert len(seen) == 1
    assert not any(item['role'] == 'tool' for item in session.history)


def test_scans_alone_stop_at_the_round_limit_and_change_nothing(tmp_path):
    _folder, _job, stl, session = _session(tmp_path)
    original = stl.read_bytes()
    complete, seen = _scripted({'content': 'Still looking.', 'tool_calls': [SCAN]})
    out = fix_session.process_turn(session, 'what is wrong with it', ai_complete=complete)
    assert len(seen) == fix_session.MAX_TOOL_ROUNDS
    assert out['reply'] == 'Still looking. The original file is unchanged.'
    assert fix_session._same_path(session.current_file, stl)
    assert stl.read_bytes() == original


def test_a_bad_scan_call_goes_back_to_the_model_and_is_not_reported_once_corrected(tmp_path):
    _folder, _job, _stl, session = _session(tmp_path)
    bad = {'name': 'island_scan', 'arguments': {'mesh': 'source/part.stl', 'layer_mm': 'thick'}}
    complete, seen = _scripted(
        {'content': '', 'tool_calls': [bad]},
        {'content': 'Sinking it.', 'tool_calls': [SINK]})
    out = fix_session.process_turn(session, 'fix it', ai_complete=complete)
    sent_back = json.loads(seen[1]['rounds'][0][1])
    assert sent_back == [{'tool': 'island_scan', 'ok': False,
                          'error': sent_back[0]['error']}]
    assert 'must be a number' in sent_back[0]['error']
    assert 'must be a number' not in out['reply']
    assert 'The repaired file is source/part-sunk.stl.' in out['reply']


def test_a_model_failure_in_a_later_round_leaves_the_original(tmp_path):
    _folder, _job, stl, session = _session(tmp_path)
    calls = []

    def complete(session_, message, schemas):
        calls.append(message)
        if len(calls) == 2:
            raise RuntimeError('endpoint down')
        return {'content': '', 'tool_calls': [SCAN]}

    out = fix_session.process_turn(session, 'fix it', ai_complete=complete)
    assert out['reply'] == 'The repair step failed and the original file is unchanged.'
    assert fix_session._same_path(session.current_file, stl)
    assert session.rounds == []


def test_the_model_call_carries_the_plan_and_results_then_keeps_them_for_later_turns(tmp_path, monkeypatch):
    from print_handy.bot.handlers import fix as handler
    _folder, _job, _stl, session = _session(tmp_path)
    sent = []
    answers = [{'content': 'Scanning.', 'tool_calls': [SCAN]},
               {'content': 'It is one solid.', 'tool_calls': []},
               {'content': 'Noted.', 'tool_calls': []}]

    def call(tier, messages, **_kwargs):
        sent.append([m for m in messages if m['role'] != 'system'])
        return json.dumps(answers[len(sent) - 1]), 'heavy'

    monkeypatch.setattr(handler.ai_routes, 'call', call)
    out = fix_session.process_turn(session, 'how many parts is it', ai_complete=handler._complete)
    assert out['reply'] == 'It is one solid. The original file is unchanged.'
    first, second = sent[0], sent[1]
    assert [m['content'] for m in first] == ['how many parts is it']
    assert [m['role'] for m in second] == ['user', 'assistant', 'user']
    assert second[0]['content'] == 'how many parts is it'
    assert json.loads(second[1]['content'])['tool_calls'] == [SCAN]
    assert second[2]['content'].startswith('Tool results from Print Handy: ')
    assert '"tool": "bodies"' in second[2]['content']
    assert 'source/part.stl' in second[2]['content']

    fix_session.process_turn(session, 'ok', ai_complete=handler._complete)
    later = sent[2]
    assert [m['role'] for m in later] == ['user', 'user', 'assistant', 'user']
    assert later[1]['content'].startswith('Earlier tool results from Print Handy: ')
    assert [m['content'] for m in later if m['role'] == 'user'][-1] == 'ok'


def test_long_results_are_cut_for_the_model():
    text = fix_session._feedback_text([{'tool': 'island_scan', 'ok': True,
                                        'result': {'pad': 'x' * 50_000}}])
    assert len(text) <= fix_session.MAX_RESULT_CHARS + len(' ...(cut)')
    assert text.endswith('...(cut)')


# --- the owner's own words start a session (#1778) ---------------------------

ELEVEN_TWENTY_ONE = [
    'fix this file',
    'Fix this file.',
    'fix this model',
    'fix this so it prints without supports',
    'fix this file so it prints without supports',
    'can you fix this model?',
    'please repair this STL',
    'fix it so that the shelf does not need supports',
]


@pytest.mark.parametrize('phrase', ELEVEN_TWENTY_ONE)
def test_the_owners_file_repair_phrasings_are_fix_instructions(phrase):
    assert fix_session.is_fix_instruction(phrase) is True


@pytest.mark.parametrize('phrase', [
    'How do I fix this so it prints without supports?',
    'why does this file fail to slice?',
    'fix my printer so it prints',
    'fix this printer',
    'fix this layer shift',
    'fix the bed',
    'fix this file and print it',
])
def test_questions_printer_requests_and_other_asks_still_are_not(phrase):
    assert fix_session.is_fix_instruction(phrase) is False


def test_fix_this_file_with_a_model_attached_starts_a_session_not_an_intake(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from print_handy.bot.handlers import fix as handler
    _folder, job_path, stl = _workspace(tmp_path)
    adapter = _Recorder()
    monkeypatch.setattr(handler.ai_routes, 'ready', lambda _tier, *_a: True)
    monkeypatch.setattr(handler, '_new_session', lambda _event: fix_session.start_session(
        'owner', 'channel-1', 'thread-9', job_path, stl))
    seen = []

    def complete(bound, message, schemas):
        seen.append(message)
        return {'content': 'Sinking it 1 mm.', 'tool_calls': [SINK]}

    monkeypatch.setattr(handler, '_complete', complete)
    text = 'fix this file so it prints without supports'
    event = SimpleNamespace(source=_discord_source(), text=text, media_urls=[str(stl)],
                            internal=False, metadata={})
    out = asyncio.run(handler.fix_dispatch(event, _gateway(adapter)))
    assert out['reason'] == 'repair session started'
    assert seen == [text]
    assert adapter.messages[0].startswith(fix_session.SESSION_START)
    assert fix_session.get_session('owner', 'channel-1', 'thread-9') is not None


def test_fix_this_file_without_a_model_is_left_to_the_other_handlers(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from print_handy.bot.handlers import fix as handler
    monkeypatch.setattr(handler.ai_routes, 'ready', lambda _tier, *_a: True)
    event = SimpleNamespace(source=_discord_source(), text='fix this file', media_urls=[],
                            internal=False, metadata={})
    assert asyncio.run(handler.fix_dispatch(event, _gateway(_Recorder()))) is None
    assert not fix_session._SESSIONS


@pytest.mark.parametrize('phrase', [
    'fix it so it uses slot 2',
    'fix it so the bed is hotter',
    'fix this file so it uses slot 2',
    'fix it so the nozzle is 220',
    'fix it so infill is 30%',
    'fix it so it prints in PETG',
    'fix it so layer height is 0.12',
])
def test_fix_it_so_settings_phrasings_do_not_start_repair_session(tmp_path, monkeypatch, phrase):
    from types import SimpleNamespace
    from print_handy.bot.handlers import fix as handler

    assert fix_session.is_fix_instruction(phrase) is False
    _folder, _job_path, stl = _workspace(tmp_path)
    monkeypatch.setattr(handler.ai_routes, 'ready', lambda _tier, *_a: True)
    event = SimpleNamespace(source=_discord_source(), text=phrase, media_urls=[str(stl)],
                            internal=False, metadata={})
    assert asyncio.run(handler.fix_dispatch(event, _gateway(_Recorder()))) is None
    assert not fix_session._SESSIONS


@pytest.mark.parametrize('phrase', [
    'fix it so there are no holes',
    'fix it so it sits flat on the bed',
    'fix it so it fits on the plate',
    'fix it so the overhang bridges cleanly',
])
def test_fix_it_so_model_repair_phrasings_still_start_repair_session(phrase):
    assert fix_session.is_fix_instruction(phrase) is True
