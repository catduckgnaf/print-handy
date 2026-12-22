"""The order of a Snapmaker U1 start: what the file must do before the print moves a head.

On a U1, ``PRINT_START`` only resets per-head state (``startup``). Homing, the build plate check and
the bed mesh are lines of the file itself, so their order can be read from its bytes. Snapmaker U1,
2026-12-17: a file whose start was a bare ``PRINT_START``, heaters and ``T<n>`` made its first
toolchange move with nothing homed, and Klipper stopped the print ("Must home Z axis first").

Snapmaker's own start (OrcaSlicer's Snapmaker U1 profile, and every real U1 file in
``tests/printers/fixtures/u1_native``) runs in this order:

    G28 X Y            home X and Y
    T<n>               select the printing head (repeated, always the same head)
    G28 Z I140 J140    coarse Z home
    DETECT_BED_PLATE   build plate check
    G0 Z5 ...          Z lifts between the nozzle cleaning steps (no X or Y word)
    G28 Z              fine Z home
    BED_MESH_CALIBRATE bed mesh
    G0 X.. Y.. ...     the prime line: the first move across the bed

So the printing head is selected after X and Y are homed and before Z is, and Z-only lifts run
between the plate check and the mesh. The rules here are the strictest ones that sequence satisfies:

- ``homing_problems`` (the guard's refusal): no ``G0``-``G3`` move of X, Y or Z before a ``G28`` has
  homed Z; no ``T<n>`` before a ``G28`` has homed X and Y; no change to a different head before a
  ``G28`` has homed Z.
- ``preparation_problems`` (the check of a sliced file): the above, and Z homing, the build plate
  check and the bed mesh are all present before the first move across the bed (a ``G0``-``G3`` with
  an X or Y word) and before the first change to a different head.

Both read the file the way Klipper does (``startup._spaced``). They stop at the first move across
the bed when homing is settled. If a tool selection could still violate homing, they read on
until that question is settled or the executable commands end.
"""
from __future__ import annotations

import re
from typing import NamedTuple

from . import startup

_spaced = startup._spaced
_MOVE = re.compile(r"G[0-3]\b")
_HOME = re.compile(r"G28\b")
# An axis word of a classic command: the letter alone or with its number. Z_OFFSET is not one.
_AXIS_WORD = re.compile(r"[XYZ][-+.\d]*")
# Arc center/radius offsets are motion too, even without X/Y/Z endpoint words.
_ARC_OFFSET_WORD = re.compile(r"[IJKR][-+.\d]+")
_PLATE_CHECK = "DETECT_BED_PLATE"
_BED_MESH = "BED_MESH_CALIBRATE"


class Step(NamedTuple):
    """One command of the start: its place among the file's commands (0 first) and its text."""
    position: int
    line: str


class StartOrder(NamedTuple):
    """The first occurrence of each step within the startup scan; None when not found."""
    xy_home: Step | None           # the G28 after which X and Y are both homed
    z_home: Step | None            # the first G28 that homes Z
    plate_check: Step | None       # DETECT_BED_PLATE
    bed_mesh: Step | None          # BED_MESH_CALIBRATE
    first_move: Step | None        # the first G0-G3 with an X, Y or Z word
    first_bed_move: Step | None    # the first G0-G3 with an X or Y word
    first_tool: Step | None        # the first T<n>
    first_head_change: Step | None  # the first T<n> naming a different head than first_tool


def _executable_lines(text):
    """Each command line of text in Klipper's reading, lazily, up to the config block."""
    # Not splitlines(): that would build every line of a large print to read its first hundred.
    for match in re.finditer(r"[^\r\n]+", text):
        raw = match.group()
        if raw[0] == ";":
            if startup._BLOCK_END.match(raw):
                return
            continue
        line = _spaced(raw.split(";", 1)[0].strip())
        if line:
            yield line


def _axes(line):
    """The axes a classic command names (G28 X Y -> X, Y; G1 Z5 -> Z)."""
    return {word[0] for word in line.split()[1:] if _AXIS_WORD.fullmatch(word)}


