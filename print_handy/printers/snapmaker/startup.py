"""Checks of a U1 native start and end against what the U1 firmware macros really do.

Read from a live U1 (firmware 2.1.2 paxx12 build, Moonraker ``configfile``, 2026-12-13):

- ``PRINT_START`` takes no parameters. Its body ignores ``params``, so a ``BED=``/``HOTEND=``
  argument sets no temperature. It runs ``FLOW_APPLY_CALIBRATE_K`` for each toolhead, clears the
  auto-feed temperatures and expands every ``_PRINT_START_*`` section.
- ``SM_PRINT_AUTO_FEED``, ``SM_PRINT_EXTRUDER_PREHEAT`` and ``SM_PRINT_CHECK_SWITCH_EXTRUDER``
  act only on heads flagged in ``print_task_config['extruders_used']``. That flag is set by the
  printer's own print task. A job started straight through Moonraker was observed with every flag
  false, so a file cannot prove from its own bytes that those macros feed or preheat a head.
  Snapmaker's published source (u1-klipper ec74215dee20, firmware 2.2.0) puts
  ``SM_PRINT_FLOW_CALIBRATE`` and ``SM_PRINT_PREEXTRUDE_FILAMENT`` under the same flag.
- ``SM_PRINT_START_LINE`` does nothing without ``TARGET_TEMP``. ``SM_PRINT_START_LINE_EXTRUDER_n``
  defaults ``TARGET_TEMP`` to 250 and waits for it with ``M109``, which is above a PLA target.
- ``PRINT_END`` takes no parameters, lifts Z, parks, runs ``TURN_OFF_HEATERS`` and ``M84`` itself.

The checks run only on a file that uses the native vocabulary (a bare ``PRINT_START`` or any
``SM_PRINT_*`` line). A file in another start style is left to the older guard, unchanged.
"""
from __future__ import annotations

import logging
import math
import os
import re

from .. import job_checks

logger = logging.getLogger(__name__)

_BLOCK_END = re.compile(r"^; (?:EXECUTABLE_BLOCK_END|CONFIG_BLOCK_START)\b")
_SPOOL_ONLY = re.compile(r"^(?:SET_PRINT_AUTO_BED_LEVELING|SET_TIME_LAPSE_CAMERA|EXCLUDE_OBJECT_DEFINE|"
                         r"M73|M106|M107|M82|M83|G90|G91|G21|M204)\b")
# Extrusion (any signed or decimal E), heating, a tool change or a Snapmaker SM_* macro (several heat or
# extrude): none may follow PRINT_END. Real U1 files end with TIMELAPSE_STOP and M73, which stay allowed.
_AFTER_END = re.compile(r"(?:G[0-3]\b.*\bE[-+]?\.?\d|M10[49]\b|M1[49]0\b|T\d|SM_\w+)")
_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)"
_DEFAULT_START_LINE_TEMP = 250.0
_PREHEAT_FLOOR_C = 140.0
# Compiled once: the checks below run per command line, over a million lines on a large print, and an
# inline pattern string pays the re module's cache lookup on every call.
_CLASSIC = re.compile(r"[GMTgmt][-+]?\d")
_TEXT_COMMAND = re.compile(r"[Mm]11[78]\b")
_WORD = re.compile(r"[A-Za-z][^A-Za-z\s]*")
# A classic command already in Klipper's reading (upper-case letters, one space between words, ASCII
# only so upper() cannot change a character): _spaced would rebuild exactly this string, so it is
# returned as is. Almost every line a slicer writes is one.
_ALREADY_SPACED = re.compile(r"[GMT][-+]?[0-9][!-@\[-`{-~]*(?: [A-Z][!-@\[-`{-~]*)*")
_ARG = re.compile(r"\b([A-Za-z_]+)=(\S+)")
_PARAMS = {letter: re.compile(rf"(?<![A-Za-z_]){letter}({_NUMBER})(?![\w.])") for letter in "TSR"}
_PRINT_START = re.compile(r"PRINT_START\b")
_PRINT_END = re.compile(r"PRINT_END\b")
_TOOL = re.compile(r"T\d+")
_TOOL_WORD = re.compile(r"\bT(-?\d+)\b")
_NOZZLE_HEATER = re.compile(r"M10[49]\b")
_BED_HEATER = re.compile(r"M1[49]0\b")
_KLIPPER_HEATER = re.compile(r"(?:SET_HEATER_TEMPERATURE|TEMPERATURE_WAIT)\b")
_SIGNED_INT = re.compile(r"[-+]?\d+")
_DIGITS = re.compile(r"\d+")
_START_LINE = re.compile(r"SM_PRINT_START_LINE(?:_EXTRUDER_(\d))?\b")
_PREHEAT = re.compile(r"SM_PRINT_EXTRUDER_PREHEAT\b")
_EXTRUSION = re.compile(r"G[0-3]\b.*\bE([-+]?(?:\d+\.?\d*|\.\d+))")

