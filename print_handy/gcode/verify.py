"""Offline and live verification of a sliced G-code artifact.
"""
import logging

logger = logging.getLogger(__name__)
import hashlib, json, math, re, sys

from .. import printers, settings
from ..core import material_accept, printer_state, printer_geometry
from ..jobs.common import _mr
from ..printers import job_checks
from . import tool_map
from .artifact import GcodeArtifact
from .bounds import BOUNDS_PARSER_VERSION, cached_motion_bounds


def zmod_md5_valid(path):
    """Validate ZMod preprocess format: first-line digest covers remaining bytes."""
    data = GcodeArtifact.of(path).raw
    first, sep, payload = data.partition(b"\n")
    match = re.fullmatch(rb"; MD5:([0-9a-fA-F]{32})\r?", first)
    if not sep or not match:
        return False
    return hashlib.md5(payload).hexdigest().encode("ascii") == match.group(1).lower()


def native_heater_lines_valid(text, bed, hotend, adapter=None):
    """Require the documented native startup prefix, not later layer heaters."""
    valid = (adapter or printers.current()).native.native_startup_valid
    return valid(text, bed, hotend)


# Every character str.splitlines() starts a new line after.
_LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
# Tn, then only a comment or nothing up to the end of its line. Led by the literal T, so the
# engine jumps from T to T and never looks at the moves in between.
_TOOL_COMMAND = re.compile(rf"T(\d+)[^\S{_LINE_BREAKS}]*(?=[;{_LINE_BREAKS}]|\Z)")


def _gcode_tools(text):
    """Tool indexes a G-code selects with a bare Tn line.

    A line is what str.splitlines() makes of the text, and may start with
    whitespace. The text is never split (#925 still did): most of a plate
    is moves, and U1 checks ask this several times.
    """
    tools = set()
    for match in _TOOL_COMMAND.finditer(text):
        before = match.start() - 1
        while before >= 0 and text[before].isspace() and text[before] not in _LINE_BREAKS:
            before -= 1
        if before < 0 or text[before] in _LINE_BREAKS:
            tools.add(int(match.group(1)))
    return tools


def _with_printed_tool_spool(state, text, adapter):
    """state whose empty active-spool record is filled from the toolhead the file prints with (#2230 P04).

    A printer with toolheads has one spool per head and may have no active one. The file names its
    heads (tool n is toolhead n + 1), so the lowest one it uses supplies the material that every
    single-spool check reads. A record that names a spool, a head with no filament recorded, and a
    printer that remaps its tools live (tool_head_map) are left as they are.
    """
    if not getattr(adapter, 'tool_based', False) or callable(getattr(adapter, 'tool_head_map', None)) \
            or (state.get('spool') or {}).get('material'):
        return state
    return printer_state.with_artifact_spool(state, None, slot=min(_gcode_tools(text) or {0}) + 1)


def _refuse_multicolor(text, adapter=None):
    """Non-multi-slot families refuse a G-code that selects any tool but T0, through the adapter.

    ``adapter`` is the printer the file is being verified for; without
    one this is the configured printer, as it always was. A routed
    verification must pass its own: the file's tools are judged by the
    target printer's mapping contract, never the default printer's.
    """
    adapter = adapter if adapter is not None else printers.current()
    adapter.normalize_tool_mapping({str(t): t + 1 for t in sorted(_gcode_tools(text) | {0})}, {})
    return adapter


def _live_tool_heads(adapter, state):
    """The printer's AFC map (file tool -> toolhead index) read live, or None.

    Only for adapters that publish a tool map (OpenCreator, #1490). Read
    the same way the start gate reads readiness: the adapter's objects,
    then the lane objects AFC names. Any failure is None: the material
    check then says the map was not read instead of guessing (#235 audit O1).
    """
    head_map = getattr(adapter, "tool_head_map", None)
    if not callable(head_map):
        return None
    try:
        import urllib.parse
        query = urllib.parse.quote("&".join(adapter.moonraker_objects()), safe="&")
        status = _mr(state, f"/printer/objects/query?{query}")["result"]["status"]
        followup = getattr(adapter, "moonraker_followup_objects", None)
        extra = followup(status) if followup else []
        if extra:
            query = urllib.parse.quote("&".join(extra), safe="&")
            status = {**status, **_mr(state, f"/printer/objects/query?{query}")["result"]["status"]}
        return head_map(status)
    except Exception as exc:
        logger.warning("the printer's AFC tool map could not be read for the material check: %s", exc)
        return None


def _tool_material_problems(text, listed, state, spool_material, heads=None, map_known=True, names_first=False):
    """Material warnings for a toolhead printer's file, one tool at a time.

    The slicer writes one filament_type entry per toolhead, so the whole
    list is never one material. Each tool the file uses is compared with
    the material recorded for its position; unused entries are ignored.
    A single-tool file whose position has no record falls back to the
    active spool. Every problem here is a warning the operator may accept
    at start, never a hard block (#1336), including a used tool the file
    lists no material for.

    ``heads`` is the printer's tool map (file tool -> toolhead index, the
    adapter's tool_head_map): tool n prints from position heads[n] + 1.
    Without one, position n + 1 is checked, and when ``map_known`` is
    False the warning says the printer's map was not read.

    The first tool counts as used even when no T line names it, because a
    start macro can print with it. ``names_first`` says this file cannot: a
    native U1 file is refused when it extrudes before its first T line, so
    a job on toolhead 3 is not asked about toolhead 1's filament (#2230).
    """
    named = _gcode_tools(text)
    used = sorted(named if names_first and named else named | {0})
    slots = state.get("filament_slots") or {}
    problems = []
    for tool in used:
        if tool >= len(listed):
            problems += material_accept.problem(
                "material", f"G-code selects T{tool} but its filament_type lists only "
                            f"{len(listed)} material(s), so its material cannot be checked",
                f"T{tool}", "unlisted")
            continue
        head = heads.get(tool) if isinstance(heads, dict) else None
        position = (head if isinstance(head, int) and not isinstance(head, bool) else tool) + 1
        record = slots.get(str(position))
        loaded = record.get("material") if isinstance(record, dict) else None
        if not loaded and len(used) == 1:
            loaded = spool_material
        if not printer_state.same_material(listed[tool], loaded):
            where = f" for T{tool} (position {position})"
            if not map_known:
                # No "; " here: the reply splits a refusal into warnings on it.
                where += ", assumed because the printer's AFC tool map was not read"
            problems += material_accept.material_problem(listed[tool], loaded, where)
    return problems


