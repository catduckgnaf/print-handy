"""Checks of a sliced G-code against the hardware record, shared by the vendor guards.

The Prusa, Qidi, Elegoo SDCP and Snapmaker guards refuse another ecosystem's start code, a file for
another model and temperatures over the model's limits. Those are properties of the file alone. This
module adds the properties that need the record of what is loaded and installed, the same three the
Bambu Lab guard checks: the material, the nozzle diameter and the heater targets. A guard calls
``recorded_job_problems`` with the state it was given and gets [] when there is none (call sites that
only have the file, such as a pre-queue scan).

The state's ``temps_c`` is the job's own: orca_adapter sets it from the sliced spool and
model_job._with_gcode_temperatures from the G-code's spool (printer_state.gcode_temperatures), so a
slot job sliced at its spool's temperature is checked against that.
"""
from __future__ import annotations

import math
import re

_NUMBER = r"(-?\d+(?:\.\d+)?)"
# START macros that carry the heater targets as arguments instead of (or before) M104/M190:
# Qidi's PRINT_START BED= HOTEND=, Creality/ZMod's START_PRINT BED_TEMP= EXTRUDER_TEMP=.
_NOZZLE_ARGS = ("EXTRUDER_TEMP", "NOZZLE_TEMP", "HOTEND_TEMP", "HOTEND", "EXTRUDER")
_BED_ARGS = ("BED_TEMP", "BED_TEMPERATURE", "BED")
_PLATE_KEYS = ("cool_plate_temp", "eng_plate_temp", "hot_plate_temp", "textured_plate_temp")


# Every "; key = value" line of the last text read, first occurrence per key (#2147). A guard and the
# verifier ask for about twenty keys of one file in turn, and each lookup was a regex search over the
# whole text (tens of MB for a large print). The index holds the text it was built from and is used
# only for that text (identity or equality, never id() alone).
_CONFIG_LINE = re.compile(r"^; (.*?) = (.*)$", re.M)
_last_config = None


def _config_index(text):
    global _last_config
    cached = _last_config
    if cached is not None and (cached[0] is text or cached[0] == text):
        return cached[1]
    index = {}
    for match in _CONFIG_LINE.finditer(text):
        index.setdefault(match.group(1), match.group(2))
    _last_config = (text, index)
    return index


def _config(text, key):
    # The index splits a line at its first " = ", so it answers exactly what the search below would
    # for a key that has no "=" and no edge space; any other key takes the search itself.
    if "=" in key or key != key.strip() or "\n" in key or not key or not isinstance(text, str):
        match = re.search(rf"^; {re.escape(key)} = (.*)$", text, re.M)
        return match.group(1).strip() if match else None
    value = _config_index(text).get(key)
    return value.strip() if value is not None else None


def _config_numbers(text, key):
    """The comma-joined numbers of an Orca config line, or [] when absent or not numeric."""
    raw = _config(text, key)
    try:
        return [float(piece) for piece in raw.split(",")] if raw else []
    except ValueError:
        return []


def _commands(text, command):
    return [float(v) for v in re.findall(rf"^[ \t]*{command}\b[^;\n]*?\bS{_NUMBER}", text, re.M)]


def _macro_args(text, names):
    pattern = rf"^[ \t]*[A-Z][A-Z0-9]*_[A-Z0-9_]+\b[^;\n]*?\b(?:{'|'.join(names)})={_NUMBER}"
    return [float(v) for v in re.findall(pattern, text, re.M)]


# The alternatives are exactly the line prefixes of _commands and _macro_args. Keep the
# remainder of each matching line unchanged so the original regexes still decide its targets.
_TEMPERATURE_CANDIDATE = re.compile(r"^[ \t]*(?:M(?:10[49]|1[49]0)|[A-Z][A-Z0-9]*_[A-Z0-9_]+)\b[^\n]*", re.M)
_last_temperature_targets = None


def _collect_temperature_targets(text):
    return (tuple(_commands(text, "M104") + _commands(text, "M109") + _macro_args(text, _NOZZLE_ARGS)),
            tuple(_commands(text, "M140") + _commands(text, "M190") + _macro_args(text, _BED_ARGS)))


def _u1_temperature_targets(text):
    """Share only file facts across the U1 guard and verifier, never a state-dependent verdict."""
    global _last_temperature_targets
    cached = _last_temperature_targets
    if cached is not None and (cached[0] is text or cached[0] == text):
        return cached[1]
    candidates = "\n".join(match.group() for match in _TEMPERATURE_CANDIDATE.finditer(text))
    targets = _collect_temperature_targets(candidates)
    _last_temperature_targets = (text, targets)
    return targets


def embedded_materials(text):
    """The filament_type per filament, unquoted (Orca quotes names with spaces), or []."""
    from ..core.orca_config import split_config_list
    raw = _config(text, "filament_type")
    try:
        return [m.strip() for m in split_config_list(raw) if m.strip()] if raw else []
    except ValueError:
        return []


def nozzle_problems(text, state):
    """The embedded nozzle diameter(s) must be present and equal the installed nozzle."""
    recorded = (state.get("nozzle") or {}).get("diameter_mm")
    if recorded is None:
        return []
    raw = _config(text, "nozzle_diameter")
    if raw is None:
        return [f"G-code carries no nozzle_diameter to check against the installed {float(recorded):g} mm nozzle"]
    try:
        sizes = [float(piece) for piece in raw.strip('"').split(",") if piece.strip()]
    except ValueError:
        return [f"invalid embedded nozzle_diameter {raw!r}"]
    if not sizes:
        return [f"invalid embedded nozzle_diameter {raw!r}"]
    bad = next((s for s in sizes if not math.isclose(s, float(recorded), abs_tol=1e-3)), None)
    return [] if bad is None else [f"G-code nozzle {bad:g} mm != installed {float(recorded):g} mm"]


