"""Exercise the #2165 think-time evidence CLI (#2230) with complete baseline/head legs."""
import json

import pytest

from . import compare_think_time as compare

HEAD = 'b' * 40


def _report(revision, think, wait, adopted):
    return {'head': revision, 'reached_ready': True, 'error': None, 'source_sha256': 'model', 'think_s': think,
            'colors_accepted_to_ready_s': wait, 'slices': {'first': {'slicer_s': 12.0, 'python_s': 8.0}},
            'timing_stages': [{'stage': 'speculative_first_adopted', 't': 1.0}] if adopted else []}


def _reports(tmp_path):
    head_waits = {0: 34.0, 10: 26.0, 40: 1.0}
    for think in compare.THINK_S:
        for n in compare.PAIRS:
            for leg, report in (('baseline', _report(compare.BASELINE, think, 36.0, False)),
                                ('head', _report(HEAD, think, head_waits[think], True))):
                path = tmp_path / f'{leg}-think{think}-{n}.json'
                path.write_text(json.dumps(report))
                path.with_suffix('.exit').write_text('0\n')


def _run(tmp_path):
    code = compare.main([str(tmp_path), '--head', HEAD, '--run-url', 'https://example.invalid/run',
                         '--summary', str(tmp_path / 'summary.md')])
    return code, (tmp_path / 'think-time.md').read_text()


def test_every_think_time_is_reported_beside_the_instant_answer(tmp_path):
    _reports(tmp_path)
    code, text = _run(tmp_path)
    assert code == 0
    assert '| 0 | 1 | 36.000 | 34.000 | 2.000 | 20.000 | 20.000 | True | False |' in text
    assert '| 10 | 2 | 36.000 | 26.000 | 10.000 | 20.000 | 20.000 | True | False |' in text
    assert '| 40 | 1 | 36.000 | 1.000 | 35.000 | 20.000 | 20.000 | True | True |' in text
    assert 'is judged on the instant answer (0 s)' in text


def test_a_gain_without_an_adopted_early_slice_does_not_count(tmp_path):
    _reports(tmp_path)
    path = tmp_path / 'head-think40-1.json'
    path.write_text(json.dumps(_report(HEAD, 40, 1.0, False)))
    code, text = _run(tmp_path)
    assert code == 0 and '| 40 | 1 | 36.000 | 1.000 | 35.000 | 20.000 | 20.000 | False | False |' in text


@pytest.mark.parametrize('invalid', ['exit', 'revision', 'source', 'think', 'wait'])
def test_invalid_legs_are_refused(tmp_path, invalid):
    _reports(tmp_path)
    path = tmp_path / 'head-think10-2.json'
    report = json.loads(path.read_text())
    if invalid == 'exit':
        path.with_suffix('.exit').write_text('1\n')
    elif invalid == 'revision':
        report['head'] = compare.BASELINE
    elif invalid == 'source':
        report['source_sha256'] = 'different model'
    elif invalid == 'think':
        report['think_s'] = 0
    else:
        report['colors_accepted_to_ready_s'] = None
    path.write_text(json.dumps(report))
    code, text = _run(tmp_path)
    assert code == 1 and 'Invalid evidence' in text
