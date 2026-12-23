"""Read the head changes, the end and the printed parts of a Snapmaker U1 G-code file (#2230 section 1).

Pure functions for P13/P14 ("start, purge, tool change and end G-code correct for one, two and four
tools on the U1") and for the real-Orca coin and clip slices. They read text only: no printer, no
slicer, no network. The same functions run on fixture G-code (tests/slicer/test_u1_head_changes_2230.py,
including the Snapmaker Orca files in tests/printers/fixtures/u1_native) and on what the pinned real
Orca writes in CI (tests/slicer/test_u1_head_changes_real.py).

What a head change looks like in Snapmaker's own output (four_tool_pla_orca242.gcode, and the
`change_filament_gcode` of OrcaSlicer's Snapmaker U1 profile):

    M104 S220 T1                         Orca preheats the next head
    M104 S70 T2                          and lets the one it leaves cool to its idle temperature
    M109 S220 T1                         wait for the next head
    T1                                   select it
    SM_PRINT_PREEXTRUDE_FILAMENT INDEX=1 the firmware primes it
    M109 S220 T1                         wait again before it prints

`read` turns a file into those facts for every change; the `*_problems` functions judge them. Commands
are read the way Klipper reads them (startup._spaced), up to the config block. A word that should be a
number and is not raises ValueError: a file this reader cannot follow is never judged as if it could.
"""
from __future__ import annotations

import bisect
import itertools
import math
import re
from pathlib import Path
from typing import NamedTuple

from print_handy.core.orca_config import split_config_list
from print_handy.printers import job_checks
from print_handy.printers.snapmaker import adapter, startup

REFERENCES = Path(__file__).resolve().parents[1] / "printers" / "fixtures" / "u1_native"

PRE_EXTRUDE = "SM_PRINT_PREEXTRUDE_FILAMENT"
PRIME_TOWER = "Prime tower"
OUTER_WALL = "Outer wall"
# Commands and comment lines that belong to the AD5X's ZMod start and its filament feeder (IFS), by name,
# so a failure says whose code leaked. The vocabulary check below is the general one.
AD5X_COMMANDS = frozenset({"START_PRINT", "END_PRINT", "CHANGE_ZCOLOR", "LOAD_ZOFFSET", "SAVE_VARIABLE"})
AD5X_COMMENTS = ("zmod_color_data", "; MD5:")

_MOVES = frozenset({"G0", "G1", "G2", "G3"})
_ARCS = frozenset({"G2", "G3"})
_NOZZLE_HEATERS = frozenset({"M104", "M109"})
_FEATURE = re.compile(r";\s*TYPE:\s*(.+?)\s*$")
_PART_START = re.compile(r"; printing object (.+?)\s*$")
_PART_STOP = re.compile(r"; stop printing object\b")


class Command(NamedTuple):
    """One executable line: where it is, what it says and what was true when it ran."""
    line: int
    text: str
    head: int | None        # the head selected once this command has run
    pushed: float           # filament pushed by a G0-G3 move, in mm of E (negative: a retraction)
    travels: bool           # a G0-G3 move with an X or Y word
    feature: str | None     # Orca's ;TYPE: comment in force (Outer wall, Prime tower, ...)
    part: str | None        # the "; printing object" label in force
    at: tuple | None        # (x, y, z) after an absolute move, None where an axis is not known

    @property
    def name(self):
        return self.text.split(None, 1)[0]

    @property
    def prints(self):
        """A move across the bed that pushes filament: printing, not a de-retraction in place."""
        return self.travels and self.pushed > 0


