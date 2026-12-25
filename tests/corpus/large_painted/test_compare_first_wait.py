"""Exercise the #2330 evidence CLI on the same legs as the frozen comparison."""
import json

import pytest

from . import compare_first_question as frozen
from . import compare_first_wait as wait
from .test_compare_first_question import HEAD, _reports


def _run(tmp_path, module=wait, name='first-wait.md'):
    code = module.main([str(tmp_path), '--head', HEAD, '--run-url', 'https://example.invalid/run',
                        '--summary', str(tmp_path / 'summary.md')])
    return code, (tmp_path / name).read_text()


def _edit(tmp_path, leg, change):
    path = tmp_path / f'{leg}.json'
    report = json.loads(path.read_text())
    change(report)
    path.write_text(json.dumps(report))


def test_the_head_is_held_to_the_same_pairs_clearance_time(tmp_path):
    _reports(tmp_path)
    code, text = _run(tmp_path)
    assert code == 0 and 'Both pairs cleared the bar.' in text
    assert '| 1 | 7.100 | 3.000 | 4.100 | 1.200 | True |' in text
    assert '| 2 | 7.100 | 3.000 | 4.100 | 1.200 | True |' in text


def test_a_cleared_wait_leaves_the_frozen_miss_as_it_is(tmp_path):
    """The overlap saved 1.0 s of a 1.2 s step; a faster head clears this bar and not that one."""
    _reports(tmp_path, after=6.1)
    _code, text = _run(tmp_path)
    assert 'Both pairs cleared the bar.' in text
    code, text = _run(tmp_path, frozen, 'first-question.md')
    assert code == 0 and 'Acceptance bar not demonstrated.' in text
    assert (frozen.BEFORE, frozen.AFTER) == ('bf98587cbb8422993a1ff9254206dba0e4dad4e6',
                                             '0993881209e6041f37b62ebc056c19b18e3f520c')


def test_one_short_pair_is_a_valid_shortfall(tmp_path):
    _reports(tmp_path)

    def slower(report):
        for row in report['timing_stages']:
            if row['stage'] == 'first_question_posted':
                row['t'] = 1007.0
    _edit(tmp_path, 'head-2', slower)
    code, text = _run(tmp_path)
    assert code == 0 and 'Acceptance bar not demonstrated.' in text
    assert '| 1 | 7.100 | 3.000 | 4.100 | 1.200 | True |' in text
    assert '| 2 | 7.100 | 6.000 | 1.100 | 1.200 | False |' in text


@pytest.mark.parametrize('leg,change', [
    ('before-2', lambda r: r.update(head=HEAD)),
    ('head-2', lambda r: r.update(head=frozen.AFTER)),
    ('head-1', lambda r: r.update(source_sha256='different model')),
    ('head-1', lambda r: r.update(reached_ready=False)),
    ('head-1', lambda r: r.update(error='slice failed')),
    ('before-2', lambda r: r.update(questions=[])),
    ('head-2', lambda r: r['timing_stages'].pop()),
], ids=['baseline revision', 'head revision', 'model', 'not ready', 'error', 'clearance', 'question'])
def test_invalid_legs_are_refused_as_the_frozen_comparison_refuses_them(tmp_path, leg, change):
    _reports(tmp_path)
    _edit(tmp_path, leg, change)
    code, text = _run(tmp_path)
    assert code == 1 and 'Invalid evidence' in text and 'cleared the bar' not in text
    assert _run(tmp_path, frozen, 'first-question.md')[0] == 1


@pytest.mark.parametrize('leg', ['before-1', 'head-2'])
def test_a_failed_bench_is_refused(tmp_path, leg):
    _reports(tmp_path)
    (tmp_path / f'{leg}.exit').write_text('1\n')
    code, text = _run(tmp_path)
    assert code == 1 and 'Invalid evidence' in text


def test_the_overlap_leg_is_not_needed(tmp_path):
    _reports(tmp_path)
    for n in frozen.PAIRS:
        (tmp_path / f'after-{n}.json').unlink()
    assert _run(tmp_path)[0] == 0