_VERIFY_LINE_PREFIXES = (
    '; filament_type = ', '; nozzle_diameter = ', '; first_layer_height = ', '; initial_layer_print_height = ',
    '; nozzle_temperature_initial_layer = ', '; nozzle_temperature = ',
    'START_PRINT', 'PRINT_START', 'END_PRINT', 'PRINT_END', 'M190', 'M109', 'M104', 'M140', ';LAYER_CHANGE',
    printer_state.TOOL_LINE_ANCHOR, tool_map.ANCHOR,
)


def _verify_lines(text, adapter=None):
    """One GcodeLines scan for every line-anchored question offline verification asks (#1153 item 7).

    The adapter's own start and end macro names are declared too, read
    defensively: an adapter without them, or one whose property raises,
    simply adds nothing here, and the check that really reads the name
    behaves exactly as before.
    """
    from ..core.gcode_lines import GcodeLines
    macros = []
    for name in ('start_macro', 'end_macro'):
        try:
            value = getattr(adapter, name, None)
        except Exception:
            value = None
        if isinstance(value, str):
            macros.append(value)
    return GcodeLines(text, _VERIFY_LINE_PREFIXES + tuple(macros))


def _with_gcode_temperatures(state, text, recorded=None, lines=None, adapter=None):
    """state with temps_c set to what this G-code's own spool resolves to (printer_state.gcode_temperatures),
    so a slot job sliced at its spool's temperature is checked against that, not the printer-wide record.

    `recorded` temperatures — the ones preserved in the artifact's slice
    provenance (P2-275) — win outright when usable: re-resolving at verify
    time can see a different answer than slicing did (Spoolman down falls
    back to material defaults) and refuse a sound artifact.

    ``lines`` is the caller's GcodeLines scan of ``text`` (verification
    already has one), so the filament_type and spool-header lookups here
    cost no extra pass.
    """
    state = printer_state.with_artifact_spool(state, text, lines)
    if recorded:
        try:
            temps = {'nozzle': float(recorded['nozzle']), 'bed': float(recorded['bed'])}
            nozzle_initial = recorded.get('nozzle_initial_layer')
            bed_initial = recorded.get('bed_initial_layer')
            if nozzle_initial is not None:
                temps['nozzle_initial_layer'] = float(nozzle_initial)
            if bed_initial is not None:
                temps['bed_initial_layer'] = float(bed_initial)
        except (KeyError, TypeError, ValueError):
            temps = None
        if temps is not None:
            return {**state, 'temps_c': temps}
    from ..core.orca_config import split_config_list
    from ..core import spoolman_client
    if lines is None:
        lines = _verify_lines(text)
    listed = lines.config_value('filament_type')
    try:
        materials = split_config_list(listed) if listed is not None else []
    except ValueError:
        materials = []
    own = _mismatch_own_temperatures(state, text, materials, adapter)
    if own is not None:
        return {**state, 'temps_c': own}

    base = printer_state.spoolman_url(state)
    with spoolman_client.read_scope():
        if base and materials:
            try:
                prefetch_ids = printer_state._job_map_spool_ids(state, text, lines)
            except printer_state.tool_map.StaleToolMap:
                prefetch_ids = []
            if not prefetch_ids:
                slots = (state.get('filament_slots') or {}).values()
                prefetch_ids = [
                    rec.get('spoolman_id') for rec in slots
                    if isinstance(rec, dict) and any(
                        printer_state.same_material(rec.get('material'), m) for m in materials
                    )
                ]
                active_sid = (state.get('spool') or {}).get('spoolman_id')
                if active_sid is not None:
                    prefetch_ids.append(active_sid)
            valid_ids = [
                sid for sid in dict.fromkeys(prefetch_ids)
                if isinstance(sid, int) and not isinstance(sid, bool) and sid > 0
            ]
            if len(valid_ids) > 1:
                spoolman_client.get_spools(valid_ids, base_url=base)

        def fetch(spool_id):
            record = spoolman_client.get_spool(spool_id, base_url=base)
            return None if not record or record.get('archived') else record.get('filament')
        try:
            # The job's own printer resolves its temperatures: the same plate and material table
            # the slice read (#2232), not the default printer's.
            config = getattr(adapter, 'config', None)
            temps = printer_state.gcode_temperatures(state, materials, fetch, text, lines=lines,
                                                     config=config if isinstance(config, dict) else None)
        except (RuntimeError, ValueError) as exc:
            raise RuntimeError(f"G-code temperature check failed: {exc}") from exc
    return {**state, 'temps_c': temps}


@GcodeArtifact.read_once
def _mismatch_own_temperatures(state, text, materials, adapter=None):
    """The G-code's own temperatures, when it was sliced for another material than the loaded one (#1336).

    A sliced-versus-loaded mismatch is a warning the operator may accept with
    Print as sliced; the accepted run heats to the temperatures the G-code
    itself carries (for the material it was sliced for), never the loaded
    spool's. So the temperature checks hold the file to its own targets, and
    the mismatch is the one warning the refusal names. The heater targets are
    still held to the printer's mechanical maxima on every accepted start
    (require_mechanical_limits). None when the file is not a single-material
    mismatch or carries no readable targets: the normal resolution applies.
    """
    loaded = (state.get('spool') or {}).get('material')
    named = [' '.join(str(m).split()) for m in materials if str(m).strip()]
    if not loaded or len(set(named)) != 1 or printer_state.same_material(named[0], loaded):
        return None
    from ..printers import job_checks
    from ..core.nozzle import NozzleError, get_nozzle_type_adjustments
    def first(values):
        return next((float(value) for value in values if value > 0), None)

    nozzle_normal = first(job_checks._config_numbers(text, 'nozzle_temperature'))
    nozzle_initial = first(job_checks._config_numbers(text, 'nozzle_temperature_initial_layer'))
    nozzle_commands = first(job_checks._commands(text, 'M109') + job_checks._commands(text, 'M104'))
    nozzle_normal = nozzle_normal if nozzle_normal is not None else nozzle_commands
    nozzle_initial = nozzle_initial if nozzle_initial is not None else nozzle_normal
    # Initial-layer-only profiles still describe the file's effective nozzle target.
    nozzle_normal = nozzle_normal if nozzle_normal is not None else nozzle_initial

    bed_commands = first(job_checks._commands(text, 'M190') + job_checks._commands(text, 'M140'))
    bed_normal = first(value for key in job_checks._PLATE_KEYS
                       for value in job_checks._config_numbers(text, key))
    bed_initial = first(value for key in job_checks._PLATE_KEYS
                        for value in job_checks._config_numbers(text, f'{key}_initial_layer'))
    bed_normal = bed_normal if bed_normal is not None else (bed_commands if bed_commands is not None else bed_initial)
    bed_initial = bed_initial if bed_initial is not None else (bed_normal if bed_normal is not None else bed_commands)
    if nozzle_normal is None or bed_normal is None:
        return None
    try:
        offset = get_nozzle_type_adjustments(printer_state.recorded_nozzle_type(state, adapter))['temp_offset_c']
    except NozzleError:
        return None
    # The file carries the effective target (base plus the nozzle-type offset); temps_c holds the base.
    temps = {'nozzle': nozzle_normal - offset, 'bed': bed_normal}
    if nozzle_initial is not None:
        temps['nozzle_initial_layer'] = nozzle_initial - offset
    if bed_initial is not None:
        temps['bed_initial_layer'] = bed_initial
    return temps