class HeadChange(NamedTuple):
    """A T<n> line that selects a different head than the one selected before it."""
    line: int
    previous: int
    head: int
    waited_before: float | None     # the head's target when it is selected, if an M109 waited for it
    waited_after: float | None      # the target an M109 waits for between the selection and its first print
    previous_target: float | None   # what the head it leaves is set to around the change; None: left as it was
    pre_extruded: bool              # SM_PRINT_PREEXTRUDE_FILAMENT INDEX=<head> runs before it prints
    other_heads: tuple              # heads an SM_* macro names between the selection and the first print
    first_feature: str | None       # the feature the head prints first (Prime tower: it primes on the tower)
    printed: bool                   # the head prints before the next change or the end
    block: tuple                    # every command from the last printed move before it to the first after

    @property
    def primed(self):
        """How the head is primed before it prints on a part: the firmware macro, the tower, or nothing."""
        return tuple(name for name, found in ((PRE_EXTRUDE, self.pre_extruded),
                                              (PRIME_TOWER, self.first_feature == PRIME_TOWER)) if found)


class Part(NamedTuple):
    """One labelled object of the file, measured from the moves that print it."""
    name: str
    heads: frozenset        # every head that prints inside the label
    size: tuple | None      # (x, y) extent of its outer wall path in mm; None when it has none
    top: float | None       # the highest Z its outer wall is printed at
    arcs: bool              # its outer wall has G2/G3 moves, whose extent this reader does not measure


class Reading(NamedTuple):
    commands: tuple
    initial_head: int | None    # the first T<n> of the file
    first_printing_head: int | None
    selected_heads: frozenset
    printing_heads: frozenset
    changes: tuple
    start: tuple                # the commands before the first printed move (the start, up to the prime line)
    end: tuple                  # the commands after the last printed move
    parts: dict
    comments: tuple             # AD5X_COMMENTS found in the comment lines


def _number(word, line, text):
    try:
        value = float(word[1:])
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        raise ValueError(f"line {line}: {text!r} has {word!r} where a number belongs")
    return value


def _commands(text):
    """Every executable line of text as a Command, in order, with the comments the reader needs."""
    out, comments = [], []
    head = feature = part = None
    relative, relative_e = False, False
    where = {"X": None, "Y": None, "Z": None}
    e_at = 0.0
    for number, raw in enumerate(text.splitlines(), 1):
        if not raw:
            continue
        if raw[0] == ";":
            if startup._BLOCK_END.match(raw):
                break
            found = _FEATURE.match(raw)
            if found:
                feature = found.group(1)
            elif (found := _PART_START.match(raw)):
                part = found.group(1)
            elif _PART_STOP.match(raw):
                part = None
            comments.extend(mark for mark in AD5X_COMMENTS if mark in raw)
            continue
        line = startup._spaced(raw.split(";", 1)[0].strip())
        if not line:
            continue
        words = line.split()
        name, pushed, travels, at = words[0], 0.0, False, None
        if name in _MOVES or name == "G92":
            values = {word[0]: _number(word, number, line) for word in words[1:] if word[0] in "XYZE"}
            for axis in "XYZ":
                if axis not in values:
                    continue
                if name != "G92" and relative:
                    where[axis] = None if where[axis] is None else where[axis] + values[axis]
                else:
                    where[axis] = values[axis]
            if "E" in values:
                if name == "G92":
                    e_at = values["E"]
                elif relative or relative_e:  # Klipper: E is relative under G91 too
                    pushed = values["E"]
                    e_at += pushed
                else:
                    pushed, e_at = values["E"] - e_at, values["E"]
            if name != "G92":
                travels = "X" in values or "Y" in values
                at = (where["X"], where["Y"], where["Z"])
        elif name == "G28":
            axes = {word[0] for word in words[1:] if word in ("X", "Y", "Z") or word[:1] in "XYZ" and
                    re.fullmatch(r"[XYZ][-+.\d]*", word)} or {"X", "Y", "Z"}
            for axis in axes:
                where[axis] = None
        elif name in ("G90", "G91"):
            relative = name == "G91"
        elif name in ("M82", "M83"):
            relative_e = name == "M83"
        elif startup._TOOL.fullmatch(line):
            head = int(line[1:])
            where["X"] = where["Y"] = None  # the change moves the carriage
        elif not startup._CLASSIC.match(line):
            where["X"] = where["Y"] = None  # a firmware macro may move it too
        out.append(Command(number, line, head, pushed, travels, feature, part, at))
    return tuple(out), tuple(dict.fromkeys(comments))


