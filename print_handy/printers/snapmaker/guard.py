"""Offline checks that keep foreign start code and over-limit temperatures off a U1.

A file in another start style is only checked for markers that belong to other
ecosystems and temperatures above the published limits; the guard does not claim
the remaining file is a valid U1 start. A file that uses the U1's native start
(bare PRINT_START or SM_PRINT_* lines) also gets the checks in ``startup``.
"""
from __future__ import annotations

import re

from .. import job_checks
from . import startup

FOREIGN_MARKERS = ("START_PRINT", "CHANGE_ZCOLOR", "LOAD_ZOFFSET", "BED_MESH_CALIBRATE",
                   "BED_MESH_PROFILE", "SAVE_VARIABLE", "project_file")
# Compiled once: it runs on every heater line of the file.
_TARGET = re.compile(rf"(?<![A-Za-z_])[SRsr]({startup._NUMBER})")


def _numbers(text, command):
    """Every S and R target of a command: M109 R and M190 R set a target too (and wait while cooling)."""
    # Klipper splits a classic command at each letter, so `M104T2S300` and `m104 s300` count too.
    lines = re.findall(rf"^[ \t]*{command}(?![0-9.])([^;\n]*)", text, re.M | re.I)
    return [float(v) for line in lines for v in _TARGET.findall(line)]


def gcode_problems(text, adapter, state=None):
    fact = adapter.fact
    name = adapter.label
    problems = []
    # The U1's own start runs BED_MESH_CALIBRATE (its firmware defines it), so it is foreign only in a
    # file that does not use the native U1 start.
    native = startup.is_native(text)
    for marker in FOREIGN_MARKERS:
        if native and marker == "BED_MESH_CALIBRATE":
            continue
        if re.search(rf"^[ \t]*{marker}\b", text, re.M | re.I):  # Klipper matches names in any case
            problems.append(f"{marker} is another printer ecosystem's start code; it is never sent to a {name}")
    hotend_max, bed_max = fact("max_hotend_c"), fact("max_bed_c")
    for command, limit in (("M104", hotend_max), ("M109", hotend_max), ("M140", bed_max), ("M190", bed_max)):
        over = [v for v in _numbers(text, command) if v > limit]
        if over:
            problems.append(f"{command} target {max(over):g} C exceeds the {name} limit of {limit} C")
    # The native U1 start/end (PRINT_START, SM_PRINT_*, PRINT_END), only for a file that uses it.
    problems += startup.native_problems(text, adapter, state)[0]
    # The loaded material, installed nozzle and heater targets (job_checks, shared with the other guards).
    problems += job_checks.recorded_job_problems(text, adapter, state)
    return problems


def unverified_facts(text, adapter, state=None):
    """What a native U1 file leaves unproven, so the verifier reports it instead of implying a pass."""
    return startup.native_problems(text, adapter, state)[1]
