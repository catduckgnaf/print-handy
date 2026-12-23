"""check_budget.py (#2147): the ratio-and-ceiling rule, and that anything missing fails instead of passing."""
import json

import pytest

from tests.corpus.large_painted import check_budget

BUDGETS = """
[u1.audit]
ratio = 2.0
ceiling_s = 30
[u1.inventory]
ratio = 1.0
ceiling_s = 30
[u1.python_s]
ratio = 1.5
ceiling_s = 60
[u1.printer_guard_s]
ratio = 0.5
ceiling_s = 20
[u1.choice_to_ready_s]
ratio = 5.0
ceiling_s = 100
[u1.total]
ratio = 10.0
ceiling_s = 200
"""


def _report(slicer=10.0, python=12.0, guard=2.0, audit=8.0, ready=True, error=None, drop=()):
    stages = [{'stage': 'source_checked', 't': 100.0}, {'stage': 'audit_done', 't': 100.0 + audit},
              {'stage': 'slice_start', 't': 200.0}, {'stage': 'inventory_done', 't': 205.0},
              {'stage': 'inventory_done', 't': 900.0, 'variant': 'supports'}]
    first = {'python_subphases_s': {'printer_guard_s': guard}}
    if slicer is not None:
        first['slicer_s'] = slicer
    if python is not None:
        first['python_s'] = python
    return {'reached_ready': ready, 'error': error, 'copies_to_ready_s': 40.0, 'link_to_ready_s': 80.0,
            'slices': {'first': first}, 'timing_stages': [s for s in stages if s['stage'] not in drop]}


def _check(tmp_path, report, summary=None):
    path = tmp_path / 'u1.json'
    path.write_text(json.dumps(report))
    budgets = tmp_path / 'budgets.toml'
    budgets.write_text(BUDGETS)
    summary = summary or tmp_path / 'summary.md'
    code = check_budget.main([str(path), '--budgets', str(budgets), '--summary', str(summary)])
    return code, summary.read_text() if summary.exists() else ''


def test_a_run_within_every_budget_passes(tmp_path):
    code, text = _check(tmp_path, _report())
    assert code == 0
    assert '| u1 | python_s | 12.00 | 10.00 | 15.00 | 60 | PASS |' in text
    assert 'FAIL' not in text


def test_ratio_breach_fails(tmp_path):
    code, text = _check(tmp_path, _report(python=16.0))
    assert code == 1
    assert '| u1 | python_s | 16.00 | 10.00 | 15.00 | 60 | FAIL: over 1.5 x slicer_s |' in text


def test_ceiling_breach_fails_even_within_the_ratio(tmp_path):
    code, text = _check(tmp_path, _report(slicer=100.0, audit=40.0))
    assert code == 1
    assert 'FAIL: over the 30 s ceiling' in text


def test_ratio_math_and_the_boundary_is_inclusive():
    assert check_budget.budget_s(1.5, 10.0) == 15.0
    budget = {'python_s': {'ratio': 1.5, 'ceiling_s': 60}}
    assert check_budget.evaluate('u1', _report(python=15.0), budget)[0]['ok'] is True
    assert check_budget.evaluate('u1', _report(python=15.01), budget)[0]['ok'] is False


def test_missing_stage_fails_with_its_name(tmp_path):
    code, text = _check(tmp_path, _report(drop=('inventory_done',)))
    assert code == 1
    assert 'stage inventory_done missing: the slice wrote no row; needs #2149' in text


def test_missing_printer_guard_fails(tmp_path):
    report = _report()
    report['slices']['first']['python_subphases_s'] = {}
    code, text = _check(tmp_path, report)
    assert code == 1
    assert 'stage printer_guard_s missing' in text


def test_missing_slicer_s_fails(tmp_path):
    code, text = _check(tmp_path, _report(slicer=None))
    assert code == 1
    assert 'slicer_s missing' in text


def test_a_run_that_never_reached_ready_fails(tmp_path):
    code, text = _check(tmp_path, _report(ready=False))
    assert code == 1
    assert 'never reached the Ready question' in text


def test_a_report_error_fails(tmp_path):
    code, text = _check(tmp_path, _report(error='RuntimeError: boom'))
    assert code == 1
    assert 'report error: RuntimeError: boom' in text


def test_summary_is_appended_not_replaced(tmp_path):
    summary = tmp_path / 'step-summary.md'
    summary.write_text('earlier step\n')
    _check(tmp_path, _report(), summary=summary)
    text = summary.read_text()
    assert text.startswith('earlier step\n')
    assert '## Large painted slice budget' in text


def test_unreadable_input_exits_2(tmp_path):
    budgets = tmp_path / 'budgets.toml'
    budgets.write_text(BUDGETS)
    assert check_budget.main([str(tmp_path / 'absent.json'), '--budgets', str(budgets)]) == 2
    other = tmp_path / 'other.json'
    other.write_text(json.dumps(_report()))
    assert check_budget.main([str(other), '--budgets', str(budgets)]) == 2  # no [other] table


def test_label_equals_path_names_the_budget_table(tmp_path):
    path = tmp_path / 'report-a.json'
    path.write_text(json.dumps(_report()))
    budgets = tmp_path / 'budgets.toml'
    budgets.write_text(BUDGETS)
    assert check_budget.main([f'u1={path}', '--budgets', str(budgets)]) == 0