# The last text parsed and its commands. One guard pass asks for the same file's commands about eight
# times (is_native, native_problems, used_heads, ...), and a large print has over a million lines.
# The entry holds the text itself and is matched by identity or equality, never by id() alone, so a
# different text (even one of the same length, or one at a recycled address) is never served stale
# commands. One entry only: it keeps a large file's commands alive until the next file is checked.
_last_parsed = None


def _commands(text):
    """(lineno, command line without comment) for every executable line up to the config block.

    A tuple, shared between callers of the same text, so no caller can change another's commands.
    """
    global _last_parsed
    cached = _last_parsed
    if cached is not None and (cached[0] is text or cached[0] == text):
        return cached[1]
    commands = _parse_commands(text)
    _last_parsed = (text, commands)
    return commands


def _parse_commands(text):
    """_commands without the cache: one pass over every line of text, natively when it can (#2154)."""
    commands = _native_read(text, check_view=False)
    return commands if commands is not None else _parse_commands_python(text)


def _parse_commands_python(text):
    """The Python reading of every line: the contract of the native reader, its fallback and test oracle."""
    out = []
    append, block_end, spaced = out.append, _BLOCK_END.match, _spaced
    for number, raw in enumerate(text.splitlines(), 1):
        if not raw:
            continue
        if raw[0] == ";":  # a comment line: only the block markers matter
            if block_end(raw):
                break
            continue
        line = spaced(raw.split(";", 1)[0].strip())
        if line:
            append((number, line))
    return tuple(out)


# The native reader (#2154): the Rust port of _parse_commands_python (and of the guard's line-start
# searches, guard._has_marker and guard._numbers) in the bounds extension
# (print_handy.core._bounds_native, native/bounds/src/u1_gcode.rs), under the bounds parser's rules
# (print_handy.gcode.bounds): only for pure-ASCII text, only when the extension imports, reports the
# expected U1_GCODE_VERSION and passes the golden self-check, and never when
# PRINT_HANDY_BOUNDS_IMPL=python. Any native error falls back to Python, is logged, and disables the
# native reader for the rest of the process; PRINT_HANDY_BOUNDS_IMPL=native makes a missing, mismatched
# or failing extension an error instead. Non-ASCII text is read in Python under every setting: the
# patterns here are Unicode-aware and the port implements their ASCII subset, so this is how the two
# stay equal, not a fallback from a fault.
U1_GCODE_VERSION = 1
_NEVER_SWALLOW = (KeyboardInterrupt, SystemExit, GeneratorExit)
_SELF_CHECK = (
    ("G1X10Y10E1\nm104 t2 s220 ; hot\n; c\n  ; x\nprint_start\r\nM117 a  b\n\x0bT1\n; CONFIG_BLOCK_START\nT3\n",
     False, ((1, "G1 X10 Y10 E1"), (2, "M104 T2 S220"), (5, "PRINT_START"), (6, "M117 a  b"), (8, "T1"))),
    ("M73 P0\nG1 X1 E1\nPRINT_START\nT0\nG1 X1\nG1 X2 E1\nG1 X3 E1\nM104 S200\nG1 X4 E.5\nG1 X5 E1\n"
     "PRINT_END\nG1 X6 E1\n", True,
     ((1, "M73 P0"), (2, "G1 X1 E1"), (3, "PRINT_START"), (4, "T0"), (6, "G1 X2 E1"), (8, "M104 S200"),
      (9, "G1 X4 E.5"), (11, "PRINT_END"), (12, "G1 X6 E1"))),
)
_SELF_CHECK_SCAN = ("M104 S200 R.5 ; S999\n m104s210\nM1040 S1\n\tstart_print\nM190 S60\rM190 S70\n;project_file\n",
                    ("START_PRINT", "project_file"), ("M104", "M190"),
                    ((True, False), ((200.0, 0.5, 210.0), (60.0, 70.0))))
_native_module = None
_native_broken = False


def _bounds_impl_setting():
    return os.environ.get("PRINT_HANDY_BOUNDS_IMPL", "auto").strip().lower()


