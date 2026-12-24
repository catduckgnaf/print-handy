"""The modeled-support note of the Ready question is read off the event loop.

It parses the whole model, so on the loop it stopped every chat meanwhile. These tests check where
and when it runs and that the question reads the same, never how long it takes.
"""
import threading

from print_handy.core import modeled_supports, prepared_intake
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from tests.bound_names import setattr_bound
from .test_intake_support_precheck import V12_FIXTURE, _copy, _warning_slice, env, run_flow  # noqa: F401


def _supports_question(adapter):
    return next(q['question'] for q in adapter.questions
                if any('without supports' in choice for choice in q['choices'] or []))


def test_modeled_support_note_is_read_off_the_loop_before_the_estimates(env, monkeypatch):  # noqa: F811
    """Off the loop thread, once per question, and before the background slices' numbers are read.

    Awaiting it between those numbers and the spool lines would let a slice finish in between, so
    one question could say "still slicing" next to that slice's own spool use.
    """
    setattr_bound(monkeypatch, jobs_slice, 'slice_job', _warning_slice(env))
    steps, threads = [], []
    estimate = prepared_intake._variant_estimate_str

    def describe(path):
        steps.append('note')
        threads.append(threading.current_thread())
        return []

    def counted(*args, **kwargs):
        steps.append('estimate')
        return estimate(*args, **kwargs)

    monkeypatch.setattr(modeled_supports, 'safe_describe', describe)
    monkeypatch.setattr(prepared_intake, '_variant_estimate_str', counted)
    # One color, slot 1, then the first choice of the supports question.
    _adapter, _result, receipt = run_flow(env, [2, 0, 0])

    # run_flow runs the loop on this thread.
    assert threads and threading.current_thread() not in threads
    assert steps == ['note', 'estimate', 'estimate']
    assert receipt['status'] == 'STARTED'


def test_modeled_support_note_keeps_its_text_and_place(env, monkeypatch):  # noqa: F811
    """The real note for a file with modeled supports, right after the two slice choices' lines."""
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(V12_FIXTURE, dest))
    expected = modeled_supports.safe_describe(V12_FIXTURE)
    assert expected
    # The last pick is Cancel at the question after the slice.
    adapter, _result, _receipt = run_flow(env, [2, 0, 3, 3])
    lines = _supports_question(adapter).splitlines()
    start = lines.index(expected[0])
    assert lines[start:start + len(expected)] == expected
    assert lines[start - 1].startswith('- Slice and print with supports')
    assert 'gap to the build plate' in '\n'.join(lines[start + len(expected):])
