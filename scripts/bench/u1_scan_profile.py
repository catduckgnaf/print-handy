#!/usr/bin/env python3
"""CI-only timings for a generated single-tool U1 plate; no archive inputs."""
from __future__ import annotations

import argparse
import json
import os
import socket
import tempfile
from pathlib import Path
from time import perf_counter
from unittest.mock import patch


TEMPS = {"nozzle": 220, "bed": 55}
STATE = {"nozzle": {"diameter_mm": 0.4, "type": "brass"},
         "spool": {"material": "PLA"}, "temps_c": TEMPS,
         "bed_mm": [270, 270], "max_print_height_mm": 270,
         "axis_limits_mm": {axis: [0, 270] for axis in "xyz"}}


def generate(path, size):
    # Homed as a U1 start homes (X and Y before the head, Z before the first move), or the guard refuses it.
    header = b"PRINT_START\nG90\nM190 S55\nG28 X Y\nT0\nM109 S220\nG28 Z\nM83\n"
    layer = (b"; CHANGE_LAYER\nG1 X100.125 Y100.875 Z0.2 E0.02\n"
             b"G1 X101.125 Y100.875 E0.02\nG1 X101.125 Y101.875 E0.02\n"
             b"G1 X100.125 Y101.875 E0.02\nG1 X100.125 Y100.875 E0.02\n")
    footer = (b"PRINT_END\n; nozzle_diameter = 0.4\n; filament_type = PLA\n"
              b"; nozzle_temperature = 220\n; nozzle_temperature_initial_layer = 220\n"
              b"; hot_plate_temp = 55\n; hot_plate_temp_initial_layer = 55\n")
    count = (size - len(header) - len(footer)) // len(layer)
    path.write_bytes(header + layer * count + footer)


def forbidden(*args, **kwargs):
    raise AssertionError("network access is forbidden in the U1 scan benchmark")


def profile(work, args):
    os.environ["PRINT_HANDY_BOUNDS_CACHE"] = str(work / "bounds-cache")
    from print_handy import core, printers, settings

    if args.extension_dir:
        core.__path__.append(args.extension_dir)
    from print_handy.core import slice_guard
    from print_handy.gcode import verify
    from print_handy.gcode.bounds import cached_motion_bounds
    from print_handy.printers import job_checks
    from print_handy.printers.snapmaker import guard, startup

    config = settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": "snapmaker.u1",
                                                 "PRINT_HANDY__PATHS__STATE_HOME": str(work / "state")})
    adapter = printers.get("snapmaker.u1", config)
    native = startup._native_guard_scan("T0\n", guard.FOREIGN_MARKERS, guard._HEATER_COMMANDS)
    if (native is not None) != (args.impl == "native"):
        raise AssertionError("wrong U1 guard backend selected")
    plate = work / "synthetic.gcode"
    generate(plate, 57_449_468)
    text = plate.read_text(encoding="ascii")
    seconds = {}

    def timed(name, fn, *argv, **kwargs):
        start = perf_counter()
        result = fn(*argv, **kwargs)
        seconds[name] = perf_counter() - start
        return result

    def reported(name, fn):
        def run(*argv, **kwargs):
            start = perf_counter()
            try:
                return fn(*argv, **kwargs)
            finally:
                seconds[name] = seconds.get(name, 0.0) + perf_counter() - start
        return run

    reads = 0
    old_read = Path.read_bytes

    def counted_read(path):
        nonlocal reads
        reads += path == plate
        return old_read(path)

    # Count only full-plate calls to the six legacy temperature regex searches.
    full_searches = 0

    def counted(fn):
        def run(source, *argv):
            nonlocal full_searches
            full_searches += len(source) == len(text)
            return fn(source, *argv)
        return run

    timed("plain_splitlines", text.splitlines)
    timed("slice_guard.scan_gcode", slice_guard.scan_gcode, text)
    with (patch.object(Path, "read_bytes", counted_read),
          patch.object(job_checks, "_commands", counted(job_checks._commands)),
          patch.object(job_checks, "_macro_args", counted(job_checks._macro_args)),
          patch.object(startup, "_native_guard_scan", reported("native_marker_heater_scan", startup._native_guard_scan)),
          patch.object(startup, "native_problems", reported("native_startup", startup.native_problems)),
          patch.object(job_checks, "temperature_problems", reported("recorded_temperature", job_checks.temperature_problems)),
          patch.object(job_checks, "nozzle_problems", reported("recorded_nozzle", job_checks.nozzle_problems)),
          patch.object(job_checks, "material_problems", reported("recorded_material", job_checks.material_problems)),
          patch.object(verify, "_gcode_tools", reported("verify_tools", verify._gcode_tools)),
          patch.object(verify, "cached_motion_bounds", reported("verify_motion_bounds", cached_motion_bounds))):
        problems = timed("guard", adapter.gcode_problems, text, STATE)
        if problems:
            raise AssertionError(f"synthetic plate failed guard: {problems}")
        result = timed("verify_after_guard", verify.verify_gcode_offline, plate, STATE, adapter, recorded_temps=TEMPS)
        if result.get("offline") is not True or "bounds_mm" not in result:
            raise AssertionError("synthetic plate did not complete U1 offline verification")

    ratio = (seconds["guard"] + seconds["verify_after_guard"]) / seconds["plain_splitlines"]
    print(json.dumps({"label": args.label, "backend": args.impl, "bytes": plate.stat().st_size,
                      "verify_reads": reads, "legacy_full_temperature_searches": full_searches,
                      "guard_plus_verify_over_line_scan": round(ratio, 2),
                      "seconds": {k: round(v, 4) for k, v in seconds.items()}}, sort_keys=True), flush=True)
    if args.enforce and (reads != 1 or full_searches != 0 or (args.impl == "native" and ratio > 25)):
        raise AssertionError("U1 scan work or native timing budget exceeded")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--impl", required=True, choices=("native", "python"))
    parser.add_argument("--label", required=True)
    parser.add_argument("--extension-dir")
    parser.add_argument("--enforce", action="store_true")
    args = parser.parse_args()
    os.environ["PRINT_HANDY_BOUNDS_IMPL"] = args.impl
    with (tempfile.TemporaryDirectory(prefix="u1-scan-") as temp,
          patch.object(socket.socket, "connect", forbidden),
          patch.object(socket.socket, "connect_ex", forbidden),
          patch.object(socket, "getaddrinfo", forbidden)):
        profile(Path(temp), args)


if __name__ == "__main__":
    main()