def _config_nozzle_problems(text, lines, adapter, recorded, installed='recorded'):
    """``(problems, shown)`` for the file's nozzle_diameter against the installed nozzle.

    Orca writes one diameter per extruder of the printer it sliced for: ``0.4`` on a one-extruder printer,
    ``0.4,0.4,0.4,0.4`` on one with four toolheads. On a printer with toolheads every head the file selects
    must have the installed nozzle; everywhere else every listed value must. ``shown`` is the one diameter
    the file prints with, or its raw value when there is a problem.
    """
    raw = lines.config_value('nozzle_diameter')
    if raw is None:
        return ['missing embedded nozzle_diameter'], raw
    heads = None
    if getattr(adapter, 'tool_based', False):
        heads = sorted(tool for tool in _gcode_tools(text) if tool < adapter.tool_count)
    problems = job_checks.head_nozzle_problems(raw, recorded, heads, installed=installed)
    return problems, raw if problems else f'{float(recorded):g}'


def _macro_starts_at(lines, macro, bed_key, hotend_key, bed, hotend):
    """True when the file's first ``macro`` line carries exactly these two targets."""
    match = lines.search(rf'^{re.escape(macro)}\s+([^;]*)', macro)
    args = dict(re.findall(r'([A-Z_]+)=([+-]?(?:\d+(?:\.\d*)?|\.\d+))', match.group(1))) if match else {}
    try:
        return (match is not None and
                math.isclose(float(args.get(bed_key, 'nan')), float(bed), abs_tol=1e-3) and
                math.isclose(float(args.get(hotend_key, 'nan')), float(hotend), abs_tol=1e-3))
    except ValueError:
        return False


def _slicer_owned_start_end_problems(lines, bed, hotend):
    """OctoPrint/Marlin: the slicer's own heat-up and shutdown lines are the start and end contract."""
    problems = []
    for command, target in (('M190', bed), ('M109', hotend)):
        first = lines.search(rf'^{command}\s+S([\d.]+)', command)
        if not first or not math.isclose(float(first.group(1)), float(target), abs_tol=1e-3):
            problems.append(f'missing {command} matching target {target}')
    # Validate the slicer-owned shutdown, never append a guessed end sequence.
    if not all(lines.search(rf'^{cmd}\s+S0(?:\s|$)', cmd) for cmd in ('M104', 'M140')):
        problems.append('Marlin slicer end G-code must turn off nozzle and bed (M104 S0, M140 S0)')
    return problems


def _start_macro_problems(text, lines, adapter, bed, hotend):
    """A Klipper printer without a native screen: its own start macro, at the approved temperatures."""
    macro = adapter.start_macro
    if (_macro_starts_at(lines, macro, 'BED', 'HOTEND', bed, hotend)
            or sovol_style_start_matches(text, bed, hotend, lines=lines)):
        return []
    return [f"missing {macro} matching bed {bed} and effective hotend {hotend}"
            " (accepted starts: the configured macro with BED/HOTEND arguments,"
            " START_PRINT with BED_TEMP/EXTRUDER_TEMP arguments, or a bare"
            " START_PRINT whose M190/M109 heater lines match those temperatures)"]


def _end_macro_problems(lines, adapter):
    """A Klipper printer without a native screen: the end macro this printer defines."""
    def ends_with(macro_name):
        return lines.search(rf'^{re.escape(macro_name)}(?:\s|$)', macro_name)

    end_macro = adapter.end_macro
    default_end_macro = (adapter.model.defaults().get("printer") or {}).get("end_macro")
    if end_macro != default_end_macro:
        # A customized [printer] end_macro is the only safe end (P2-13): a file
        # ending in a different macro would run a shutdown sequence this printer
        # does not define, so PRINT_END/END_PRINT no longer substitute for it.
        return [] if ends_with(end_macro) else [f"missing {end_macro} safe end sequence"]
    if ends_with('PRINT_END') or ends_with('END_PRINT') or ends_with(end_macro):
        return []
    return ["missing END_PRINT/PRINT_END safe end sequence"]