def heater(command):
    """(head, target, waits) of an M104/M109, or None. No S or R word is a target of 0, as Klipper reads it."""
    if command.name not in _NOZZLE_HEATERS:
        return None
    values = {word[0]: _number(word, command.line, command.text)
              for word in command.text.split()[1:] if word[0] in "TSR"}
    tool = values.get("T")
    if tool is not None and tool != int(tool):
        raise ValueError(f"line {command.line}: {command.text!r} names head {tool:g}, which is not a head number")
    # A T word names the head; without one the command acts on the selected head. On a T<n> line's own
    # block that is the head selected when the command runs, which Command.head already is.
    target = values.get("R", values.get("S", 0.0))
    return (command.head if tool is None else int(tool)), target, command.name == "M109"


def _macro_heads(command):
    """The heads an SM_* macro names with EXTRUDER= or INDEX=."""
    if not command.name.startswith("SM_"):
        return []
    heads = []
    for key, value in startup._args(command.text).items():
        if key in ("EXTRUDER", "INDEX"):
            if not re.fullmatch(r"[-+]?\d+", value):
                raise ValueError(f"line {command.line}: {command.text!r} has {key}={value!r}, which is not a head number")
            heads.append(int(value))
    return heads


def _parts(commands):
    found = {}
    for command in commands:
        if command.part is None or not command.prints:
            continue
        entry = found.setdefault(command.part, {"heads": set(), "x": [], "y": [], "z": [], "arcs": False})
        entry["heads"].add(command.head)
        if command.feature != OUTER_WALL:
            continue
        if command.name in _ARCS:
            entry["arcs"] = True
            continue
        x, y, z = command.at
        if x is None or y is None or z is None:
            raise ValueError(f"line {command.line}: {command.text!r} prints the outer wall of {command.part!r} "
                             "from a position this reader cannot follow")
        entry["x"].append(x)
        entry["y"].append(y)
        entry["z"].append(z)
    return {name: Part(name, frozenset(entry["heads"]),
                       (max(entry["x"]) - min(entry["x"]), max(entry["y"]) - min(entry["y"])) if entry["x"] else None,
                       max(entry["z"]) if entry["z"] else None, entry["arcs"])
            for name, entry in found.items()}


def read(text):
    """The Reading of a U1 G-code text. Facts about the text only; it judges nothing."""
    if not isinstance(text, str):
        raise TypeError("read() takes the G-code text")
    commands, comments = _commands(text)
    printed = [index for index, command in enumerate(commands) if command.prints]
    selections = [index for index, command in enumerate(commands) if startup._TOOL.fullmatch(command.text)]
    # The target each head holds, and whether an M109 waited for it, before every command.
    selected_at, changes, targets, previous, last_print = set(selections), [], {}, None, -1
    for index, command in enumerate(commands):
        set_heat = heater(command)
        _macro_heads(command)  # refuses a head it cannot read anywhere in the file, not only at a change
        if set_heat is not None:
            targets[set_heat[0]] = (set_heat[1], set_heat[2])
        if command.prints:
            last_print = index
        if index not in selected_at:
            continue
        head = command.head
        if previous is not None and head != previous:
            after_change = bisect.bisect_right(printed, index)
            next_selection = next((at for at in itertools.islice(selections, bisect.bisect_right(selections, index), None)
                                   if commands[at].head != head), len(commands))
            first = (printed[after_change] if after_change < len(printed) and printed[after_change] < next_selection
                     else None)
            stop = first if first is not None else next_selection
            after = commands[index + 1:stop]
            block = commands[last_print + 1:stop]
            held = targets.get(head)
            waits = [heat[1] for heat in map(heater, after) if heat is not None and heat[0] == head and heat[2]]
            left = [heat[1] for heat in map(heater, block) if heat is not None and heat[0] == previous]
            macro_heads = [named for each in after for named in _macro_heads(each)]
            changes.append(HeadChange(
                line=command.line, previous=previous, head=head,
                waited_before=held[0] if held is not None and held[1] else None,
                waited_after=waits[-1] if waits else None,
                previous_target=left[-1] if left else None,
                pre_extruded=any(each.name == PRE_EXTRUDE and head in _macro_heads(each) for each in after),
                other_heads=tuple(sorted({named for named in macro_heads if named != head})),
                first_feature=commands[first].feature if first is not None else None,
                printed=first is not None,
                block=tuple(each.text for each in block)))
        previous = head
    return Reading(
        commands=commands,
        initial_head=commands[selections[0]].head if selections else None,
        first_printing_head=commands[printed[0]].head if printed else None,
        selected_heads=frozenset(commands[at].head for at in selections),
        printing_heads=frozenset(commands[at].head for at in printed if commands[at].head is not None),
        changes=tuple(changes),
        start=commands[:printed[0]] if printed else commands,
        end=commands[printed[-1] + 1:] if printed else (),
        parts=_parts(commands),
        comments=comments)