def _load_native():
    global _native_module, _native_broken
    if _native_module is not None or _native_broken:
        return _native_module
    try:
        from ...core import _bounds_native as module
        if getattr(module, "U1_GCODE_VERSION", None) != U1_GCODE_VERSION:
            raise ValueError(f"native U1 G-code reader version {getattr(module, 'U1_GCODE_VERSION', None)!r} "
                             f"!= expected {U1_GCODE_VERSION}")
        for text, check_view, expected in _SELF_CHECK:
            got = module.u1_commands(text, check_view)
            if tuple(got) != expected:
                raise ValueError(f"native U1 G-code reader self-check mismatch for {text!r}: {got!r}")
        text, markers, commands, expected = _SELF_CHECK_SCAN
        found, values = module.u1_guard_scan(text, list(markers), list(commands))
        if (tuple(found), tuple(map(tuple, values))) != expected:
            raise ValueError(f"native U1 guard scan self-check mismatch: {found!r}, {values!r}")
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        _native_broken = True
        if _bounds_impl_setting() == "native":
            raise RuntimeError(f"native U1 G-code reader required but unavailable: {exc}") from exc
        logger.debug("native U1 G-code reader unavailable, using Python: %s", exc)
        return None
    _native_module = module
    return module


def _reset_native_cache():
    """Forget the cached native module (tests only)."""
    global _native_module, _native_broken
    _native_module = None
    _native_broken = False


def _native_read(text, check_view):
    """The native reader's commands of text (all of them, or the check view), or None: Python reads it."""
    return _native_call(text, "u1_commands", text, check_view)


def _native_guard_scan(text, markers, commands):
    """([found, ...] per marker, [[target, ...] per command]) of guard's line-start searches, or None."""
    return _native_call(text, "u1_guard_scan", text, list(markers), list(commands))


def _native_call(text, function, *args):
    """The native function's answer for text, or None when Python must read it."""
    global _native_broken
    setting = _bounds_impl_setting()
    if setting == "python" or not isinstance(text, str) or not text.isascii():
        return None
    required = setting == "native"
    if _native_broken:
        if required:
            raise RuntimeError("native U1 G-code reader required but unavailable: "
                               "disabled after an earlier failure in this process")
        return None
    module = _load_native()
    if module is None:
        return None
    try:
        answer = getattr(module, function)(*args)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        _native_broken = True
        if required:
            raise RuntimeError(f"native U1 G-code reader required but failed: {exc!r}") from exc
        logger.warning("native U1 G-code reader failed (%r); using Python", exc)
        return None
    return answer


# The last text the native reader gave a check view of, and that view: the same one-entry rules as
# _last_parsed (identity or equality of the text itself, never id()).
_last_checked = None


def _check_commands(text):
    """The commands the checks below read: _commands(text), or the native reader's check view of it.

    A large print is almost all G0-G3 moves. The view leaves out those between the first PRINT_START and
    the first PRINT_END, except an extruding one (_extrudes) that is the first since any other command.
    No check here can tell the difference: none matches a move with any pattern but _extrudes there (the
    early-line check reads only lines before the first PRINT_START, the after-end check only lines after
    the first PRINT_END, and the view keeps both), and in a run of moves with no other command between
    them only the first extruding one can change what a check finds: the selected head, its targets and
    waits change only at a T<n> line or a heater command, so a later extruding move of the run finds its
    head already judged, or the same state in which the first one was not judged, and adds nothing. A check
    that reads those moves any other way must read _commands(text), or change the view in
    native/bounds/src/u1_gcode.rs and U1_GCODE_VERSION. Under PRINT_HANDY_BOUNDS_IMPL=python, for
    non-ASCII text, or without the extension, this is _commands(text) itself.
    """
    global _last_checked
    if _bounds_impl_setting() != "python" and isinstance(text, str) and text.isascii():
        cached = _last_checked
        if cached is not None and (cached[0] is text or cached[0] == text):
            return cached[1]
        view = _native_read(text, check_view=True)
        if view is not None:
            _last_checked = (text, view)
            return view
    return _commands(text)


def _spaced(line):
    """A command in Klipper's own reading: its name upper case, a classic command one word per letter.

    Klipper matches command names without regard to case and splits a classic command at each
    letter, so `G1X10Y10E1`, `m104 t2 s220` and `print_start` run like `G1 X10 Y10 E1`,
    `M104 T2 S220` and `PRINT_START`; every check here reads that form. An extended command keeps
    its arguments as written (_args reads their names without regard to case).
    """
    if _ALREADY_SPACED.fullmatch(line):
        return line
    if not _CLASSIC.match(line) or _TEXT_COMMAND.match(line):  # M117/M118 carry text
        name, _, rest = line.partition(" ")
        return name.upper() + (" " + rest if rest else "")
    words = _WORD.findall(line)
    return " ".join(word[0].upper() + word[1:] for word in words)