@GcodeArtifact.read_once
def verify_gcode_offline(gcode_path, state, adapter=None, recorded_temps=None, slot=None):
    """Check startup, checksum, and bed bounds without contacting the printer.

    The live sibling reads display mode from Moonraker. This one validates the
    artifact against the already loaded hardware record: MD5 when present,
    native heater prefix, nozzle, material, start and end, and motion bounds.
    """
    adapter = adapter or printers.current()
    if slot is not None:
        # The job's selected slot fills an empty active-spool record (#1524
        # review: a stock-firmware artifact carries no tool map).
        state = printer_state.with_artifact_spool(state, None, slot=slot)
    if adapter.key == 'snapmaker.u1':
        # U1 is Moonraker-connected but has no Flashforge native startup.
        # Keep the U1 vendor guard and the motion/tool checks independent of
        # the split pipeline's stricter selected-tool and provenance checks.
        artifact = GcodeArtifact.of(gcode_path)
        text = artifact.text
        if artifact.raw.startswith(b'; MD5:') and not zmod_md5_valid(artifact.path):
            raise RuntimeError('offline G-code verification failed: invalid ZMod MD5 checksum')
        mapping = tool_map.parse(text)
        if mapping is not None:
            adapter.normalize_tool_mapping({tool: entry['physical_slot'] for tool, entry in mapping.items()}, state)
        adapter.normalize_tool_mapping({str(t): t + 1 for t in _gcode_tools(text)}, state)
        state = _with_printed_tool_spool(state, text, adapter)
        result = _verify_offline(gcode_path, state, adapter, recorded_temps=recorded_temps)
        bounds = cached_motion_bounds(artifact.raw, text)
        printer = (getattr(adapter, "config", {}) or {}).get("printer", {})
        try:
            limits = printer_geometry.axis_limits_mm(state, printer)
        except ValueError as exc:
            raise RuntimeError(f"offline G-code verification failed: {exc}") from exc
        for axis in 'xyz':
            low, high = bounds[axis]
            limit_low, limit_high = map(float, limits[axis])
            if low < limit_low - 1e-3 or high > limit_high + 1e-3:
                raise RuntimeError(f'offline G-code verification failed: {axis.upper()} bounds '
                                   f'{low:.3f}..{high:.3f} exceed {limit_low:.3f}..{limit_high:.3f}')
        from ..printers.snapmaker import guard as snapmaker_guard
        return {**result, 'bounds_mm': bounds,
                'unverified': snapmaker_guard.unverified_facts(text, adapter, state)}
    if adapter.connection in ('offline', 'bambulab_lan', 'prusalink', 'elegoo_sdcp', 'flashforge_stock'):
        kw = {'recorded_temps': recorded_temps} if recorded_temps else {}
        return _verify_offline(gcode_path, state, adapter, **kw)
    artifact = GcodeArtifact.of(gcode_path)
    p = artifact.path
    raw = artifact.raw
    text = artifact.text
    lines = _verify_lines(text, adapter)
    errors = []
    if raw.startswith(b'; MD5:') and not zmod_md5_valid(p):
        errors.append('invalid ZMod MD5 checksum')
    synthesis_problems = getattr(adapter, "start_synthesis_problems", None)
    if callable(synthesis_problems) or adapter.native_or_none is None:
        # Only a ZMod screen reads the native heater prefix checked below. Any
        # other printer is held to its own start and end, as the live check
        # holds it: the start a dispatcher synthesizes from the file
        # (OpenCreator, #1490: no start macro line, firmware-owned end), the
        # slicer's own lines (OctoPrint) or the printer's start/end macros.
        state = _with_gcode_temperatures(state, text, recorded_temps, lines=lines, adapter=adapter)
        from ..core.nozzle import effective_nozzle_temperature as _effective
        nozzle_type = printer_state.recorded_nozzle_type(state, adapter)
        hotend = _effective(nozzle_type, float(state['temps_c']['nozzle']))
        bed = state['temps_c']['bed']
        if callable(synthesis_problems):
            errors += synthesis_problems(text, bed, hotend)
        else:
            _refuse_multicolor(text, adapter)
            if getattr(adapter, 'transport', None) == 'octoprint':
                errors += _slicer_owned_start_end_problems(lines, bed, hotend)
            else:
                errors += _start_macro_problems(text, lines, adapter, bed, hotend)
                errors += _end_macro_problems(lines, adapter)
        nozzle_errors, nozzle = _config_nozzle_problems(text, lines, adapter, state['nozzle']['diameter_mm'])
        errors += nozzle_errors
        bounds = cached_motion_bounds(raw, text)
        try:
            limits = printer_geometry.axis_limits_mm(state, (getattr(adapter, "config", {}) or {}).get("printer", {}))
        except ValueError as exc:
            raise RuntimeError(f"offline G-code verification failed: {exc}") from exc
        for axis in 'xyz':
            low, high = bounds[axis]
            limit_low, limit_high = map(float, limits[axis])
            if low < limit_low - 1e-3 or high > limit_high + 1e-3:
                errors.append(f'{axis.upper()} bounds {low:.3f}..{high:.3f} exceed {limit_low:.3f}..{limit_high:.3f}')
        # Per-tool material (#235 audit O2): offline there is no live AFC map,
        # so positions are the identity and each warning says so. Material is
        # never a hard stop (#1336): alone, the warnings are reported and the
        # slice goes on; the live check at start asks the operator.
        material_warnings = []
        if getattr(adapter, 'tool_based', False):
            from ..core.orca_config import split_config_list
            try:
                listed = split_config_list(lines.config_value('filament_type') or '')
            except ValueError:
                listed = []
            if len(listed) > 1:
                material_warnings = _tool_material_problems(
                    text, listed, state, (state.get('spool') or {}).get('material'), map_known=False)
        if errors:
            raise RuntimeError('offline G-code verification failed: ' + '; '.join(errors + material_warnings))
        for warning in material_warnings:
            print(f'MATERIAL WARNING: {warning}', flush=True)
        return {'bounds_mm': bounds, 'nozzle': nozzle, 'offline': True,
                'material_warnings': material_warnings}
    state = _with_gcode_temperatures(state, text, recorded_temps, lines=lines, adapter=adapter)
    from ..core.nozzle import effective_nozzle_temperature
    nozzle_type = printer_state.recorded_nozzle_type(state, adapter)
    try:
        hotend = effective_nozzle_temperature(nozzle_type, float(state['temps_c']['nozzle']))
    except Exception as exc:
        raise RuntimeError("offline G-code verification failed: invalid effective nozzle temperature: " + str(exc)) from exc
    if not native_heater_lines_valid(text, state['temps_c']['bed'], hotend, adapter):
        errors.append('startup heater prefix does not match the recorded bed and effective nozzle temperature')
    nozzle_errors, nozzle = _config_nozzle_problems(text, lines, adapter, state['nozzle']['diameter_mm'])
    errors += nozzle_errors
    hotend, bed = effective_nozzle_temperature(nozzle_type, float(state['temps_c']['nozzle'])), state['temps_c']['bed']
    start_match = lines.search(r'^START_PRINT\s+([^;]*)', 'START_PRINT')
    start_args = dict(re.findall(r'([A-Z_]+)=([+-]?(?:\d+(?:\.\d*)?|\.\d+))', start_match.group(1))) if start_match else {}
    start_matches = (start_match is not None and
                     math.isclose(float(start_args.get('BED_TEMP', 'nan')), float(bed), abs_tol=1e-3) and
                     math.isclose(float(start_args.get('EXTRUDER_TEMP', 'nan')), float(hotend), abs_tol=1e-3))
    if not start_matches:
        errors.append(f'missing START_PRINT matching bed {bed} and effective hotend {hotend}')
    if not lines.search(r'^END_PRINT(?:\s|$)', 'END_PRINT'):
        errors.append('missing END_PRINT')
    bounds = cached_motion_bounds(raw, text)
    try:
        limits = printer_geometry.axis_limits_mm(state, (getattr(adapter, "config", {}) or {}).get("printer", {}))
    except ValueError as exc:
        raise RuntimeError(f"offline G-code verification failed: {exc}") from exc
    for axis in 'xyz':
        low, high = bounds[axis]
        limit_low, limit_high = map(float, limits[axis])
        if low < limit_low - 1e-3 or high > limit_high + 1e-3:
            errors.append(f'{axis.upper()} bounds {low:.3f}..{high:.3f} exceed {limit_low:.3f}..{limit_high:.3f}')
    if errors:
        raise RuntimeError('offline G-code verification failed: ' + '; '.join(errors))
    return {'bounds_mm': bounds, 'nozzle': nozzle, 'offline': True}