def sliced_temperatures(text, count=4):
    """{head: the nozzle temperatures the file's own profile gives it (printing and first layer)}.

    Raises ValueError when the config block does not resolve one value per head: a file whose profile
    cannot be read is not compared against it.
    """
    normal = startup._tool_values(text, "nozzle_temperature", count)
    initial = startup._tool_values(text, "nozzle_temperature_initial_layer", count)
    if not (normal and initial):
        raise ValueError("the file's nozzle_temperature and nozzle_temperature_initial_layer do not give one "
                         "value per head")
    return {head: {normal[head], initial[head]} for head in range(count)}


class HeadSettings(NamedTuple):
    """What the file's config block gives one head."""
    material: str
    nozzle: float
    nozzle_initial_layer: float
    flow_ratio: float
    density: float


def head_settings(text, count=4):
    """{head: HeadSettings} from the config block; ValueError when a setting does not give one value per head."""
    materials = split_config_list(job_checks._config(text, "filament_type"))
    columns = [materials * count if len(materials) == 1 else materials]
    columns += [startup._tool_values(text, key, count) for key in (
        "nozzle_temperature", "nozzle_temperature_initial_layer", "filament_flow_ratio", "filament_density")]
    if any(len(column) != count for column in columns):
        raise ValueError("the file's filament settings do not give one value per head")
    return {head: HeadSettings(*(column[head] for column in columns)) for head in range(count)}


def printing_targets(reading):
    """{head: the nozzle targets it prints at}: the target in force at every printed move of that head.

    A head that prints with no target set, or before an M109 has waited for the target in force, raises
    ValueError: its printing temperature is then not known from the file.
    """
    held, found = {}, {}
    for command in reading.commands:
        heat = heater(command)
        if heat is not None:
            head, target, waits = heat
            known = held.get(head)
            held[head] = (target, waits or (known is not None and known[0] == target and known[1]))
        if not command.prints:
            continue
        target, waited = held.get(command.head, (None, False))
        if not waited:
            raise ValueError(f"line {command.line}: T{command.head} prints before an M109 has waited for its target "
                             f"({target} C)")
        found.setdefault(command.head, set()).add(target)
    return found


class Usage(NamedTuple):
    """The filament Orca reports for one head."""
    mm: float
    cm3: float
    grams: float


