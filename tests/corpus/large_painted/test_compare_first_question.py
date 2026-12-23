"""Exercise the #2167 evidence CLI (#2230) with complete before/after/head legs."""
import json

import pytest

from . import compare_first_question as compare

HEAD = 'a' * 40


def _report(head, first_question, clearance_at=None):
    """source_checked at 1 s; the clearance step, when given, runs alone from there to 8 s."""
    questions = [{'t': clearance_at, 'question': 'Checking support clearance.'}] if clearance_at else []
    questions.append({'t': 1.0 + first_question + 2.0, 'question': 'Slicing. Press Stop to cancel.'})
    return {'head': head, 'reached_ready': True, 'error': None, 'source_sha256': 'model', 'started_epoch': 1000.0,
            'questions': questions,
            'timing_stages': [{'stage': 'source_checked', 't': 1001.0},
                              {'stage': 'audit_done', 't': 1001.0 + first_question - 0.5}, {'stage': 'inspection_done', 't': 1008.0},
                              {'stage': 'first_question_posted', 't': 1001.0 + first_question}]}


def _reports(tmp_path, after=5.0):
    for n in compare.PAIRS:
        legs = {'before': _report(compare.BEFORE, 7.1, clearance_at=6.8), 'after': _report(compare.AFTER, after),
                'head': _report(HEAD, 3.0)}
        for label, report in legs.items():
            (tmp_path / f'{label}-{n}.json').write_text(json.dumps(report))
            (tmp_path / f'{label}-{n}.exit').write_text('0\n')


def _run(tmp_path):
    code = compare.main([str(tmp_path), '--head', HEAD, '--run-url', 'https://example.invalid/run',
                         '--summary', str(tmp_path / 'summary.md')])
    return code, (tmp_path / 'first-question.md').read_text()


def test_the_drop_is_held_to_the_same_pairs_clearance_time(tmp_path):
    _reports(tmp_path)
    code, text = _run(tmp_path)
    assert code == 0 and 'Both pairs cleared the bar.' in text
    assert '| 1 | 7.100 | 5.000 | 2.100 | 1.200 | True | 3.000 |' in text


def test_a_faster_head_never_clears_the_bar_for_the_overlap(tmp_path):
    """The head leg is 4.1 s faster here; the overlap itself saved 1.0 s of a 1.2 s clearance step."""
    _reports(tmp_path, after=6.1)
    code, text = _run(tmp_path)
    assert code == 0  # a valid shortfall, not an invalid bench
    assert '| 2 | 7.100 | 6.100 | 1.000 | 1.200 | False | 3.000 |' in text
    assert 'Acceptance bar not demonstrated.' in text


def test_the_context_says_where_the_span_went_and_never_decides_the_bar(tmp_path):
    _reports(tmp_path, after=6.1)
    _code, text = _run(tmp_path)
    assert 'Context, not judged:' in text and 'Acceptance bar not demonstrated.' in text
    assert '| before-1 | 6.600 | 0.500 | 9.100 |' in text
    assert '| after-1 | 5.600 | 0.500 | 8.100 |' in text


@pytest.mark.parametrize('invalid', ['exit', 'revision', 'source', 'clearance', 'question'])
def test_invalid_legs_are_refused(tmp_path, invalid):
    _reports(tmp_path)
    path = tmp_path / 'before-2.json'
    report = json.loads(path.read_text())
    if invalid == 'exit':
        path.with_suffix('.exit').write_text('1\n')
    elif invalid == 'revision':
        report['head'] = HEAD
    elif invalid == 'source':
        report['source_sha256'] = 'different model'
    elif invalid == 'clearance':
        report['questions'] = []
    else:
        report['timing_stages'].pop()
    path.write_text(json.dumps(report))
    code, text = _run(tmp_path)
    assert code == 1 and 'Invalid evidence' in text