def _args(line):
    return {key.upper(): value for key, value in _ARG.findall(line)}


def _param(line, letter):
    # Klipper reads a value with float(), so a sign and a bare or trailing point are accepted.
    pattern = _PARAMS.get(letter)
    match = pattern.search(line) if pattern else re.search(rf"(?<![A-Za-z_]){letter}({_NUMBER})(?![\w.])", line)
    return float(match.group(1)) if match else None


def is_native(text):
    # Classify parameterized calls as native too: PRINT_START ignores every parameter on the live U1.
    # native_problems then refuses those arguments instead of letting them escape this verifier.
    return any(_PRINT_START.match(line) or line.startswith("SM_PRINT_")
               for _, line in _check_commands(text))


def _tool_values(text, key, count):
    """Per-tool values of an Orca config key, or [] when the file does not resolve one per tool.

    Orca writes one value per filament: four on a four-filament project, one on a single-filament
    project, which then applies to whichever head prints it.
    """
    values = job_checks._config_numbers(text, key)
    if len(values) == 1:
        return values * count
    return values if len(values) == count else []


def _extrudes(line):
    """A G0-G3 move that pushes filament (a positive E value)."""
    match = _EXTRUSION.match(line)
    return bool(match) and float(match.group(1)) > 0


# The guard asks native_problems for one text twice (gcode_problems, then unverified_facts) and the
# launch verify asks again; every pass is a full walk of a million commands. The answer depends only on
# the text, the adapter's facts and the state, so the last answer is kept for the same three (#2147).
_last_native = None


def _state_key(state):
    """A comparable snapshot of what native_problems reads from state, or None if it cannot be made."""
    live = (state or {}).get("snapmaker_live") if isinstance(state, dict) or state is None else None
    if live is not None and not isinstance(live, dict):
        return None  # an odd state is simply not cached; native_problems reads it as before
    return repr(sorted((live or {}).items(), key=lambda kv: repr(kv[0])))


def native_problems(text, adapter, state=None):
    """(problems, unverified) for a native U1 file. Both are lists of strings; [] when not native.

    Each call returns new lists, so a caller may change its copy.
    """
    global _last_native
    key = (adapter.label, adapter.tool_count, float(adapter.fact("max_hotend_c")), _state_key(state))
    cached = _last_native
    if key[-1] is not None and cached is not None and cached[1] == key and (cached[0] is text or cached[0] == text):
        return list(cached[2][0]), list(cached[2][1])
    result = _native_problems(text, adapter, state)
    if key[-1] is not None:
        _last_native = (text, key, (tuple(result[0]), tuple(result[1])))
    return result