def filament_usage(text, reading, count=4):
    """{head: Usage} from Orca's "filament used" lines. One value is the only printing head's.

    ValueError when a line is missing, repeated or not one value per head.
    """
    columns = []
    for unit in ("mm", "cm3", "g"):
        lines = re.findall(rf"^; filament used \[{unit}\] = (.+)$", text, re.M)
        if len(lines) != 1:
            raise ValueError(f"expected one 'filament used [{unit}]' line, found {len(lines)}")
        values = [float(value) for value in lines[0].split(",")]
        if len(values) == 1 and len(reading.printing_heads) == 1:
            values = [values[0] if head in reading.printing_heads else 0.0 for head in range(count)]
        if len(values) != count:
            raise ValueError(f"'filament used [{unit}]' lists {len(values)} values for {count} heads")
        columns.append(values)
    return {head: Usage(*(column[head] for column in columns)) for head in range(count)}


def printed_flow(reading, head, *, wall_width, layer_height, diameter=1.75):
    """The flow ratio a head's outer walls are really printed with, measured from the moves themselves.

    The filament volume pushed, over the volume of a wall of that width and height as Orca models it (a
    rectangle with rounded sides). The first layer, which has its own width and height, is left out.
    So is a move whose start is not known: one right after a command that is not a move, such as Orca's
    SET_VELOCITY_LIMIT before a loop, which this reader does not follow the position across.
    """
    pushed = length = 0.0
    last, first_layer = None, None
    for command in reading.commands:
        if command.at is None:
            last = None  # a macro or a head change may have moved the carriage: the next start is not known
            continue
        start, last = last, command.at
        if command.head != head or command.feature != OUTER_WALL or command.part is None or not command.prints:
            continue
        if command.name in _ARCS or None in last:
            raise ValueError(f"line {command.line}: {command.text!r} is a wall move whose length cannot be measured")
        first_layer = last[2] if first_layer is None else first_layer
        if last[2] <= first_layer + 1e-6 or start is None or None in start[:2]:
            continue
        pushed += command.pushed
        length += math.dist(start[:2], last[:2])
    if not length:
        raise ValueError(f"T{head} prints no measurable outer wall above its first layer")
    section = layer_height * (wall_width - layer_height * (1 - math.pi / 4))
    return pushed * math.pi * (diameter / 2) ** 2 / (length * section)


def _is(value, allowed):
    return any(math.isclose(value, want, abs_tol=1e-3) for want in allowed)


def _degrees(allowed):
    return " or ".join(f"{value:g} C" for value in sorted(allowed))


def head_problems(reading, heads):
    """Why the file does not print with exactly the given heads; [] when it does."""
    heads = frozenset(int(head) for head in heads)
    if not heads:
        raise ValueError("head_problems needs the heads the job was given")
    shown = ", ".join(f"T{head}" for head in sorted(heads))
    problems = []
    if reading.initial_head is None:
        return ["no T<n> line selects a head"]
    if reading.printing_heads != heads:
        problems.append("the file prints with " + (", ".join(f"T{head}" for head in sorted(reading.printing_heads))
                                                  or "no head") + f"; the job was given {shown}")
    for head in sorted(reading.selected_heads - heads):
        problems.append(f"T{head} is selected, and the job was given {shown}")
    if reading.first_printing_head != reading.initial_head:
        problems.append(f"the start selects T{reading.initial_head} and T{reading.first_printing_head} prints first")
    if len(heads) == 1 and reading.changes:
        problems.append(f"a one-head job changes head at line {reading.changes[0].line}")
    for change in reading.changes:
        if not change.printed:
            problems.append(f"T{change.head} is selected at line {change.line} and prints nothing before the "
                            "next head or the end")
    return problems