def test_the_committed_budgets_cover_both_printers():
    import tomllib
    from pathlib import Path
    budgets = tomllib.loads((Path(check_budget.__file__).parent / 'budgets.toml').read_text())
    assert set(budgets) == {'u1', 'ad5x', 'u1-supports', 'ad5x-supports'}
    # Loosening needs a linked issue (budgets.toml). These ceilings are the current recorded ones,
    # set after #2152 and #2154: python_s holds the #2147 target of 1.5 x slicer_s on both printers.
    assert all(budgets[label]['python_s']['ratio'] <= 1.5 for label in ('u1', 'ad5x'))
    assert budgets['u1']['python_s']['ratio'] <= 0.9 and budgets['ad5x']['python_s']['ratio'] <= 0.9
    assert budgets['u1']['printer_guard_s']['ratio'] <= 0.1
    assert budgets['u1']['total']['ratio'] <= 7.0 and budgets['ad5x']['total']['ratio'] <= 5.5
    assert all({'audit', 'inventory', 'python_s', 'choice_to_ready_s', 'total'} <= set(budgets[label])
               for label in ('u1', 'ad5x'))
    # The flagged job's own rows (#2166, #2230): the supports preview and its coverage check.
    assert all(set(budgets[label]) == {'supports_slicer_s', 'supports_python_s', 'coverage_s'}
               for label in ('u1-supports', 'ad5x-supports'))
    assert 'printer_guard_s' in budgets['u1']
    for label, stages in budgets.items():
        assert set(stages) <= set(check_budget.STAGES), label


def test_supports_and_coverage_stages_are_evaluated(tmp_path):
    extra_budgets = BUDGETS + """
[u1.supports_slicer_s]
ratio = 1.5
ceiling_s = 30
[u1.supports_python_s]
ratio = 0.9
ceiling_s = 20
[u1.coverage_s]
ratio = 1.0
ceiling_s = 20
"""
    report = _report()
    report['slices']['supports'] = {'slicer_s': 11.0, 'python_s': 6.0}
    report['coverage'] = {'elapsed_s': 3.5, 'checked': True}
    path = tmp_path / 'u1.json'
    path.write_text(json.dumps(report))
    budgets_path = tmp_path / 'budgets.toml'
    budgets_path.write_text(extra_budgets)
    assert check_budget.main([str(path), '--budgets', str(budgets_path)]) == 0

    report['coverage']['checked'] = False  # a fast check that reached no verdict is not a measurement (#2230)
    path.write_text(json.dumps(report))
    assert check_budget.main([str(path), '--budgets', str(budgets_path)]) == 1

    report['coverage'] = {'elapsed_s': 12.0, 'checked': True}
    path.write_text(json.dumps(report))
    assert check_budget.main([str(path), '--budgets', str(budgets_path)]) == 1

    del report['slices']['supports']
    path.write_text(json.dumps(report))
    assert check_budget.main([str(path), '--budgets', str(budgets_path)]) == 1


def test_choice_to_ready_uses_the_copies_span_when_the_run_asked_for_copies():
    assert check_budget.choice_to_ready({'copies_to_ready_s': 40.0}) == (40.0, None)


def test_choice_to_ready_falls_back_to_slicing_prompt_to_ready_for_a_multi_color_job():
    report = {'copies_to_ready_s': None, 'questions': [
        {'t': 10.0, 'question': 'Choose the colors'},
        {'t': 12.5, 'question': 'Slicing. Press Stop to cancel.'},
        {'t': 70.0, 'question': 'Ready to slice · Final print colors'}]}
    assert check_budget.choice_to_ready(report) == (57.5, None)


def test_choice_to_ready_without_either_span_fails(tmp_path):
    report = _report()
    report['copies_to_ready_s'] = None
    report['questions'] = [{'t': 1.0, 'question': 'Choose the colors'}]
    code, text = _check(tmp_path, report)
    assert code == 1
    assert 'copies_to_ready_s missing' in text


def test_a_reversed_span_fails_instead_of_passing(tmp_path):
    """audit_done before source_checked gives a negative audit, which is under every upper bound (#2153 review)."""
    code, text = _check(tmp_path, _report(audit=-8.0))
    assert code == 1
    assert 'audit is negative (-8 s): its end comes before its start' in text


@pytest.mark.parametrize('bad', [float('nan'), float('inf'), -1.0])
def test_non_finite_or_negative_measurements_fail(tmp_path, bad):
    code, text = _check(tmp_path, _report(python=bad))
    assert code == 1
    assert 'python_s is' in text


@pytest.mark.parametrize('bad', [float('nan'), float('inf')])
def test_a_non_finite_stage_time_fails(tmp_path, bad):
    report = _report()
    report['timing_stages'][1]['t'] = bad  # audit_done
    code, text = _check(tmp_path, report)
    assert code == 1
    assert 'stage audit_done has no finite time' in text


@pytest.mark.parametrize('bad', [float('nan'), float('inf'), True])
def test_a_non_finite_slicer_time_fails(tmp_path, bad):
    code, text = _check(tmp_path, _report(slicer=bad))
    assert code == 1
    assert 'slicer_s missing' in text


def test_a_negative_choice_to_ready_fails(tmp_path):
    report = _report()
    report['copies_to_ready_s'] = -5.0
    code, text = _check(tmp_path, report)
    assert code == 1
    assert 'choice_to_ready_s is negative' in text