def _native_problems(text, adapter, state=None):
    if not is_native(text):
        return [], []
    name, count = adapter.label, adapter.tool_count
    cmds = _check_commands(text)
    problems, unverified = [], []
    live = (state or {}).get("snapmaker_live") or {}

    starts = [(n, line) for n, line in cmds if _PRINT_START.match(line)]
    if len(starts) != 1:
        problems.append(f"a {name} native file must call PRINT_START exactly once, found {len(starts)}")
    for _, line in starts:
        if line != "PRINT_START":
            problems.append(f"PRINT_START takes no arguments on a {name} (the firmware macro ignores them, "
                            f"so {line!r} would set no temperature)")
    if starts:
        # Only the slicer's setup lines may come first. Anything else (a move, a heater, a tool change, or
        # any firmware macro, many of which move or heat) runs before PRINT_START has homed and heated.
        early = next((line for n, line in cmds if n < starts[0][0] and not _SPOOL_ONLY.match(line)), None)
        if early is not None:
            problems.append(f"{early.split()[0]} comes before PRINT_START; only the slicer's setup lines "
                            "(object labels, progress, fan, units and modes) may run first")
    ends = [(n, line) for n, line in cmds if _PRINT_END.match(line)]
    if len(ends) != 1 or (ends and ends[0][1] != "PRINT_END"):
        problems.append(f"a {name} native file must end with one bare PRINT_END, found {len(ends)}")
    elif starts and ends[0][0] < starts[0][0]:
        problems.append("PRINT_END comes before PRINT_START")
    elif any(_AFTER_END.match(line) and n > ends[0][0] for n, line in cmds):
        problems.append("extrusion, heating, a tool change or an SM_* macro follows PRINT_END")

    # Tool indexes stay on the four heads.
    seen = set()
    for _number, line in cmds:
        if _TOOL.fullmatch(line):
            seen.add(int(line[1:]))
        for token in _TOOL_WORD.findall(line) if _NOZZLE_HEATER.match(line) else ():
            seen.add(int(token))
        if not line.startswith("SM_"):
            continue  # only an SM_* macro's EXTRUDER= or INDEX= names a head
        for key, value in _args(line).items():
            if key in ("EXTRUDER", "INDEX") and _SIGNED_INT.fullmatch(value):
                seen.add(int(value))
    bad = sorted(t for t in seen if not 0 <= t < count)
    if bad:
        problems.append(f"{name} has toolheads T0-T{count - 1}; the file uses " + ", ".join(f"T{t}" for t in bad))

    # Klipper's own heater commands are never written by Snapmaker's Orca and are not range-checked here.
    for _, line in cmds:
        if _KLIPPER_HEATER.match(line):
            problems.append(f"{line.split()[0]} sets a heater outside the checked M104/M109/M140/M190 commands; "
                            f"a {name} native file must use those")
            break

    # Nozzle targets per tool: a bare T/M104 S/M109 S applies to the selected head.
    normal = _tool_values(text, "nozzle_temperature", count)
    initial = _tool_values(text, "nozzle_temperature_initial_layer", count)
    ceiling = max(live.get("extruder_max_temp") or 0, 0) or float(adapter.fact("max_hotend_c"))
    selected, targets = None, {}
    for _, line in cmds:
        if _TOOL.fullmatch(line):
            selected = int(line[1:])
        elif _NOZZLE_HEATER.match(line):
            tool = _param(line, "T")
            tool = int(tool) if tool is not None else selected
            # M109 R is also a target (wait while cooling too), so both S and R are checked.
            for value in (_param(line, "S"), _param(line, "R")):
                if value is not None and value > 0:
                    targets.setdefault(tool, []).append(value)
    first_tool = next((int(line[1:]) for _, line in cmds if _TOOL.fullmatch(line)), None)
    if first_tool is None:
        problems.append("no T<n> line selects a toolhead; the file would print with whichever head is active")
    if not (normal and initial):
        problems.append("the file's nozzle_temperature and nozzle_temperature_initial_layer do not give one value "
                        "per toolhead, so no head's heater target can be checked against its profile")
    for tool, values in targets.items():
        if tool is None:
            problems.append("a heater command names no toolhead and none is selected yet")
            continue
        if not 0 <= tool < count:
            continue  # already reported above as an out-of-range tool
        if max(values) > ceiling + 1e-3:
            problems.append(f"T{tool} is heated to {max(values):g} C, over the {ceiling:g} C ceiling")
        if normal and initial:
            allowed = max(normal[tool], initial[tool], _PREHEAT_FLOOR_C)
            if max(values) > allowed + 1e-3:
                problems.append(f"T{tool} is heated to {max(values):g} C but its profile prints at "
                                f"{max(normal[tool], initial[tool]):g} C")
    if first_tool is not None and not 0 <= first_tool < count:
        first_tool = None  # already reported above as an out-of-range tool
    # Every head the file selects must reach a printing temperature, not only the first one, and before that
    # head first extrudes: a target set only after a cold head has printed does not count. A head first used
    # after the first layer is heated by Orca to its nozzle_temperature, so either profile value counts.
    used_heads = sorted({int(line[1:]) for _, line in cmds if _TOOL.fullmatch(line)} & set(range(count)))
    if normal and initial:
        def shown(tool):
            return f"first-layer {initial[tool]:g} C" + (
                f" or printing {normal[tool]:g} C" if not math.isclose(initial[tool], normal[tool]) else "")

        def reaches(tool, values):
            return any(math.isclose(v, w, abs_tol=1e-3) for v in values for w in (initial[tool], normal[tool]))

        # Per head, the latest target and whether an M109 waited for it: M104 only sets a target, so a head
        # counts as heated only when its latest target is a profile value that an M109 waited for.
        selected, latest, waited, judged, blind = None, {}, {}, set(), False
        for _, line in cmds:
            if _TOOL.fullmatch(line):
                selected = int(line[1:])
            elif _NOZZLE_HEATER.match(line):
                tool = _param(line, "T")
                tool = int(tool) if tool is not None else selected
                value = next((v for v in (_param(line, "R"), _param(line, "S")) if v is not None), None)
                if value is not None:
                    latest[tool], waited[tool] = value, line.startswith("M109")
            elif selected is None and not blind and _extrudes(line):
                blind = True
                problems.append("filament is extruded before any T<n> line selects a toolhead, so the head "
                                "and its temperature are unknown")
            elif selected in used_heads and selected not in judged and _extrudes(line):
                judged.add(selected)
                if selected not in latest or not reaches(selected, [latest[selected]]):
                    problems.append(f"T{selected} extrudes before it is heated to its {shown(selected)}")
                elif not waited[selected]:
                    problems.append(f"T{selected} extrudes after an M104 sets its {latest[selected]:g} C target "
                                    "but before an M109 waits for it")
        for tool in used_heads:
            if tool not in judged and not reaches(tool, targets.get(tool, [])):
                problems.append(f"T{tool} is never heated to its {shown(tool)}")

    # Purge macros: the firmware default of 250 C is not a PLA temperature.
    for _, line in cmds:
        match = _START_LINE.match(line)
        if not match:
            continue
        args = _args(line)
        if match.group(1) is None and "TARGET_TEMP" not in args:
            continue  # the dispatcher macro does nothing without TARGET_TEMP
        try:
            temp = float(args["TARGET_TEMP"]) if "TARGET_TEMP" in args else _DEFAULT_START_LINE_TEMP
        except ValueError:
            problems.append(f"{line!r}: TARGET_TEMP is not a number")
            continue
        head = int(match.group(1)) if match.group(1) is not None else (
            int(args["INDEX"]) if args.get("INDEX", "").isdigit() else first_tool)
        want = initial[head] if (initial and head is not None and 0 <= head < count) else None
        if want is None or not math.isclose(temp, want, abs_tol=1e-3):
            shown = "firmware default 250 C" if "TARGET_TEMP" not in args else f"{temp:g} C"
            problems.append(f"purge line {line!r} heats to {shown}, not the first-layer temperature"
                            + (f" {want:g} C" if want is not None else ""))

    # Preheat macro: TEMP heats the named head like an M104 would, so it is held to the same ceiling and profile.
    for _, line in cmds:
        if not _PREHEAT.match(line):
            continue
        args = _args(line)
        head = int(args["EXTRUDER"]) if _DIGITS.fullmatch(args.get("EXTRUDER", "")) else None
        if head is None or not 0 <= head < count:
            continue  # no head to hold it to; an out-of-range one is already reported above
        if "TEMP" not in args:
            unverified.append(f"{line!r} gives no TEMP, so the firmware's preheat temperature for T{head} "
                              "cannot be checked")
            continue
        try:
            temp = float(args["TEMP"])
        except ValueError:
            temp = math.nan
        if not math.isfinite(temp):
            problems.append(f"{line!r}: TEMP is not a number")
            continue
        if temp > ceiling + 1e-3:
            problems.append(f"{line!r} preheats T{head} to {temp:g} C, over the {ceiling:g} C ceiling")
        elif normal and initial and temp > max(normal[head], initial[head], _PREHEAT_FLOOR_C) + 1e-3:
            problems.append(f"{line!r} preheats T{head} to {temp:g} C but its profile prints at "
                            f"{max(normal[head], initial[head]):g} C")

    # Only T<n> selects a head for this job. Native Orca starts invoke EXTRUDER=0..3 helper macros on every
    # print; live U1 firmware gates them on print_task_config.extruders_used, so macro arguments alone do not
    # establish that a head is used and must not force material/sensor checks on idle heads.
    used = sorted({int(line[1:]) for _, line in cmds if _TOOL.fullmatch(line)} & set(range(count)))
    selected_heads = set(used)
    helper_heads = set()
    for _, line in cmds:
        if line.startswith("SM_"):
            for key, value in _args(line).items():
                if key in ("EXTRUDER", "INDEX") and value.isdigit() and int(value) < count:
                    helper_heads.add(int(value))
    flagged = live.get("extruders_used")
    if isinstance(flagged, (list, tuple)):
        used = sorted(selected_heads | {tool for tool in helper_heads
                                        if tool < len(flagged) and flagged[tool] is True})
    elif helper_heads - selected_heads:
        unverified.append("SM_* helper arguments mention additional heads, but without live "
                          "extruders_used flags their use cannot be determined")
    materials = live.get("tool_materials") or {}
    embedded = job_checks.embedded_materials(text)
    if materials and not embedded and used:
        # A live read was supplied but the file records no filament_type, so it cannot be matched: refuse.
        problems.append("the file records no filament_type, so the printer's reported material on "
                        + ", ".join(f"T{tool}" for tool in used) + " cannot be matched")
    elif materials and embedded and used:
        from ...core.printer_state import same_material
        for tool in used:
            # One recorded filament (a single-filament project) applies to whichever head prints it.
            listed = embedded[0] if len(embedded) == 1 else (embedded[tool] if tool < len(embedded) else None)
            loaded = materials.get(tool, materials.get(str(tool)))
            if listed is None or not loaded or not same_material(listed, loaded):
                problems.append(f"T{tool} is sliced for {listed!r} but the printer reports {loaded!r} on that head")
    elif used:
        unverified.append("loaded material per head was not supplied from the printer, so "
                          + ", ".join(f"T{tool}" for tool in used)
                          + " material is checked only against the recorded spool")
    flagged = live.get("extruders_used")
    if any(line.startswith(("SM_PRINT_AUTO_FEED", "SM_PRINT_EXTRUDER_PREHEAT", "SM_PRINT_CHECK_SWITCH"))
           for _, line in cmds):
        if flagged is None:
            unverified.append("SM_PRINT_AUTO_FEED, _EXTRUDER_PREHEAT and _CHECK_SWITCH_EXTRUDER act only on heads "
                              "flagged in print_task_config.extruders_used; the file cannot show they are set")
        else:
            for tool in used:
                if not (tool < len(flagged) and flagged[tool]):
                    problems.append(f"print_task_config.extruders_used does not flag T{tool}; the firmware would "
                                    "skip its auto-feed and preheat")
    return problems, unverified


