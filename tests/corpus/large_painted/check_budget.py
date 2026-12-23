"""Check elf_ready_bench reports against the large painted slice budgets (#2147).

    python -m tests.corpus.large_painted.check_budget u1.json ad5x.json \\
        --budgets tests/corpus/large_painted/budgets.toml [--summary FILE]

A report is named by its file stem (``u1.json`` -> ``u1``) or by ``label=path``; the label picks the
budgets.toml table. A stage passes when ``value <= ratio * slicer_s`` and ``value <= ceiling_s``, with
``slicer_s`` the same run's Orca time. Prints a markdown table and appends it to ``--summary``.

Exit 0: every stage within budget. Exit 1: a breach, a missing stage, a missing slicer_s, a run that never
reached Ready or a report error. Exit 2: unreadable input (a missing report, bad JSON or TOML, no budget
table for a label, a budget without a numeric ratio and ceiling_s, an unknown stage).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import tomllib
from pathlib import Path

NEEDS_2149 = 'the slice wrote no row; needs #2149'
# stage -> (start row, end row, who writes them) for spans read from timing_stages
SPANS = {'audit': ('source_checked', 'audit_done', 'the intake wrote no row'),
         'inventory': ('slice_start', 'inventory_done', NEEDS_2149)}
REPORT_KEYS = {'total': 'link_to_ready_s'}
STAGES = ('audit', 'inventory', 'python_s', 'printer_guard_s', 'supports_slicer_s',
          'supports_python_s', 'coverage_s', 'choice_to_ready_s', 'total')


def _question_t(report, prefix):
    """Time of the first question posted to the fake chat whose text starts with ``prefix`` (any case)."""
    for q in report.get('questions') or []:
        if str(q.get('question') or '').lower().startswith(prefix) and isinstance(q.get('t'), (int, float)):
            return q['t']
    return None


def choice_to_ready(report):
    """(seconds, None) or (None, why): the last answer -> the Ready question.

    The bench's copies_to_ready_s when the run asked "How many copies?". A multi-color per-part job never
    asks it, so then the span runs from the first "Slicing." status prompt (posted right after the last
    answer, the color plan) to the Ready question; both times come from the report's ``questions``.
    """
    value = report.get('copies_to_ready_s')
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value, None
    slicing = _question_t(report, 'slicing.')
    if slicing is None:
        slicing = _question_t(report, 'colors for these parts:')
    if slicing is None:
        slicing = _question_t(report, 'same colors as last time')
    ready = _question_t(report, 'ready to slice')
    if slicing is None or ready is None:
        what = ' and '.join(n for n, t in (('a "Slicing." prompt', slicing), ('the Ready question', ready))
                            if t is None)
        return None, f'copies_to_ready_s missing and the report has no {what} in questions'
    return round(ready - slicing, 3), None


class BadInput(Exception):
    """Input the checker cannot judge (exit 2)."""


def budget_s(ratio, slicer_s):
    """The ratio budget in seconds: ratio x the run's Orca time."""
    return round(ratio * slicer_s, 3)


def _stage_t(report, name):
    """Time of the first-slice row ``name`` (rows of the supports variant carry a variant key)."""
    for row in report.get('timing_stages') or []:
        if row.get('stage') == name and not row.get('variant'):
            return row.get('t')
    return None


def _first(report):
    return (report.get('slices') or {}).get('first') or {}