def change_problems(reading, temperatures):
    """Why a head change does not bring the next head to its temperature the way Snapmaker's does; [] when all do.

    temperatures is sliced_temperatures(text): the next head must be waited (M109) to one of its own
    profile values before it is selected, and again after, before it prints. An SM_* macro of the change
    must name the head being selected.
    """
    problems = []
    for change in reading.changes:
        allowed = temperatures.get(change.head)
        if not allowed:
            problems.append(f"line {change.line}: T{change.head} has no sliced temperature to compare with")
            continue
        where = f"line {change.line}: T{change.previous} to T{change.head}"
        if change.waited_before is None:
            problems.append(f"{where}: the head is selected before an M109 has waited for its temperature")
        elif not _is(change.waited_before, allowed):
            problems.append(f"{where}: the head is selected at {change.waited_before:g} C, not its sliced "
                            f"{_degrees(allowed)}")
        if change.printed:
            if change.waited_after is None:
                problems.append(f"{where}: no M109 waits for the head between its selection and its first print")
            elif not _is(change.waited_after, allowed):
                problems.append(f"{where}: the head prints after a wait for {change.waited_after:g} C, not its "
                                f"sliced {_degrees(allowed)}")
        for other in change.other_heads:
            problems.append(f"{where}: an SM_* macro of the change names T{other}")
    return problems


def unprimed_changes(reading):
    """The changes whose head prints on a part with no prime since the start, as Snapmaker's profile primes.

    That profile's change_filament_gcode runs SM_PRINT_PREEXTRUDE_FILAMENT at every change except one back to
    the head the print started with (`initial_extruder != next_extruder`), which the start itself primed. So
    that head is excused here only when the start does prime it.
    """
    started = any(command.name == PRE_EXTRUDE and reading.initial_head in _macro_heads(command)
                  for command in reading.start)
    return [change for change in reading.changes if change.printed and not change.primed
            and not (started and change.head == reading.initial_head)]


def end_problems(reading):
    """Why the file does not end the way a U1 file must; [] when it does.

    One bare PRINT_END after the last printed move (the firmware macro lifts, parks and turns the heaters
    off itself); between the last printed move and it, no head is selected and no nozzle is heated; after
    it, only the TIMELAPSE_STOP and M73 lines Snapmaker's own files carry.
    """
    problems = []
    ends = [command for command in reading.commands if command.name == "PRINT_END"]
    if len(ends) != 1 or ends[0].text != "PRINT_END":
        return [f"the file must call one bare PRINT_END, found {[command.text for command in ends]}"]
    if ends[0] not in reading.end:
        return [f"PRINT_END at line {ends[0].line} comes before the last printed move"]
    for command in reading.end:
        after_end = command.line > ends[0].line
        heat = heater(command)
        if startup._TOOL.fullmatch(command.text):
            problems.append(f"line {command.line}: {command.text} selects a head after the last printed move")
        elif heat is not None and heat[1] > 0:
            problems.append(f"line {command.line}: {command.text!r} heats a nozzle after the last printed move")
        elif command.name.startswith("SM_"):
            problems.append(f"line {command.line}: {command.text!r} runs a Snapmaker print macro after the last "
                            "printed move")
        elif after_end and command.name not in ("TIMELAPSE_STOP", "M73"):
            problems.append(f"line {command.line}: {command.text!r} follows PRINT_END")
    return problems


def command_names(reading):
    """Every command name the file runs (G1, M109, PRINT_START, ...); T<n> lines count as 'T'."""
    return frozenset("T" if startup._TOOL.fullmatch(command.text) else command.name for command in reading.commands)


def reference_vocabulary():
    """Every command of Snapmaker's own U1 files and of the U1 start and end Print Handy writes."""
    names = set()
    for path in sorted(REFERENCES.glob("*.gcode")):
        names |= command_names(read(path.read_text(encoding="utf-8")))
    template = adapter.UNIFIED_START + "\nPRINT_END\nTIMELAPSE_STOP"
    names |= {line.split()[0] for line in template.splitlines() if re.match(r"[A-Z]", line)}
    return frozenset(name for name in names if not re.match(r"T[{\d]", name)) | {"T"}


def outer_wall_width(text):
    """The outer wall line width the file was sliced with, in mm.

    0 is Orca's automatic width, which its ;WIDTH: comments give as 0.42 mm on a 0.4 mm nozzle.
    """
    raw = job_checks._config(text, "outer_wall_line_width")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"the file's outer_wall_line_width is {raw!r}, not a width in mm")
    return value or 0.42