def used_heads(text, count):
    """The heads a file selects with a T<n> line, in Klipper's reading, limited to the printer's heads."""
    return sorted({int(line[1:]) for _, line in _check_commands(text) if _TOOL.fullmatch(line)} & set(range(count)))


def head_nozzle_problems(text, adapter, recorded):
    """The file's nozzle_diameter must give every head it selects the installed nozzle.

    Orca writes one diameter per extruder on the four-head template (``0.4,0.4,0.4,0.4``); a single value
    applies to every head. Anything that does not resolve to a number for each used head is refused.
    """
    raw = job_checks._config(text, "nozzle_diameter")
    if raw is None:
        return ["missing embedded nozzle_diameter"]
    try:
        sizes = [float(piece) for piece in raw.strip().strip('"').split(",")]
    except ValueError:
        return [f"invalid nozzle_diameter {raw!r}"]
    if not sizes or not all(math.isfinite(size) for size in sizes):
        return [f"invalid nozzle_diameter {raw!r}"]
    count = adapter.tool_count
    if len(sizes) == 1:
        sizes = sizes * count
    heads = used_heads(text, count) or list(range(count))
    problems = []
    for head in heads:
        if head >= len(sizes):
            problems.append(f"nozzle_diameter {raw!r} gives no diameter for T{head}")
        elif not math.isclose(sizes[head], float(recorded), abs_tol=1e-3):
            problems.append(f"G-code nozzle {sizes[head]:g} on T{head} != live {float(recorded):g}")
    return problems