def _verify_offline(gcode_path, state, adapter=None, recorded_temps=None):
    """A printer Print Handy cannot reach (bambulab.a1): the adapter's checks against the hardware record."""
    adapter = adapter or printers.current()
    from ..core.printer_state import _material_temperature_contract
    text = GcodeArtifact.of(gcode_path).read_text(errors='ignore')
    if not (state.get('spool') or {}).get('material') and tool_map.mentions(text):
        # Only a mapped artifact can fill an empty record here; the cheap
        # substring check spares the anchored scan on every other file.
        state = printer_state.with_artifact_spool(state, text)
    try:
        _material_temperature_contract(state)
    except RuntimeError as exc:
        raise RuntimeError(f'offline G-code verification failed: {exc}') from exc
    problems = adapter.gcode_problems(text, _with_gcode_temperatures(state, text, recorded_temps, adapter=adapter))
    if problems:
        raise RuntimeError(material_accept.message(problems, 'offline G-code verification failed: '))
    return {'offline': True, 'connection': adapter.connection}


def _print_check_warnings(facts):
    """Surface non-blocking check warnings (Spoolman, #235) without refusing work.

    Warnings go to stderr, the channel #240 established for verify_gcode, so
    every caller of this helper reports each warning exactly once.
    """
    for warning in (facts or {}).get("warnings") or []:
        print(f"WARNING: {warning}", file=sys.stderr, flush=True)