def head_nozzle_problems(raw, recorded, heads=None, *, installed="live"):
    """The file's ``nozzle_diameter`` value must give every head it prints with the installed nozzle.

    Orca writes one diameter per extruder of the printer it sliced for (``0.4,0.4,0.4,0.4`` for four
    toolheads); a single value applies to every head. ``heads`` are the 0-based toolheads the file selects;
    ``None`` or none selected checks every listed value. Anything that does not resolve to a number for each
    checked head is refused.
    """
    try:
        sizes = [float(piece) for piece in raw.strip().strip('"').split(",")]
    except ValueError:
        return [f"invalid nozzle_diameter {raw!r}"]
    if not all(math.isfinite(size) for size in sizes):
        return [f"invalid nozzle_diameter {raw!r}"]
    if len(sizes) == 1:
        return [] if math.isclose(sizes[0], float(recorded), abs_tol=1e-3) else [
            f"G-code nozzle {sizes[0]:g} != {installed} {float(recorded):g}"]
    problems = []
    for head in heads or range(len(sizes)):
        if head >= len(sizes):
            problems.append(f"nozzle_diameter {raw!r} gives no diameter for T{head}")
        elif not math.isclose(sizes[head], float(recorded), abs_tol=1e-3):
            problems.append(f"G-code nozzle {sizes[head]:g} on T{head} != {installed} {float(recorded):g}")
    return problems


def material_problems(text, state):
    """The embedded filament_type must be the loaded material (any loaded spool's, for a multi-filament file)."""
    spool = (state.get("spool") or {}).get("material")
    if not spool:
        return []
    from ..core import material_accept
    from ..core.printer_state import same_material
    materials = embedded_materials(text)
    if not materials:
        return [f"G-code must name a filament_type, got {_config(text, 'filament_type')!r}"]
    if len(materials) == 1:
        # A warning the operator may accept with Print as sliced, never a hard block (#1336).
        return [] if same_material(materials[0], spool) else material_accept.material_problem(materials[0], spool)
    # A multi-filament file is checked against every spool the record holds; which tray feeds which
    # tool is the print path's live decision.
    loaded = [spool] + [rec.get("material") for rec in (state.get("filament_slots") or {}).values()
                        if isinstance(rec, dict)]
    names = ', '.join(sorted({str(x) for x in loaded if x}))
    return [p for m in dict.fromkeys(materials) if not any(same_material(m, x) for x in loaded if x)
            for p in material_accept.problem(
                "material", f"G-code filament_type {m!r} is not a loaded material ({names})", m, names)]


def temperature_problems(text, state, materials=None, *, reuse_temperature_scan=False, adapter=None):
    """The heater targets must be the recorded ones: in the file's own config block and in a heater command.

    Nozzle: the effective target (the recorded target plus the nozzle-type offset). The first filament's
    config entry (any entry, for a multi-filament file whose start tool the record does not name) and at
    least one M104/M109 or START-macro argument must equal it. Bed: the same for M140/M190 and the plate
    temperatures. A file with neither the config entry nor a heater command carrying a target is refused.
    """
    temps = state.get("temps_c") or {}
    if "nozzle" not in temps or "bed" not in temps:
        return []
    from ..core.nozzle import NozzleError, effective_nozzle_temperature
    from ..core.printer_state import recorded_nozzle_type
    try:
        fitted = recorded_nozzle_type(state, adapter)
        nozzle = effective_nozzle_temperature(fitted, float(temps["nozzle"]))
        nozzle_initial = effective_nozzle_temperature(
            fitted, float(temps.get("nozzle_initial_layer", temps["nozzle"])))
    except NozzleError as exc:
        return [f"recorded nozzle temperature is not usable: {exc}"]
    float(temps["bed"])
    multi = len(embedded_materials(text)) > 1
    nozzle_targets, bed_targets = (_u1_temperature_targets(text) if reuse_temperature_scan
                                   else _collect_temperature_targets(text))
    problems = []
    for label, normal, initial, config_normal, config_initial, targets in (
            ("nozzle", nozzle, nozzle_initial,
             _config_numbers(text, "nozzle_temperature"), _config_numbers(text, "nozzle_temperature_initial_layer"),
             nozzle_targets),
            ("bed", float(temps["bed"]), float(temps.get("bed_initial_layer", temps["bed"])),
             [v for key in _PLATE_KEYS for v in _config_numbers(text, key)[:None if multi else 1]],
             [v for key in _PLATE_KEYS for v in _config_numbers(text, key + "_initial_layer")[:None if multi else 1]],
             bed_targets)):
        commanded = [v for v in targets if v > 0]
        matches = lambda value, wanted: math.isclose(value, wanted, abs_tol=1e-3)  # noqa: E731
        for layer, wanted, values in (("normal", normal, config_normal), ("initial-layer", initial, config_initial)):
            if values and not (any(matches(v, wanted) for v in values) if multi
                               else all(matches(v, wanted) for v in values)):
                problems.append(f"G-code {label} {layer} temperature {values[0]:g} C != recorded {wanted:g} C")
        if not multi and not any(matches(v, normal) or matches(v, initial) for v in commanded) and (commanded or not config_normal):
            problems.append(f"no heater command sets the recorded {label} temperature {normal:g} C")
    return problems


def recorded_job_problems(text, adapter, state, *, reuse_temperature_scan=False):
    """Material, nozzle diameter and heater problems of text against state; [] when there is no state."""
    if not state:
        return []
    # The checks are the same on every printer; the adapter only names whose nozzle type applies (#2232).
    return (nozzle_problems(text, state) + material_problems(text, state)
            + temperature_problems(text, state, reuse_temperature_scan=reuse_temperature_scan, adapter=adapter))
