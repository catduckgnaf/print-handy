"""Report how far the intake overlap (#2167) moved the first question on the large painted bench (#2230).

The bar: the time from ``source_checked`` to the first question drops by at least the support clearance
time, in two runs. The change is one commit, so the pair is that commit and its parent, both frozen: later
work also shortened this span (the native mesh read of #2168), and comparing today's head with the parent
would credit that to the overlap. A head leg is reported beside each pair for context and is never judged.

    python -m tests.corpus.large_painted.compare_first_question DIR --head SHA --run-url URL --summary FILE

``DIR`` holds ``before-N``, ``after-N`` and ``head-N`` ``.json`` reports of scripts/bench/elf_ready_bench.py
and their ``.exit`` files, N = 1 and 2, all from one runner with fresh state per leg. The clearance time is
the ``before`` leg's own: "Checking support clearance." posted -> ``inspection_done``, when the step still
ran alone. Exit 0: valid evidence, whether or not the bar is cleared. Exit 1: invalid evidence.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .check_budget import _number, _stage_t

BEFORE = 'bf98587cbb8422993a1ff9254206dba0e4dad4e6'  # parent of #2176
AFTER = '0993881209e6041f37b62ebc056c19b18e3f520c'  # #2176, the overlap of #2167
CLEARANCE_PROMPT = 'checking support clearance.'
PAIRS = (1, 2)


def _span(report, start, end):
    a, b = _number(_stage_t(report, start)), _number(_stage_t(report, end))
    if a is None or b is None or b <= a:
        raise ValueError(f'missing or reversed {start} -> {end}')
    return round(b - a, 3)


def first_question_s(report):
    """Seconds from ``source_checked`` to the first question."""
    return _span(report, 'source_checked', 'first_question_posted')


def clearance_s(report):
    """Seconds the support clearance step took on a revision that runs it alone, after the audit."""
    asked = next((q['t'] for q in report['questions'] if q['question'].lower().startswith(CLEARANCE_PROMPT)), None)
    started, done = _number(report['started_epoch']), _number(_stage_t(report, 'inspection_done'))
    if _number(asked) is None or started is None or done is None or done <= started + asked:
        raise ValueError('no serial support clearance step in the baseline report')
    return round(done - started - asked, 3)


def _asked(report, prompt):
    asked = next((q['t'] for q in report['questions'] if q['question'].lower().startswith(prompt)), None)
    if _number(asked) is None:
        raise ValueError(f'no {prompt!r} prompt')
    return asked


def context(report):
    """(audit, audit -> first question, source_checked -> "Slicing."): where the span goes. Never judged.

    The overlapped steps share the runner's CPUs with the audit, so the time they take off the end of the
    span can come back as a slower audit. The slice starts at "Slicing.", once the fit check, which the
    overlap also moved, is done.
    """
    checked = _number(_stage_t(report, 'source_checked')) - _number(report['started_epoch'])
    return (_span(report, 'source_checked', 'audit_done'), _span(report, 'audit_done', 'first_question_posted'),
            round(_asked(report, 'slicing.') - checked, 3))


def _read(root, name, revision):
    report = json.loads((root / f'{name}.json').read_text())
    bench_exit = int((root / f'{name}.exit').read_text())
    if bench_exit != 0 or report['head'] != revision or not report['reached_ready'] or report['error']:
        raise ValueError(f'{name}: bench failed, did not reach Ready, or ran on the wrong revision')
    return report


def compare(root, head):
    """One row per pair: (n, before, after, drop, clearance, head's own time, bar cleared)."""
    rows = []
    for n in PAIRS:
        before = _read(root, f'before-{n}', BEFORE)
        after = _read(root, f'after-{n}', AFTER)
        current = _read(root, f'head-{n}', head)
        if len({report['source_sha256'] for report in (before, after, current)}) != 1:
            raise ValueError(f'pair {n}: the legs read different models')
        old, new, clearance = first_question_s(before), first_question_s(after), clearance_s(before)
        drop = round(old - new, 3)
        rows.append((n, old, new, drop, clearance, first_question_s(current), drop >= clearance))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('reports', type=Path)
    parser.add_argument('--head', required=True)
    parser.add_argument('--run-url', required=True)
    parser.add_argument('--summary', type=Path, required=True)
    args = parser.parse_args(argv)
    lines = ['## #2167 source checked to first question (U1, real Orca bench)', '',
             f'Before `{BEFORE}` · After `{AFTER}` · Head `{args.head}` · [CI run]({args.run_url})', '']
    status = 0
    try:
        rows = compare(args.reports, args.head)
        parts = [(f'{leg}-{n}', context(json.loads((args.reports / f'{leg}-{n}.json').read_text())))
                 for n in PAIRS for leg in ('before', 'after', 'head')]
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        lines.append(f'Invalid evidence: {exc}')
        status = 1
    else:
        lines += ['| Pair | Before (s) | After (s) | Drop (s) | Required drop: clearance (s) | Bar cleared | '
                  'Head, context only (s) |', '| --- | ---: | ---: | ---: | ---: | --- | ---: |']
        for n, old, new, drop, clearance, current, passed in rows:
            lines.append(f'| {n} | {old:.3f} | {new:.3f} | {drop:.3f} | {clearance:.3f} | {passed} | {current:.3f} |')
        lines += ['', 'Both pairs cleared the bar.' if all(row[-1] for row in rows) else
                  'Acceptance bar not demonstrated.', '', 'Context, not judged:', '',
                  '| Leg | Audit (s) | Audit to first question (s) | Source checked to "Slicing." (s) |',
                  '| --- | ---: | ---: | ---: |']
        for name, values in parts:
            lines.append(f'| {name} | ' + ' | '.join(f'{value:.3f}' for value in values) + ' |')
    output = '\n'.join(lines) + '\n'
    print(output)
    (args.reports / 'first-question.md').write_text(output)
    with args.summary.open('a') as summary:
        summary.write(output)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
