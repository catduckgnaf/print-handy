"""Report the two predeclared U1 pairs for #2217 without changing the budget gate.

A valid pair uses the historical `choice_to_ready_s` span on both revisions, with
an immediate acceptance of the same proposed colors. Report the Orca + Python
first-slice cost of both sides. A shortfall is evidence, not an invalid run.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from .check_budget import choice_to_ready

BASELINE = '2d841e9fd995d7ef9d1899a2c3cbe5c1e42f629f'  # parent of #2177
ORIGINAL_BAR_S = 14.6


def _prompt(report, prefix):
    return next((q for q in report['questions'] if q['question'].lower().startswith(prefix)), None)


def _measure(report, head, bench_exit):
    if bench_exit != 0 or report['head'] != head or not report['reached_ready'] or report['error']:
        raise ValueError('bench failed, did not reach Ready, or ran on the wrong revision')
    proposal = _prompt(report, 'colors for these parts:')
    if (report['copies'] != 1 or report['copies_to_ready_s'] is not None or not proposal
            or proposal['choices'][0] != 'Use these colors'
            or not any(q['question'] == proposal['question'] and q['picked'] == 0 for q in report['unmatched'])):
        raise ValueError('expected immediate acceptance of a fresh color proposal for one copy')
    start = _prompt(report, 'slicing.')
    ready = _prompt(report, 'ready to slice')
    if not start or not ready or not proposal['t'] <= start['t'] < ready['t']:
        raise ValueError('missing or inconsistent historical Slicing-to-Ready window')
    latency, _ = choice_to_ready(report)
    first = report['slices']['first']
    parts = (latency, first['slicer_s'], first['python_s'])
    if latency is None or not all(isinstance(n, (int, float)) and not isinstance(n, bool)
                                  and math.isfinite(n) and n > 0 for n in parts):
        raise ValueError('missing or invalid first-slice measurements')
    return latency, round(first['slicer_s'] + first['python_s'], 3), proposal['question']


def compare(root, head):
    rows = []
    for n in (1, 2):
        def read(label):
            stem = root / f'{label}-{n}'
            return json.loads(stem.with_suffix('.json').read_text()), int(stem.with_suffix('.exit').read_text())

        baseline, baseline_exit = read('baseline-u1')
        current, current_exit = read('u1')
        before, old_slice, old_proposal = _measure(baseline, BASELINE, baseline_exit)
        after, new_slice, new_proposal = _measure(current, head, current_exit)
        if (baseline['source_sha256'] != current['source_sha256'] or baseline['selection'] != current['selection']
                or old_proposal != new_proposal):
            raise ValueError(f'pair {n}: input model or color proposal differs')
        gain = round(before - after, 3)
        target = max(ORIGINAL_BAR_S, new_slice)
        adopted = any(r.get('stage') == 'speculative_first_adopted' for r in current['timing_stages'])
        rows.append((n, before, after, gain, old_slice, new_slice, target, adopted, adopted and gain >= target))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reports', type=Path)
    parser.add_argument('--head', required=True)
    parser.add_argument('--run-url', required=True)
    parser.add_argument('--summary', type=Path, required=True)
    args = parser.parse_args(argv)
    lines = ['## #2217 paired real-Orca evidence (U1)', '',
             f'Baseline `{BASELINE}` · Head `{args.head}` · [CI run]({args.run_url})', '']
    status = 0
    try:
        rows = compare(args.reports, args.head)
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        lines.append(f'Invalid evidence: {exc}')
        status = 1
    else:
        lines += ['| Pair | Baseline choice (s) | Head choice (s) | Gain (s) | Baseline first slice (s) | '
                  'Head first slice (s) | Required gain (s) | Adopted | Bar cleared |',
                  '| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |']
        for n, before, after, gain, old_slice, new_slice, target, adopted, passed in rows:
            lines.append(f'| {n} | {before:.3f} | {after:.3f} | {gain:.3f} | {old_slice:.3f} | '
                         f'{new_slice:.3f} | {target:.3f} | {adopted} | {passed} |')
        lines += ['', 'Both pairs cleared the bar.' if all(row[-1] for row in rows) else
                  'Acceptance bar not demonstrated. Budget success does not imply a latency win.']
    output = '\n'.join(lines) + '\n'
    print(output)
    (args.reports / 'paired-choice.md').write_text(output)
    with args.summary.open('a') as summary:
        summary.write(output)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