def recorded_head_temperatures(raw, count):
    """``({head: (printing, first-layer)}, problems)`` from a slice's recorded per-toolhead hotend targets.

    ``raw`` is the ``tool_temperatures`` a tool-based slice records: ``{"1": {"nozzle": 220,
    "nozzle_initial_layer": 225}}``, keyed by tool index, with the targets Orca was given. ``None`` (a job
    sliced before they were recorded, or a one-spool job) gives no per-head targets and no problem. Anything
    else that is not that shape is a problem naming it: an unreadable record approves nothing.
    """
    if raw is None:
        return {}, []
    unreadable = ["the job's recorded per-toolhead temperatures are unreadable, so no head can be proven to "
                  "reach its approved temperature; slice the job again"]
    if not isinstance(raw, dict) or not raw:
        return {}, unreadable
    heads = {}
    for key, entry in raw.items():
        if isinstance(key, bool) or not re.fullmatch(r"\d+", str(key)) or not isinstance(entry, dict):
            return {}, unreadable
        head = int(key)
        values = []
        for name in ("nozzle", "nozzle_initial_layer"):
            value = entry.get(name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
                    or value <= 0:
                return {}, unreadable
            values.append(float(value))
        if head >= count or head in heads:
            return {}, unreadable
        heads[head] = tuple(values)
    return heads, []


def approved_temperature_problems(text, adapter, beds, hotends, per_head=None):
    """Problems proving a native U1 file heats to the approved bed and hotend temperatures; [] when not native.

    ``beds`` and ``hotends`` are the targets the job was sliced and approved at (its normal and first-layer
    values; hotends already raised by the nozzle-type offset). ``per_head`` (recorded_head_temperatures) names
    the hotend targets each toolhead was sliced at: a head listed there is held to its own targets, since every
    U1 head has its own heater and spool. A file whose job recorded any may use no other head; without them
    every head is held to ``hotends``. native_problems holds each head to the file's own profile; this ties that
    profile, and the heater commands, to the approved values:

    - every positive bed target is an approved bed temperature, and an M190 has waited for one before the first
      extrusion;
    - every head the file selects is sliced (nozzle_temperature and nozzle_temperature_initial_layer) at an
      approved hotend temperature, and an M109 has waited for an approved one before that head first extrudes.

    A head sliced at a temperature other than its approved one is refused: nothing approved proves it.
    """
    if not is_native(text):
        return []
    beds, hotends = [float(v) for v in beds], [float(v) for v in hotends]
    per_head = {int(head): [float(v) for v in values] for head, values in (per_head or {}).items()}

    def allowed_for(head):
        return per_head.get(head, hotends)

    def approved(value, allowed):
        return any(math.isclose(value, want, abs_tol=1e-3) for want in allowed)

    def shown(allowed):
        return " or ".join(f"{value:g} C" for value in dict.fromkeys(allowed))

    count = adapter.tool_count
    cmds = _check_commands(text)
    used = used_heads(text, count)
    problems = []
    if not used:
        problems.append("no T<n> line selects a toolhead, so no hotend can be proven to reach the approved "
                        f"{shown(hotends)}")
    unapproved = [head for head in used if per_head and head not in per_head]
    if unapproved:
        # Its spool was never part of this job, so no temperature is approved for it.
        problems += [f"T{head} is used but the job recorded no approved temperature for it" for head in unapproved]
        used = [head for head in used if head in per_head]
    normal = _tool_values(text, "nozzle_temperature", count)
    initial = _tool_values(text, "nozzle_temperature_initial_layer", count)
    if not (normal and initial):
        problems.append("the file's nozzle temperatures do not give one value per toolhead, so they cannot be "
                        f"checked against the approved {shown(hotends)}")
    else:
        for head in used:
            for label, values in (("printing", normal), ("first-layer", initial)):
                if not approved(values[head], allowed_for(head)):
                    problems.append(f"T{head} is sliced at a {label} temperature of {values[head]:g} C, not the "
                                    f"approved {shown(allowed_for(head))}")

    selected, latest, waited, reached = None, {}, {}, set()
    bed_latest, bed_waited, bed_reached, first_extrusion, judged = None, False, False, False, set()
    for _, line in cmds:
        if _TOOL.fullmatch(line):
            selected = int(line[1:])
        elif _BED_HEATER.match(line):
            value = next((v for v in (_param(line, "R"), _param(line, "S")) if v is not None), None)
            if value is None:
                continue
            bed_latest, bed_waited = value, line.startswith("M190")
            if value > 0 and not approved(value, beds):
                problems.append(f"{line.split()[0]} sets the bed to {value:g} C, not the approved {shown(beds)}")
            if bed_waited and approved(value, beds):
                bed_reached = True
        elif _NOZZLE_HEATER.match(line):
            tool = _param(line, "T")
            tool = int(tool) if tool is not None else selected
            value = next((v for v in (_param(line, "R"), _param(line, "S")) if v is not None), None)
            if value is None:
                continue
            latest[tool], waited[tool] = value, line.startswith("M109")
            if waited[tool] and approved(value, allowed_for(tool)):
                reached.add(tool)
        elif _extrudes(line):
            if not first_extrusion:
                first_extrusion = True
                if bed_latest is None or not approved(bed_latest, beds) or not bed_waited:
                    problems.append(f"the bed is not heated and waited (M190) to the approved {shown(beds)} "
                                    "before the first extrusion")
            if selected in used and selected not in judged:
                judged.add(selected)
                if not (selected in latest and waited[selected]
                        and approved(latest[selected], allowed_for(selected))):
                    problems.append(f"T{selected} first extrudes before an M109 waits for the approved "
                                    f"{shown(allowed_for(selected))}")
    if not first_extrusion and not bed_reached:
        problems.append(f"no M190 waits for the approved bed {shown(beds)}")
    for head in used:
        if head not in judged and head not in reached:
            problems.append(f"T{head} is never waited (M109) to the approved {shown(allowed_for(head))}")
    return problems