def _number(value):
    """A real, finite number (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def measure(report, stage):
    """(seconds, None) or (None, why it is missing or unusable).

    Only a finite, non-negative duration is a measurement. A negative, NaN or infinite value (a reversed span,
    a bad clock, a corrupt report) would pass both upper bounds, so it fails here instead (#2153 review).
    """
    value, why = _raw_measure(report, stage)
    if why:
        return None, why
    if _number(value) is None:
        return None, f'{stage} is not a finite number ({value!r})'
    if value < 0:
        return None, f'{stage} is negative ({value:g} s): its end comes before its start'
    return value, None


def _raw_measure(report, stage):
    if stage in SPANS:
        start, end, who = SPANS[stage]
        for name in (start, end):
            t = _stage_t(report, name)
            if t is None:
                return None, f'stage {name} missing: {who}'
            if _number(t) is None:
                return None, f'stage {name} has no finite time ({t!r})'
        return round(_stage_t(report, end) - _stage_t(report, start), 3), None
    if stage == 'choice_to_ready_s':
        return choice_to_ready(report)
    if stage in REPORT_KEYS:
        value = report.get(REPORT_KEYS[stage])
        return (value, None) if isinstance(value, (int, float)) else (None, f'{REPORT_KEYS[stage]} missing')
    first = _first(report)
    if stage == 'python_s':
        value = first.get('python_s')
        return (value, None) if isinstance(value, (int, float)) else (
            None, f'stage python_overhead missing: {NEEDS_2149}')
    if stage == 'printer_guard_s':
        value = first.get('printer_guard_s')
        if value is None:
            value = (first.get('python_subphases_s') or {}).get('printer_guard_s')
        return (value, None) if isinstance(value, (int, float)) else (
            None, f'stage printer_guard_s missing: {NEEDS_2149}')
    supports = (report.get('slices') or {}).get('supports') or {}
    if stage == 'supports_slicer_s':
        value = supports.get('slicer_s')
        return (value, None) if isinstance(value, (int, float)) else (
            None, 'supports slice slicer_s missing from report.slices.supports')
    if stage == 'supports_python_s':
        value = supports.get('python_s')
        return (value, None) if isinstance(value, (int, float)) else (
            None, 'supports slice python_s missing from report.slices.supports')
    if stage == 'coverage_s':
        if (report.get('coverage') or {}).get('checked') is not True:
            return None, 'the support coverage check did not reach a verdict (report.coverage.checked)'
        value = (report.get('coverage') or {}).get('elapsed_s')
        return (value, None) if isinstance(value, (int, float)) else (
            None, 'coverage elapsed_s missing from report.coverage')
    raise BadInput(f'unknown stage {stage!r} (known: {", ".join(STAGES)})')


def _row(label, stage, value=None, slicer_s=None, ratio_budget=None, ceiling=None, ok=False, note=''):
    return {'printer': label, 'stage': stage, 'value': value, 'slicer_s': slicer_s, 'ratio_budget': ratio_budget,
            'ceiling': ceiling, 'ok': ok, 'note': note}


def evaluate(label, report, budgets):
    """One row per check of one report against its budget table ({stage: {ratio, ceiling_s}})."""
    rows = []
    if report.get('error'):
        rows.append(_row(label, 'run', note=f"report error: {str(report['error'])[:200]}"))
    if not report.get('reached_ready'):
        rows.append(_row(label, 'run', note='the run never reached the Ready question'))
    slicer = _number(_first(report).get('slicer_s'))
    if slicer is None or slicer <= 0:
        slicer = None
        rows.append(_row(label, 'slicer_s', note=f'slicer_s missing: stage orca_finalize_done missing: {NEEDS_2149}'))
    for stage, budget in budgets.items():
        ratio, ceiling = (budget or {}).get('ratio'), (budget or {}).get('ceiling_s')
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in (ratio, ceiling)):
            raise BadInput(f'[{label}.{stage}] needs a positive numeric ratio and ceiling_s')
        value, missing = measure(report, stage)
        allowed = budget_s(ratio, slicer) if slicer is not None else None
        if missing:
            rows.append(_row(label, stage, None, slicer, allowed, ceiling, False, missing))
            continue
        notes = []
        if allowed is None:
            notes.append('no slicer_s to scale the ratio')
        elif value > allowed:
            notes.append(f'over {ratio:g} x slicer_s')
        if value > ceiling:
            notes.append(f'over the {ceiling:g} s ceiling')
        rows.append(_row(label, stage, value, slicer, allowed, ceiling, not notes, '; '.join(notes)))
    return rows


def _fmt(value):
    return 'missing' if value is None else f'{value:.2f}'


def table(rows):
    out = ['| printer | stage | value (s) | slicer_s | ratio budget (s) | ceiling (s) | verdict |',
           '|---|---|---|---|---|---|---|']
    for r in rows:
        verdict = 'PASS' if r['ok'] else 'FAIL' + (f": {r['note']}" if r['note'] else '')
        ceiling = '' if r['ceiling'] is None else f"{r['ceiling']:g}"
        out.append(f"| {r['printer']} | {r['stage']} | {_fmt(r['value'])} | {_fmt(r['slicer_s'])} | "
                   f"{_fmt(r['ratio_budget'])} | {ceiling} | {verdict} |")
    return '\n'.join(out) + '\n'


def _load(spec):
    label, sep, path = spec.partition('=')
    if not sep:
        label, path = Path(spec).stem, spec
    try:
        return label, json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise BadInput(f'cannot read report {path}: {type(exc).__name__}: {exc}') from None


def run(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('reports', nargs='+', help='bench report JSON, as PATH (label = file stem) or LABEL=PATH')
    ap.add_argument('--budgets', required=True, help='budgets.toml')
    ap.add_argument('--summary', help='markdown file to append the table to (e.g. $GITHUB_STEP_SUMMARY)')
    args = ap.parse_args(argv)
    try:
        budgets = tomllib.loads(Path(args.budgets).read_text())
    except (OSError, ValueError) as exc:
        raise BadInput(f'cannot read budgets {args.budgets}: {type(exc).__name__}: {exc}') from None
    rows = []
    for spec in args.reports:
        label, report = _load(spec)
        if label not in budgets:
            raise BadInput(f'no [{label}] table in {args.budgets}')
        rows += evaluate(label, report, budgets[label])
    text = '## Large painted slice budget\n\n' + table(rows)
    failed = [r for r in rows if not r['ok']]
    text += f"\n{'FAIL' if failed else 'PASS'}: {len(rows) - len(failed)} of {len(rows)} checks within budget.\n"
    print(text)
    if args.summary:
        with open(args.summary, 'a', encoding='utf-8') as fh:
            fh.write(text + '\n')
    return 1 if failed else 0


def main(argv=None):
    try:
        return run(argv)
    except BadInput as exc:
        print(f'check_budget: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
