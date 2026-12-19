"""Exercise the #2217 evidence CLI with both complete baseline/head pairs."""
import json

import pytest

from . import compare_choice

HEAD = 'a' * 40


def _reports(tmp_path):
    for n in (1, 2):
        for label, head, choice_s in [('baseline-u1', compare_choice.BASELINE, 34), ('u1', HEAD, 17)]:
            proposal = 'Colors for these parts: red and white. Use these colors?'
            (tmp_path / f'{label}-{n}.json').write_text(json.dumps({
                'head': head, 'reached_ready': True, 'error': None,
                'copies': 1, 'copies_to_ready_s': None, 'link_to_ready_s': 80 if label == 'baseline-u1' else 20,
                'source_sha256': 'model', 'selection': {'slot': 1},
                'questions': [{'t': 1, 'question': proposal, 'choices': ['Use these colors']},
                              {'t': 2, 'question': 'Slicing. Press Stop to cancel.'},
                              {'t': 2 + choice_s, 'question': 'Ready to slice'}],
                'unmatched': [{'question': proposal, 'picked': 0}],
                'slices': {'first': {'slicer_s': 10, 'python_s': 6}},
                'timing_stages': [{'stage': 'speculative_first_adopted'}] if head == HEAD else [],
            }))
            (tmp_path / f'{label}-{n}.exit').write_text('0\n')


def _run(tmp_path):
    return compare_choice.main([str(tmp_path), '--head', HEAD, '--run-url', 'https://example.invalid/run',
                                '--summary', str(tmp_path / 'summary.md')])


def test_requires_both_choice_gains_not_link_totals(tmp_path):
    _reports(tmp_path)
    assert _run(tmp_path) == 0
    assert 'Both pairs cleared the bar' in (tmp_path / 'paired-choice.md').read_text()

    path = tmp_path / 'u1-2.json'
    report = json.loads(path.read_text())
    report['questions'][-1]['t'] = 21  # gain 15 s: above the old 14.6 s cite but below this measured 16 s slice
    path.write_text(json.dumps(report))
    assert _run(tmp_path) == 0  # a valid shortfall, not an invalid bench
    text = (tmp_path / 'paired-choice.md').read_text()
    assert '| 2 | 34.000 | 19.000 | 15.000 | 16.000 | 16.000 | 16.000 | True | False |' in text
    assert 'Acceptance bar not demonstrated' in text


@pytest.mark.parametrize('invalid', ['exit', 'revision', 'source', 'anchor'])
def test_rejects_invalid_pair_instead_of_picking_a_different_run(tmp_path, invalid):
    _reports(tmp_path)
    path = tmp_path / 'baseline-u1-1.json'
    report = json.loads(path.read_text())
    if invalid == 'exit':
        path.with_suffix('.exit').write_text('1\n')
    elif invalid == 'revision':
        report['head'] = HEAD
    elif invalid == 'source':
        report['source_sha256'] = 'different model'
    else:
        del report['questions'][1]  # never compare Slicing-to-Ready with the fallback proposal timestamp
    path.write_text(json.dumps(report))
    assert _run(tmp_path) == 1
    assert 'Invalid evidence' in (tmp_path / 'paired-choice.md').read_text()
