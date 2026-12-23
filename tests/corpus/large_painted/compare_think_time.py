"""Report "Use these colors" -> Ready against how long the person looked at the proposal (#2165, #2230).

The early first slice of #2177 runs while the color question is on screen. The gate's own pair
(compare_choice.py) answers at once, so there it has nothing to overlap; that comparison and its bar are
unchanged. This one repeats the pair, the same two revisions on one runner, at each predeclared think time.
The 0 s rows are the instant answer again. The required gain is compare_choice's: the head's own first
slice (Orca + Python), at least the 14.6 s the issue cited. Every row is reported, cleared or not.

    python -m tests.corpus.large_painted.compare_think_time DIR --head SHA --run-url URL --summary FILE

``DIR`` holds ``baseline-thinkT-N`` and ``head-thinkT-N`` reports of scripts/bench/elf_ready_bench.py run with
``--think T`` and their ``.exit`` files. The span is the bench's ``colors_accepted_to_ready_s``: the whole wait
after the press, so it also holds a bed fit check that is still running. Exit 0: valid evidence, whether or
not a bar is cleared. Exit 1: invalid evidence.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .check_budget import _number
from .compare_choice import BASELINE, ORIGINAL_BAR_S

THINK_S = (0, 10, 40)
PAIRS = (1, 2)


def _read(root, name, revision, think):
    """(accepted -> Ready, first slice, adopted, model digest) of one leg."""
    report = json.loads((root / f'{name}.json').read_text())
    bench_exit = int((root / f'{name}.exit').read_text())
    if bench_exit != 0 or report['head'] != revision or not report['reached_ready'] or report['error']:
        raise ValueError(f'{name}: bench failed, did not reach Ready, or ran on the wrong revision')
    if report['think_s'] != think:
        raise ValueError(f"{name}: the colors were accepted after {report['think_s']} s, not {think} s")
    first = report['slices']['first']
    values = [_number(v) for v in (report['colors_accepted_to_ready_s'], first['slicer_s'], first['python_s'])]
    if any(v is None or v <= 0 for v in values):
        raise ValueError(f'{name}: missing or invalid measurements')
    adopted = any(row.get('stage') == 'speculative_first_adopted' for row in report['timing_stages'])
    return values[0], round(values[1] + values[2], 3), adopted, report['source_sha256']


def compare(root, head):
    """One row per think time and pair: (think, n, before, after, gain, head slice, required, adopted, cleared)."""
    rows = []
    for think in THINK_S:
        for n in PAIRS:
            before, _slice, _adopted, model = _read(root, f'baseline-think{think}-{n}', BASELINE, think)
            after, head_slice, adopted, head_model = _read(root, f'head-think{think}-{n}', head, think)
            if model != head_model:
                raise ValueError(f'think {think} pair {n}: the legs read different models')
            gain, required = round(before - after, 3), max(ORIGINAL_BAR_S, head_slice)
            rows.append((think, n, before, after, gain, head_slice, required, adopted, adopted and gain >= required))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('reports', type=Path)
    parser.add_argument('--head', required=True)
    parser.add_argument('--run-url', required=True)
    parser.add_argument('--summary', type=Path, required=True)
    args = parser.parse_args(argv)
    lines = ['## #2165 colors accepted to Ready by think time (U1, real Orca bench)', '',
             f'Baseline `{BASELINE}` · Head `{args.head}` · [CI run]({args.run_url})', '']
    status = 0
    try:
        rows = compare(args.reports, args.head)
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        lines.append(f'Invalid evidence: {exc}')
        status = 1
    else:
        lines += ['| Think time (s) | Pair | Baseline (s) | Head (s) | Gain (s) | Head first slice (s) | '
                  'One slice, required (s) | Adopted | One slice sooner |',
                  '| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |']
        for think, n, before, after, gain, head_slice, required, adopted, cleared in rows:
            lines.append(f'| {think} | {n} | {before:.3f} | {after:.3f} | {gain:.3f} | {head_slice:.3f} | '
                         f'{required:.3f} | {adopted} | {cleared} |')
        lines += ['', 'The acceptance bar of #2165 is judged on the instant answer (0 s) by the CI budget job, '
                  'not by the longer think times here.']
    output = '\n'.join(lines) + '\n'
    print(output)
    (args.reports / 'think-time.md').write_text(output)
    with args.summary.open('a') as summary:
        summary.write(output)
    return status


if __name__ == '__main__':
    raise SystemExit(main())
