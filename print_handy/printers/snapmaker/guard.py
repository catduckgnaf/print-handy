"""Offline checks that keep foreign start code and over-limit temperatures off a U1.

A file in another start style is only checked for markers that belong to other
ecosystems and temperatures above the published limits; the guard does not claim
the remaining file is a valid U1 start. A file that uses the U1's native start
(bare PRINT_START or SM_PRINT_* lines) also gets the checks in ``startup`` and the homing
order check in ``start_order``.
"""
from __future__ import annotations

import re

from .. import job_checks
from . import start_order, startup

FOREIGN_MARKERS = ("START_PRINT", "CHANGE_ZCOLOR", "LOAD_ZOFFSET", "BED_MESH_CALIBRATE",
                   "BED_MESH_PROFILE", "SAVE_VARIABLE", "project_file")
_HEATER_COMMANDS = ("M104", "M109", "M140", "M190")
# Compiled once: it runs on every heater line of the file.
_TARGET = re.compile(rf"(?<![A-Za-z_])[SRsr]({startup._NUMBER})")


def _has_marker(text, marker):
    """A line starts with marker, in any case (Klipper matches names in any case)."""
    return re.search(rf"^[ \t]*{marker}\b", text, re.M | re.I) is not None


def _numbers(text, command):
    """Every S and R target of a command: M109 R and M190 R set a target too (and wait while cooling)."""
    # Klipper splits a classic command at each letter, so `M104T2S300` and `m104 s300` count too.
    lines = re.findall(rf"^[ \t]*{command}(?![0-9.])([^;\n]*)", text, re.M | re.I)
    return [float(v) for line in lines for v in _TARGET.findall(line)]


# The scan contains only facts about the text, not the printer or its state.
# Keep one immutable answer so guard and offline verification can share it.
_last_guard_scan = None


def _guard_scan(text):
    global _last_guard_scan
    setting = startup._bounds_impl_setting()
    cached = _last_guard_scan
    if (setting != "python" and not startup._native_broken and cached is not None
            and cached[1] == setting and cached[2] is startup._native_module
            and (cached[0] is text or cached[0] == text)):
        return cached[3]
    scanned = startup._native_guard_scan(text, FOREIGN_MARKERS, _HEATER_COMMANDS)
    if scanned is not None:
        answer = (tuple(scanned[0]), tuple(tuple(values) for values in scanned[1]))
        _last_guard_scan = (text, setting, startup._native_module, answer)
        return answer
    return None


def gcode_problems(text, adapter, state=None):
    fact = adapter.fact
    name = adapter.label
    problems = []
    # The U1's own start runs BED_MESH_CALIBRATE (its firmware defines it), so it is foreign only in a
    # file that does not use the native U1 start.
    native = startup.is_native(text)
    # The line-start searches below each read the whole file; the native scan (#2154) answers them all in
    # one pass, exactly as _has_marker and _numbers would. Without it (or for non-ASCII text), they run.
    scanned = _guard_scan(text)
    for index, marker in enumerate(FOREIGN_MARKERS):
        if native and marker == "BED_MESH_CALIBRATE":
            continue
        if scanned[0][index] if scanned is not None else _has_marker(text, marker):
            problems.append(f"{marker} is another printer ecosystem's start code; it is never sent to a {name}")
    hotend_max, bed_max = fact("max_hotend_c"), fact("max_bed_c")
    limits = (hotend_max, hotend_max, bed_max, bed_max)
    for index, (command, limit) in enumerate(zip(_HEATER_COMMANDS, limits, strict=True)):
        values = scanned[1][index] if scanned is not None else _numbers(text, command)
        over = [v for v in values if v > limit]
        if over:
            problems.append(f"{command} target {max(over):g} C exceeds the {name} limit of {limit} C")
    # The native U1 start/end (PRINT_START, SM_PRINT_*, PRINT_END), only for a file that uses it.
    problems += startup.native_problems(text, adapter, state)[0]
    # PRINT_START homes nothing on a U1, so a native file must home before it moves or changes heads.
    if native:
        problems += start_order.homing_problems(text, name)
    # The loaded material, installed nozzle and heater targets (job_checks, shared with the other guards).
    problems += job_checks.recorded_job_problems(text, adapter, state, reuse_temperature_scan=True)
    return problems


def unverified_facts(text, adapter, state=None):
    """What a native U1 file leaves unproven, so the verifier reports it instead of implying a pass."""
    return startup.native_problems(text, adapter, state)[1]
