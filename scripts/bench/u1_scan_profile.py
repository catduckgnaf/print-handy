#!/usr/bin/env python3
"""Same-file U1 G-code scan profile (#2195), for CI only.

Builds one synthetic native U1 plate of about --mb megabytes (the issue's plate was 57,449,468 bytes)
from the sanitized fixture tests/printers/fixtures/u1_native/single_filament_t0_orca251.gcode, then
times each check of the guard and of offline verification on that one file, cold (the last-parsed
caches are reset before each), and counts whole-file reads in verify_gcode_offline.
Prints one JSON object. Run it once per checkout of print_handy/ so base and head see the same file.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(os.environ.get('GITHUB_WORKSPACE') or Path(__file__).resolve().parents[2])
sys.path.insert(0, str(ROOT))
FIXTURE = ROOT / 'tests' / 'printers' / 'fixtures' / 'u1_native' / 'single_filament_t0_orca251.gcode'


def build(path, mb):
    lines = FIXTURE.read_text().splitlines(keepends=True)
    first = next(i for i, ln in enumerate(lines) if ln.startswith('G1 X150.113'))
    end = next(i for i, ln in enumerate(lines) if ln.startswith('PRINT_END'))
    head, body, tail = ''.join(lines[:first]), ''.join(lines[first:end]), ''.join(lines[end:])
    reps = max(1, int(mb * 1_000_000 // len(body)))
    with open(path, 'w') as f:
        f.write(head)
        for _ in range(reps):
            f.write(body)
        f.write(tail)
    return reps


def state():
    return {'nozzle': {'diameter_mm': 0.4, 'type': 'stock'}, 'spool': {'material': 'PLA'},
            'filament_slots': {'1': {'material': 'PLA'}},
            'temps_c': {'nozzle': 220, 'bed': 55}, 'bed_mm': [270, 270], 'max_print_height_mm': 270,
            'axis_limits_mm': {'x': [0, 270], 'y': [0, 270], 'z': [0, 270]}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mb', type=float, default=57.4)
    ap.add_argument('--label', default='run')
    args = ap.parse_args()
    work = Path(tempfile.mkdtemp(prefix='u1scan-'))
    os.environ.setdefault('PRINT_HANDY_BOUNDS_CACHE', str(work / 'bounds-cache'))
    gcode = work / 'plate_1.gcode'
    reps = build(gcode, args.mb)
    from print_handy import printers, settings
    from print_handy.printers import job_checks
    from print_handy.printers.snapmaker import guard, startup
    from print_handy.gcode import verify
    from print_handy.gcode.bounds import cached_motion_bounds
    from print_handy.core import slice_guard

    cfg = settings.load(local=False, environ={'PRINT_HANDY__PRINTER__MODEL': 'snapmaker.u1',
                                              'PRINT_HANDY__PATHS__STATE_HOME': str(work / 'state')})
    adapter, st = printers.get('snapmaker.u1', cfg), state()
    t0 = time.perf_counter()
    text = gcode.read_text()
    out = {'label': args.label, 'bytes': gcode.stat().st_size, 'lines': text.count('\n'), 'body_repeats': reps,
           'native_kernel': startup._load_native() is not None, 'checks_s': {}, 'errors': {}}
    out['checks_s']['read_and_decode'] = round(time.perf_counter() - t0, 3)

    def cold():
        startup._last_parsed = None
        startup._last_native = None

    def timed(name, fn):
        cold()
        t = time.perf_counter()
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - a refusal still has a cost worth reporting
            out['errors'][name] = f'{type(exc).__name__}: {str(exc)[:160]}'
        out['checks_s'][name] = round(time.perf_counter() - t, 3)

    timed('plain_line_scan_baseline', lambda: sum(1 for _ in text.splitlines()))
    timed('guard.native_guard_scan', lambda: startup._native_guard_scan(text, guard.FOREIGN_MARKERS, guard._HEATER_COMMANDS))
    timed('startup.native_problems', lambda: startup.native_problems(text, adapter, st))
    timed('job_checks.nozzle_problems', lambda: job_checks.nozzle_problems(text, st))
    timed('job_checks.material_problems', lambda: job_checks.material_problems(text, st))
    timed('job_checks.temperature_problems', lambda: job_checks.temperature_problems(text, st))
    timed('guard.gcode_problems_total', lambda: guard.gcode_problems(text, adapter, st))
    timed('guard.unverified_facts', lambda: guard.unverified_facts(text, adapter, st))
    timed('slice_guard.scan_gcode', lambda: slice_guard.scan_gcode(text))
    timed('bounds.cached_motion_bounds_cold', lambda: cached_motion_bounds(text.encode(), text))
    timed('verify._gcode_tools', lambda: verify._gcode_tools(text))

    reads = []
    real = Path.read_bytes
    Path.read_bytes = lambda self: (reads.append(str(self)), real(self))[1]
    try:
        timed('verify_gcode_offline_total',
              lambda: verify.verify_gcode_offline(gcode, st, adapter, recorded_temps={'nozzle': 220, 'bed': 55}))
    finally:
        Path.read_bytes = real
    out['verify_gcode_offline_whole_file_reads'] = sum(1 for r in reads if r.endswith('plate_1.gcode'))
    print(json.dumps(out, indent=1))


if __name__ == '__main__':
    main()