@GcodeArtifact.read_once
def verify_gcode(gcode_path, adapter=None, state=None, printer_id=None, recorded_temps=None,
                 slot=None):
    """Check a G-code artifact against live nozzle, spool and temperature state.

    Spoolman is never a gate here (#235): printer_state.check reports its
    outcomes as warnings, and verification proceeds on the recorded state —
    the spool's recorded material/density and the recorded temperatures are
    the fallback when Spoolman is unreachable.

    With no routing arguments this verifies against the configured printer,
    exactly as it always has. A caller launching a job for another roster
    printer passes that job's adapter, hardware record and printer_id, and
    every check below — connection, native contract, start/end macros,
    temperatures — is the target printer's, never the default's
    (SAFE-4 / P1-75).
    """
    routed = adapter is not None or state is not None or printer_id is not None
    if adapter is None:
        adapter = printers.current()
    if state is None:
        state = printer_state.load(printer_id or settings.default_printer_id())
    st = state
    # The offline/LAN families verify without a live session, so their
    # write-readiness state (busy, Developer Mode, a live fault) must not
    # gate this check (P2-73): the check runs record-only for them, and the
    # print paths re-run the live readiness before any write.
    offline_verify = adapter.connection in ('offline', 'bambulab_lan', 'prusalink', 'elegoo_sdcp', 'flashforge_stock')
    live_kw = {'live': False} if offline_verify else {}
    if routed:
        ok, probs, facts = printer_state.check(st, printer_id=printer_id, adapter=adapter, **live_kw)
    else:
        ok, probs, facts = printer_state.check(st, **live_kw)
    _print_check_warnings(facts)
    if not ok: raise RuntimeError("the printer check did not pass:\n  " + "\n  ".join(probs))
    if slot is not None:
        st = printer_state.with_artifact_spool(st, None, slot=slot)  # see verify_gcode_offline
    if offline_verify:
        kw = {'recorded_temps': recorded_temps} if recorded_temps else {}
        return _verify_offline(gcode_path, st, adapter, **kw)
    artifact=GcodeArtifact.of(gcode_path); p=artifact.path; raw=artifact.raw; text=artifact.text
    st = _with_printed_tool_spool(st, text, adapter)
    lines=_verify_lines(text, adapter)
    errors=[]
    # The installed native screen requires ZMod's documented first-line MD5.
    # Screenless files remain accepted without it, but any present checksum is validated.
    if raw.startswith(b"; MD5:") and not zmod_md5_valid(p):
        errors.append("invalid ZMod MD5 checksum")
    native = adapter.has_native_screen
    mode = _mr(st, "/printer/objects/query?save_variables")["result"]["status"]["save_variables"]["variables"].get("display_off") if native else None
    nozzle_type = printer_state.recorded_nozzle_type(st, adapter)
    st = _with_gcode_temperatures(st, text, recorded_temps, lines=lines, adapter=adapter)
    from ..core.printer_state import _material_temperature_contract
    try:
        _material_temperature_contract(st)
    except RuntimeError as exc:
        errors.append(str(exc))
    from ..core.nozzle import effective_nozzle_temperature
    effective_hotend = effective_nozzle_temperature(nozzle_type, st["temps_c"]["nozzle"])
    if not native:
        pass  # no native screen: no MD5 or startup-heater contract
    elif mode == 0:
        if not zmod_md5_valid(p):
            errors.append("native screen requires valid ZMod MD5 checksum")
        if not native_heater_lines_valid(text, st["temps_c"]["bed"], effective_hotend, adapter):
            errors.append("native screen requires immediate startup M190 Sbed / M104 Snozzle T0 consistent with START_PRINT; later heaters do not count")
    elif mode != 1:
        errors.append(f"unknown display_off mode {mode!r}; refusing hardware-dependent G-code validation")
    config=lines.config_value
    u1 = getattr(adapter, 'key', None) == 'snapmaker.u1'
    if u1:
        from ..printers.snapmaker import startup as u1_startup
        # Klipper's own reading of the tool lines, from the U1's cached command scan.
        nozzle_errors = u1_startup.head_nozzle_problems(text, adapter, st["nozzle"]["diameter_mm"])
        nozzle = f'{float(st["nozzle"]["diameter_mm"]):g}'
    else:
        nozzle_errors, nozzle = _config_nozzle_problems(text, lines, adapter, st["nozzle"]["diameter_mm"], 'live')
    errors += nozzle_errors
    nozzle_value = None if nozzle_errors else float(st["nozzle"]["diameter_mm"])
    material=config("filament_type")
    if native:
        validate_materials = adapter.native.validate_materials
        try:
            validate_materials(text, material, st)
        except RuntimeError as exc:
            errors.append(str(exc))
    else:
        _refuse_multicolor(text, adapter)
        from ..core.orca_config import split_config_list
        try:
            # Orca quotes a material with a space: `"Silk PLA"` is the material Silk PLA.
            listed = split_config_list(material)
        except ValueError:
            listed = []
        if len(listed) == 1:
            material = listed[0]
        # The active-spool record is legitimately empty (fresh install, unassign).
        spool_material = (st.get("spool") or {}).get("material")
        if len(listed) > 1 and adapter.tool_based:
            maps = callable(getattr(adapter, "tool_head_map", None))
            heads = _live_tool_heads(adapter, st) if maps else None
            errors += _tool_material_problems(text, listed, st, spool_material, heads=heads,
                                              map_known=heads is not None or not maps,
                                              names_first=u1 and u1_startup.is_native(text))
        elif not printer_state.same_material(material, spool_material):
            # A warning the operator may accept at start, never a hard block (#1336).
            errors += material_accept.material_problem(material, spool_material)
    hotend,bed=effective_hotend,st["temps_c"]["bed"]
    octoprint = getattr(adapter, 'transport', None) == 'octoprint'
    if octoprint:
        errors += _slicer_owned_start_end_problems(lines, bed, hotend)
    elif not native:
        synthesis_problems = getattr(adapter, "start_synthesis_problems", None)
        if u1 and u1_startup.is_native(text):
            # The U1 firmware's PRINT_START takes no arguments (#2127): the native start heats
            # with explicit, awaited M190/M109 lines. Hold it to the U1 guard (foreign start
            # code, limits, the native start/end contract) and to the approved temperatures.
            from ..printers.snapmaker import guard as u1_guard
            from ..core.nozzle import effective_nozzle_temperature as _effective
            temps = st["temps_c"]
            hotends = (hotend, _effective(nozzle_type, float(temps.get("nozzle_initial_layer", temps["nozzle"]))))
            beds = (bed, temps.get("bed_initial_layer", bed))
            # Each head a tool-based slice used was sliced at its own spool's targets (recorded in the
            # job's provenance): hold that head to them, not to the one job-wide target (#2230).
            per_head, head_errors = u1_startup.recorded_head_temperatures(
                (recorded_temps or {}).get("tool_temperatures"), adapter.tool_count)
            errors += list(dict.fromkeys(
                head_errors + u1_guard.gcode_problems(text, adapter)
                + u1_startup.approved_temperature_problems(text, adapter, beds, hotends, per_head)))
        elif callable(synthesis_problems):
            # A firmware whose dispatcher synthesizes its print start from
            # the file (OpenCreator, #1490) has no start macro line to
            # match: verify the start the firmware would synthesize.
            errors += synthesis_problems(text, bed, hotend)
        else:
            errors += _start_macro_problems(text, lines, adapter, bed, hotend)
    elif not (_macro_starts_at(lines, 'PRINT_START', 'BED', 'HOTEND', bed, hotend) or
              _macro_starts_at(lines, 'START_PRINT', 'BED_TEMP', 'EXTRUDER_TEMP', bed, hotend)):
        errors.append(f"missing START_PRINT/PRINT_START matching bed {bed} and effective hotend {hotend}")
    if getattr(adapter, "firmware_owned_end", False) or octoprint:
        pass  # Print end is firmware-owned (OpenCreator's dispatcher runs
        # C5_PRINT_STOP itself), or was checked above (OctoPrint).
    elif native:
        if not any(lines.search(rf'^{name}(?:\s|$)', name) for name in ('PRINT_END', 'END_PRINT')):
            errors.append("missing END_PRINT/PRINT_END safe end sequence")
    else:
        errors += _end_macro_problems(lines, adapter)
    try:
        bounds=cached_motion_bounds(raw, text)
    except RuntimeError as exc:
        errors.append(f"toolpath bounds unavailable: {exc}")
        bounds=None
    if bounds:
        try:
            limits = printer_geometry.axis_limits_mm(st, (getattr(adapter, "config", {}) or {}).get("printer", {}))
        except ValueError as exc:
            errors.append(str(exc))
        else:
            for axis in "xyz":
                low, high = bounds[axis]
                limit_low, limit_high = map(float, limits[axis])
                if low < limit_low - 1e-3 or high > limit_high + 1e-3:
                    errors.append(f"{axis.upper()} bounds {low:.3f}..{high:.3f} exceed "
                                  f"{limit_low:.3f}..{limit_high:.3f}")
    first_layer_height=config("first_layer_height") or config("initial_layer_print_height")
    try:
        if first_layer_height is None or float(first_layer_height)<=0:
            errors.append(f"invalid first_layer_height {first_layer_height!r}")
    except ValueError:
        errors.append(f"invalid first_layer_height {first_layer_height!r}")
    # Lines narrower than 90% of the orifice are refused, first layer and body alike.
    if nozzle_value is not None:
        floor=0.9*nozzle_value
        # The first six ;LAYER_CHANGE pieces are all this check reads (layer 0,
        # the first layer, layers 2-5); the scan already knows where they are.
        layers, layer_count = lines.split(';LAYER_CHANGE', 6)
        # Orca (notably with Arachne walls) writes ;WIDTH only when it changes, so a
        # layer can inherit its width from an earlier one. Carry the width in effect
        # across layers and count it once per structural feature (;TYPE) as well.
        carried = [None]
        def structural_widths(block):
            # Gap infill deliberately fills spaces narrower than the nozzle. Its
            # transition count is not a wall-flow measurement; never remove model
            # features merely to raise this metadata median.
            role = None
            widths = []
            # The width in effect when a feature starts is inherited, but it
            # counts for that feature only once extrusion actually uses it: a
            # ;WIDTH line that follows replaces it before any plastic is laid,
            # so counting it anyway would credit the feature with the previous
            # feature's width and could lift the median past the floor (P2-66).
            inherited = None
            for line in block.splitlines():
                if line.startswith(";TYPE:"):
                    role = line[6:].strip().casefold()
                    inherited = carried[0]
                elif line.startswith(";WIDTH:"):
                    carried[0] = float(line[7:])
                    inherited = None
                    if role not in ("gap infill", "gap fill"):
                        widths.append(carried[0])
                elif inherited is not None and re.match(r'G[01] [^;]*E[0-9.]*[1-9]', line):
                    if role not in ("gap infill", "gap fill"):
                        widths.append(inherited)
                    inherited = None
            if not widths and carried[0] is not None and role not in ("gap infill", "gap fill") \
                    and re.search(r'^G[01] [^;\n]*E[0-9.]*[1-9]', block, re.M):
                # Extrudes with no new ;TYPE/;WIDTH line: the width in effect still applies.
                widths.append(carried[0])
            return widths
        structural_widths(layers[0] if layers else "")
        first=structural_widths(layers[1] if layer_count>1 else "")
        body=structural_widths("".join(layers[2:6]))
        for name,ws in (("first layer",first),("layers 2-5",body)):
            if name == "layers 2-5" and layer_count <= 2:
                # Single-layer test print (e.g. first-layer calibration pad) has no subsequent layers
                continue
            if not ws:
                errors.append(f"missing {name} WIDTH metadata")
                continue
            med=sorted(ws)[len(ws)//2]
            if med<floor: errors.append(f"{name} line width {med:.2f} mm < {floor:.2f} mm (90% of {nozzle} nozzle): starved extrusion, reslice")
    if errors: raise RuntimeError(material_accept.message(errors, "the G-code did not pass its safety checks: "))
    print(f"G-CODE OK: {p.name} | {printer_state.summary(st)}")
    return True


def _recorded_temperatures(job, gcode_path):
    """The temperatures a job's artifact was sliced at, from its slice provenance (P2-275).

    The single-plate provenance lives on the job; a split job's lives on
    the derived_plates row for this file. None when the job records none —
    artifacts sliced before temperatures were preserved verify as before.
    """
    if not isinstance(job, dict):
        return None
    target = str(gcode_path)
    provenance = None
    if str(job.get('gcode') or '') == target:
        provenance = job.get('provenance')
    else:
        for row in job.get('derived_plates') or []:
            if isinstance(row, dict) and str(row.get('gcode')) == target:
                provenance = row.get('provenance')
                break
    temps = (provenance or {}).get('temperatures') if isinstance(provenance, dict) else None
    if isinstance(temps, dict):
        layers = (provenance or {}).get('layer_temperatures')
        result = dict(temps)
        if isinstance(layers, dict):
            nozzle = layers.get('nozzle', temps.get('nozzle'))
            bed = layers.get('bed', temps.get('bed'))
            if nozzle is not None:
                result['nozzle_initial_layer'] = nozzle
            if bed is not None:
                result['bed_initial_layer'] = bed
        if 'tool_temperatures' in provenance:
            # A tool-based slice's per-toolhead hotend targets; the launch check validates their shape.
            result['tool_temperatures'] = provenance['tool_temperatures']
        return result


def _verification_facts_digest(state):
    """Digest of the hardware facts a full verification was checked against.

    The nozzle diameter and type (the embedded nozzle check and the heater
    limit), the axis limits and print height (the bounds check) and the
    bounds parser version. A change to any of them after slicing means the
    earlier verdict says nothing about the printer as it is now.
    """
    state = state or {}
    nozzle = state.get("nozzle") or {}
    facts = {"nozzle_diameter_mm": nozzle.get("diameter_mm"), "nozzle_type": nozzle.get("type"),
             "axis_limits_mm": state.get("axis_limits_mm"),
             "max_print_height_mm": state.get("max_print_height_mm"),
             "bounds_parser": BOUNDS_PARSER_VERSION}
    return hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _full_verified_marker(gcode_sha, state):
    """The gcode_full_verified_sha256 value: the artifact digest bound to the
    hardware facts it was verified against (``<sha>+<facts digest>``)."""
    return f"{gcode_sha}+{_verification_facts_digest(state)}"


def _verify_state(state, printer_id):
    """The hardware record verify_gcode checks against on this route, or None
    when it cannot be read (then no skip is taken and no marker is written)."""
    try:
        if printer_id:
            return state if state is not None else printer_state.load(printer_id)
        return printer_state.load(settings.default_printer_id())
    except Exception:
        return None


def _already_verified_artifact(job, gcode_path, state=None):
    """True only when the full verification already passed on these bytes (#925).

    The evidence is threefold: ``gcode_verified`` must be true, the
    artifact's current SHA-256 must equal the bound
    ``artifact_binding.gcode_sha256`` (the plain digest for a single
    artifact, or this plate's entry of the per-plate digest map for a
    split job), and ``gcode_full_verified_sha256`` must name that same
    digest bound to the current hardware facts (_full_verified_marker:
    nozzle, axis limits, parser version), so a nozzle swap, a changed bed
    limit or a parser upgrade after slicing forces the full verification
    again; a marker written before the facts were bound (a bare digest)
    never matches. The marker is recorded only by _verify_routed after the full
    verify_gcode — including its first-layer and line-width checks — has
    passed on the artifact; slice paths that run only the offline verify
    set ``gcode_verified`` without it, so their artifacts still get the
    full launch verification. Anything else (no job, no binding, an
    unverified job, a missing or stale marker, a malformed binding, a
    changed file) is not evidence and returns False, so the caller runs
    the full verification exactly as before.
    """
    if not isinstance(job, dict) or job.get('gcode_verified') is not True or not isinstance(state, dict):
        return False
    binding = job.get('artifact_binding')
    if not isinstance(binding, dict):
        return False
    stored = binding.get('gcode_sha256')
    if isinstance(stored, dict):
        stored = None
        target = str(gcode_path)
        for row in job.get('derived_plates') or []:
            if isinstance(row, dict) and str(row.get('gcode')) == target:
                key = str(row.get('binding_key') or row.get('slot'))
                digest = binding['gcode_sha256'].get(key)
                stored = digest if isinstance(digest, str) else None
                break
    if not isinstance(stored, str) or not stored:
        return False
    if job.get('gcode_full_verified_sha256') != _full_verified_marker(stored, state):
        return False
    try:
        return GcodeArtifact.of(gcode_path).sha256 == stored
    except OSError:
        return False


def _run_live_printer_check(adapter, state, printer_id):
    """printer_state.check exactly as verify_gcode runs it (live hardware record).

    The verified-artifact skip in _verify_routed replaces only the G-code
    body parse; the live check — live nozzle, pressure advance and probe
    calibration against the hardware record — still runs, with the same
    routing and the same refusal text verify_gcode produces.
    """
    if printer_id:
        use_adapter = adapter or printers.current()
        use_state = state if state is not None else printer_state.load(printer_id)
    else:
        use_adapter = printers.current()
        use_state = printer_state.load(settings.default_printer_id())
    offline = use_adapter.connection in ('offline', 'bambulab_lan', 'prusalink', 'elegoo_sdcp', 'flashforge_stock')
    live_kw = {'live': False} if offline else {}
    if printer_id:
        ok, probs, facts = printer_state.check(use_state, printer_id=printer_id, adapter=use_adapter, **live_kw)
    else:
        ok, probs, facts = printer_state.check(use_state, **live_kw)
    _print_check_warnings(facts)
    if not ok:
        raise RuntimeError("the printer check did not pass:\n  " + "\n  ".join(probs))


@GcodeArtifact.read_once
def _verify_routed(gcode_path, adapter, state, printer_id, job=None):
    """verify_gcode for a launch path that already resolved its printer.

    A job naming a roster printer verifies against that printer's adapter
    and hardware record (SAFE-4 / P1-75); anything else verifies exactly
    as before, against the configured printer. A job's recorded slice
    temperatures ride along so the verify checks the artifact against
    what it was sliced at (P2-275).

    #925: when the full verification already passed on this exact
    artifact (see _already_verified_artifact), the G-code body is not
    re-parsed for the offline bounds/tool checks — slicing ran them on
    these bytes seconds earlier. Only the body parse is skipped: the
    live printer_state.check verify_gcode performs still runs here, and
    the launch paths around this call keep their own live guards
    (idle/mesh/readiness checks, require_current_artifact's recipe and
    binding re-checks, the embedded tool-map read). A SHA mismatch, a
    missing verified flag or a missing full-verification marker falls
    back to the full verification below. The result mirrors the offline
    shape verify_gcode returns for the offline/LAN families, with
    skipped_reparse naming what was skipped.

    A successful full verification records the artifact's digest in the
    job's gcode_full_verified_sha256 marker, so a later launch of the
    same bytes can take the skip; callers that persist the job (slice,
    remap) persist the marker with it.
    """
    facts_state = _verify_state(state, printer_id) if isinstance(job, dict) else None
    if _already_verified_artifact(job, gcode_path, facts_state):
        _run_live_printer_check(adapter, state, printer_id)
        connection = getattr(adapter, 'connection', None) or 'offline'
        return {'offline': True, 'connection': connection, 'skipped_reparse': True}
    recorded = _recorded_temperatures(job, gcode_path)
    kw = {'recorded_temps': recorded} if recorded else {}
    selection = job.get('filament_selection') if isinstance(job, dict) else None
    if (isinstance(selection, dict) and selection.get('slot') is not None and isinstance(state, dict)
            and printer_state.with_artifact_spool(state, None, slot=selection['slot']) is not state):
        # An empty active-spool record is filled from the job's slot (#1524
        # review). Passed only when it fills, so every other call keeps its
        # exact legacy shape.
        kw['slot'] = selection['slot']
    if printer_id:
        result = verify_gcode(gcode_path, adapter=adapter, state=state, printer_id=printer_id, **kw)
    else:
        result = verify_gcode(gcode_path, **kw)
    if isinstance(job, dict) and isinstance(facts_state, dict) and not material_accept.used():
        # An accepted material warning is this run's answer, not a property of the
        # artifact: the full-verification marker is recorded only for a clean pass.
        try:
            job['gcode_full_verified_sha256'] = _full_verified_marker(GcodeArtifact.of(gcode_path).sha256, facts_state)
        except OSError:
            logger.debug("Best-effort recovery from OSError", exc_info=True)
    if material_accept.used():
        _after_material_accept(gcode_path, adapter, state)
    return result


def _after_material_accept(gcode_path, adapter, state):
    """An accepted material warning waives nothing else (#1336).

    The printer's mechanical limits (axis bounds, heater maxima) hold as on a
    yolo start, and the loaded material is checked against the fitted nozzle
    and the result shown: abrasive filament on a brass nozzle is its own
    warning, accepted on its own.
    """
    from ..launch.gates import require_mechanical_limits  # launch imports gcode, not the reverse
    require_mechanical_limits(gcode_path, state, adapter)
    material_accept.recheck_loaded_nozzle(printer_state.recorded_nozzle_type(state or {}, adapter),
                                          ((state or {}).get('spool') or {}).get('material'))


def sovol_style_start_matches(text, bed, hotend, lines=None):
    """Whether a START_PRINT-led job (Sovol stock style, issue #612) proves its temperatures.

    Sovol's own profiles lead with START_PRINT, not the PRINT_START BED/HOTEND
    form Print Handy's Klipper templates emit. Two shapes prove the job's
    temperatures, and only these:

    - START_PRINT carrying BED_TEMP=<bed> EXTRUDER_TEMP=<hotend> arguments, or
    - a bare START_PRINT whose first M190 (bed wait) and first M109 (nozzle
      wait) lines carry the temperatures — the shape the Sovol Zero profiles
      emit, where the macro takes no temperature arguments at all.

    A START_PRINT that carries temperature arguments which disagree never
    passes on its heater lines: the macro would run with its arguments, so
    the arguments are the contract the file states.
    """
    if lines is None:
        from ..core.gcode_lines import GcodeLines
        lines = GcodeLines(text, ('START_PRINT', 'M190', 'M109'))
    m = lines.search(r'^START_PRINT\b\s*([^;]*)', 'START_PRINT')
    if not m:
        return False
    args = dict(re.findall(r'([A-Z_]+)=([+-]?(?:\d+(?:\.\d*)?|\.\d+))', m.group(1)))
    if 'BED_TEMP' in args or 'EXTRUDER_TEMP' in args:
        try:
            return (math.isclose(float(args.get('BED_TEMP', 'nan')), float(bed), abs_tol=1e-3) and
                    math.isclose(float(args.get('EXTRUDER_TEMP', 'nan')), float(hotend), abs_tol=1e-3))
        except ValueError:
            return False

    def first_temp(command):
        match = lines.search(rf'^{command}\s+S([+-]?(?:\d+(?:\.\d*)?|\.\d+))', command)
        return float(match.group(1)) if match else None

    bed_line, hotend_line = first_temp('M190'), first_temp('M109')
    return (bed_line is not None and hotend_line is not None and
            math.isclose(bed_line, float(bed), abs_tol=1e-3) and
            math.isclose(hotend_line, float(hotend), abs_tol=1e-3))
