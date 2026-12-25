"""Report how much sooner the first question comes today than before the intake overlap (#2330).

``compare_first_question.py`` judges the overlap of #2167 alone, on two frozen commits. That result stays as
it is: the overlap missed its bar, and nothing merged later can change it. This report judges the wait a
person feels instead: this head against the same frozen baseline. All work since the baseline counts here,
so a cleared bar says nothing about the overlap.

The bar has the same size: the time from ``source_checked`` to the first question drops by at least the
baseline's own support clearance time, in both pairs.

    python -m tests.corpus.large_painted.compare_first_wait DIR --head SHA --run-url URL --summary FILE

``DIR`` is the folder ``compare_first_question`` reads; only its ``before-N`` and ``head-N`` legs are used.
A leg is refused for the same reasons as there. Exit 0: valid evidence, whether or not the bar is cleared.
Exit 1: invalid evidence.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from .compare_first_question import BEFORE, PAIRS, _read, clearance_s, first_question_s


def compare(root, head):
    """One row per pair: (n, before, head's time, drop, clearance, bar cleared)."""
    rows = []
    for n in PAIRS:
        before, current = _read(root, f'before-{n}', BEFORE), _read(root, f'head-{n}', head)
        if before['source_sha256'] != current['source_sha256']:
            raise ValueError(f'pair {n}: the legs read different models')
        old, new, clearance = first_question_s(before), first_question_s(current), clearance_s(before)
        drop = round(old - new, 3)
        rows.append((n, old, new, drop, clearance, drop >= clearance))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('reports', type=Path)
    parser.add_argument('--head', required=True)
    parser.add_argument('--run-url', required=True)
    parser.add_argument('--summary', type=Path, required=True)
    args = parser.parse_args(argv)
    lines = ['## #2330 wait for the first question, this head against the baseline (U1, real Orca bench)', '',
             f'Baseline `{BEFORE}` · Head `{args.head}` · [CI run]({args.run_url})', '']
    status = 0
    try:
        rows = compare(args.reports, args.head)
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        lines.append(f'Invalid evidence: {exc}')
        status = 1
    else:
        lines += ['| Pair | Baseline (s) | Head (s) | Drop (s) | Required drop: clearance (s) | Bar cleared |',
                  '| --- | ---: | ---: | ---: | ---: | --- |']
        for n, old, new, drop, clearance, passed in rows:
            lines.append(f'| {n} | {old:.3f} | {new:.3f} | {drop:.3f} | {clearance:.3f} | {passed} |')
        lines += ['', 'Both pairs cleared the bar.' if all(row[-1] for row in rows) else
                  'Acceptance bar not demonstrated.', '',
                  'This counts all work since the baseline. The overlap of #2167 is judged on its own, in the '
                  'frozen comparison.']
    output = '\n'.join(lines) + '\n'
    print(output)
    (args.reports / 'first-wait.md').write_text(output)
    with args.summary.open('a') as summary:
        summary.write(output)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