def read(text):
    """The StartOrder of a G-code text. Facts about the text only; it judges nothing."""
    found = dict.fromkeys(StartOrder._fields)
    homed, head = set(), None
    for position, line in enumerate(_executable_lines(text)):
        step = Step(position, line)
        if _HOME.match(line):
            axes = _axes(line) or {"X", "Y", "Z"}  # a bare G28 homes every axis
            had_xy = {"X", "Y"} <= homed
            homed |= axes
            if not had_xy and {"X", "Y"} <= homed:
                found["xy_home"] = step
            if "Z" in axes and found["z_home"] is None:
                found["z_home"] = step
        elif _MOVE.match(line):
            axes = _axes(line)
            arc_offsets = (line.split()[0] in {"G2", "G3"}
                           and any(_ARC_OFFSET_WORD.fullmatch(word) for word in line.split()[1:]))
            if (axes or arc_offsets) and found["first_move"] is None:
                found["first_move"] = step
            if (axes & {"X", "Y"} or arc_offsets) and found["first_bed_move"] is None:
                found["first_bed_move"] = step
        elif startup._TOOL.fullmatch(line):
            tool = int(line[1:])
            if head is None:
                head, found["first_tool"] = tool, step
            elif tool != head and found["first_head_change"] is None:
                found["first_head_change"] = step
        else:
            name = line.split()[0]
            if name == _PLATE_CHECK and found["plate_check"] is None:
                found["plate_check"] = step
            elif name == _BED_MESH and found["bed_mesh"] is None:
                found["bed_mesh"] = step
        # A recorded first tool or XY home settles the XY check. Likewise, a
        # first head change or Z home settles the Z check for head changes.
        if (found["first_bed_move"] is not None
                and (found["first_tool"] is not None or found["xy_home"] is not None)
                and (found["first_head_change"] is not None or found["z_home"] is not None)):
            break
    return StartOrder(**found)


def _before(step, other):
    """step happens, and before other does (or other never happens)."""
    return step is not None and (other is None or step.position < other.position)


def homing_problems(text, name):
    """Why a U1 would stop this file for moving a head it has not homed; [] when the order is safe."""
    return _homing_problems(read(text), name)


def _homing_problems(order, name):
    problems = []
    if order.first_move is not None and not _before(order.z_home, order.first_move):
        problems.append(
            f"{order.first_move.line!r} moves the toolhead before a G28 has homed Z; a {name} stops such a "
            "print with \"Must home Z axis first\". Slice it again with the printer's start G-code, which "
            "homes Z before the first move")
    if order.first_tool is not None and not _before(order.xy_home, order.first_tool):
        problems.append(
            f"{order.first_tool.line} selects a toolhead before a G28 has homed X and Y: the toolchange "
            f"would move a {name} carriage that is not homed. Slice it again with the printer's start G-code, which "
            "homes X and Y before it selects the head")
    if order.first_head_change is not None and not _before(order.z_home, order.first_head_change):
        problems.append(
            f"{order.first_head_change.line} changes to another toolhead before a G28 has homed Z; a {name} "
            "stops such a print with \"Must home Z axis first\". Slice it again with the printer's start "
            "G-code, which homes Z before the first toolchange")
    return problems


def preparation_problems(text, name):
    """homing_problems, plus Z homing, the plate check and the bed mesh before the print begins.

    The print begins at the first move across the bed or the first change to a different head,
    whichever comes first.
    """
    order = read(text)
    problems = _homing_problems(order, name)
    begins = [step for step in (order.first_bed_move, order.first_head_change) if step is not None]
    begin = min(begins, key=lambda step: step.position) if begins else None
    where = "the end of the start" if begin is None else f"{begin.line!r}, where the print begins"
    for label, step in (("Z homing (a G28 that homes Z)", order.z_home),
                        (f"the build plate check ({_PLATE_CHECK})", order.plate_check),
                        (f"the bed mesh ({_BED_MESH})", order.bed_mesh)):
        if not _before(step, begin):
            problems.append(f"{label} does not run before {where}")
    return problems