def foreign_problems(reading, vocabulary):
    """Commands and marks that are not a U1's; [] when every one is in vocabulary and none is the AD5X's."""
    names = command_names(reading)
    problems = [f"{name} is the AD5X's (ZMod start or filament feeder), not a U1 command"
                for name in sorted(names & AD5X_COMMANDS)]
    problems += [f"a comment line carries {mark!r}, which Print Handy writes only into AD5X files"
                 for mark in reading.comments]
    problems += [f"{name} is not a command of any Snapmaker U1 reference file or of the U1 start"
                 for name in sorted(names - frozenset(vocabulary) - AD5X_COMMANDS)]
    return problems


def part_problems(reading, expected, *, wall_width, tolerance=0.1, layer_height=0.24):
    """Why the file's labelled objects are not the expected parts at their source size; [] when they are.

    expected is one (x_mm, y_mm, z_mm, head) per part. A part's outer wall path runs half a wall width
    inside its surface, so wall_width is added back before the comparison; X and Y are compared in
    either order (a part may be turned a quarter turn on the bed). Every object must match one
    expected part and the reverse: a missing, extra, rescaled or wrong-head part is a problem.
    """
    if not isinstance(wall_width, (int, float)) or not math.isfinite(wall_width) or wall_width <= 0:
        raise ValueError(f"wall_width must be a positive number, got {wall_width!r}")
    problems, unmatched = [], list(reading.parts.values())
    for part in list(unmatched):
        if part.arcs:
            problems.append(f"{part.name}: the outer wall has arc moves, so its size is not measured")
            unmatched.remove(part)
        elif part.size is None:
            problems.append(f"{part.name}: no outer wall is printed inside its label")
            unmatched.remove(part)
    for x, y, z, head in expected:
        want = sorted((float(x), float(y)))
        match = next((part for part in unmatched
                      if part.heads == frozenset({int(head)})
                      and all(abs(got + wall_width - size) <= tolerance
                              for got, size in zip(sorted(part.size), want, strict=True))
                      and abs(part.top - float(z)) <= layer_height / 2 + 1e-6), None)
        if match is None:
            problems.append(f"no printed object is a {x:g} x {y:g} x {z:g} mm part on T{head}")
        else:
            unmatched.remove(match)
    for part in unmatched:
        size = " x ".join(f"{value + wall_width:.2f}" for value in part.size)
        problems.append(f"{part.name}: a {size} x {part.top:g} mm object on "
                        + ", ".join(f"T{head}" for head in sorted(part.heads, key=str)) + " matches no expected part")
    return problems


def describe(reading):
    """A short text of the reading, for the log of a real-slicer run."""
    lines = [f"initial head T{reading.initial_head}; prints with "
             + ", ".join(f"T{head}" for head in sorted(reading.printing_heads))
             + f"; {len(reading.changes)} head change(s); {len(reading.parts)} labelled object(s)"]
    shown = {}
    for change in reading.changes:
        shown.setdefault((change.previous, change.head), change)  # the first change of each kind is enough
    for change in shown.values():
        lines.append(f"line {change.line}: T{change.previous} -> T{change.head} waited_before={change.waited_before} "
                     f"waited_after={change.waited_after} previous_target={change.previous_target} "
                     f"primed={list(change.primed)} first_feature={change.first_feature!r}")
        lines.extend(f"    {text}" for text in change.block[-40:])
    for part in reading.parts.values():
        lines.append(f"object {part.name!r}: heads {sorted(part.heads, key=str)} wall path {part.size} top {part.top}")
    lines.append("start: " + " | ".join(command.text for command in reading.start[-200:]))
    lines.append("end: " + " | ".join(command.text for command in reading.end))
    return "\n".join(lines)
