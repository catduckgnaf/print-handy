"""Compare the build options of a multi-part design before its assembly review (#2230, section G).

A generated multi-part design may draw more than one way to build the same
assembly: Option 1 is the design as first made, and each other option names a
different set of the declared parts (two arms joined into one, for example).
This module reads those declarations, measures every option's exported part
files, plans provisional plates for each, and picks the one with the fewest
print jobs among those it can show to be the same assembly. Otherwise it keeps
Option 1 and says why.

What it does and does not decide:

* It never makes geometry. A joined part exists only when the design drew it
  and it rendered; nothing here fuses, cuts, turns over or edits a part file.
* Plates come from the repository's own hull packer (``plate_merge.pack_polygon``)
  with the target printer's margins, spacing and bed exclusions, the skirt its
  slicer profile turns on, plus the brim and prime tower the design declares.
  No slicer has run, so supports are a fixed allowance and a plate plan is
  always *provisional*: intake and the slicer decide the real plates.
* A keep-clear zone is judged from the placed parts. With ``open=+z`` the
  straight way out of the zone is judged too, so a covered nut recess or a
  blocked intake fails. An opening the design does not declare is not found.
* A hole declared with ``// Screw`` is looked for in the placed parts: open
  inside, with a wall around it and a straight way in. A hole that is lost,
  moved or blocked is named and leaves the choice to the person. It never
  stops a handoff, and says nothing about thread, torque or fit.
* The open area of a ``// Vent`` is measured straight through it and compared
  with Option 1. Less of it leaves the choice to the person. It is an area,
  not airflow.
* The smallest section along a declared ``// Load path`` is compared with
  Option 1. Less of it leaves the choice to the person. It is an area, never a
  statement about strength.
* A declared ``// Working temperature`` is compared with where each part's
  filament softens, from a named source. It is a warning about the filament,
  never a statement that a part is safe near heat.
* An option other than Option 1 is chosen on its own only when everything
  the design asked to keep was measured to hold. A requirement geometry
  cannot show (load path, heat, any rack mount) leaves the decision to the
  person: the option is described and Option 1 is kept.
* The work is bounded: at most :data:`MAX_OPTIONS` options, a face limit per
  option, the packer's own node limit, and :data:`TIME_LIMIT_S`. When the
  time runs out Option 1 is kept. With the time limit not reached, the same
  files give the same result.

Uploads, links and one-piece designs never come through here.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import logging
import math
import re
import shutil
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_OPTIONS = 4
MAX_KEEP_CLEAR = 24
MAX_REQUIREMENTS = 12
MAX_OPTION_FACES = 60_000   # per option, for the exact in-place geometry checks
TIME_LIMIT_S = 30.0
JOIN_TIMEOUT_S = 15.0       # per OpenSCAD union for '// May join:'
SAME_BOUNDS_MM = 1.0        # an option's assembled size may differ from Option 1's by this
MIN_VOLUME_RATIO = 0.9      # less solid material than this needs the person's decision
# Slicer-made supports can reach outside a part's outline. This is a fixed
# allowance for that, not a measurement; the plan stays provisional.
SUPPORT_ALLOWANCE_MM = 5.0
SUPPORT_TRIAL_ALLOWANCES_MM = (0.0, SUPPORT_ALLOWANCE_MM, 15.0)
STEEP_OVERHANG_DEG = 45.0
# Joining attempts per option, and the packer's search nodes per attempt. A plan
# that runs out of attempts opens a new plate instead: more plates, never a wrong one.
MAX_JOIN_TRIES = 80
PACK_NODES = 1500
SUPPORT_KINDS = ("none", "slicer", "designed")
# From the outermost plastic to the bed edge: the smallest edge margin the
# ``minimum`` spacing preset uses (docs/SETTINGS.md).
MIN_EDGE_MM = 1.0
# An opening is tested this far in from its declared sides, so a box drawn
# exactly to a recess's walls is not taken for touching them.
OPENING_INSET_MM = 0.05
PREVIEW_LIMIT_S = 10.0      # for the assembled pictures of all options together
MAX_SCREWS = 24
SCREW_DIAMETER_MM = (1.0, 50.0)
SCREW_LENGTH_MM = (1.0, 500.0)
# A declared screw hole may be this much narrower, wider or off center, on the
# radius. A round hole is drawn as a polygon, so its flats sit inside the
# nominal radius: 0.01 mm for a 4.3 mm hole with 32 sides, 0.04 mm with 16.
SCREW_TOLERANCE_MM = 0.15
# The hole is followed down to this much before its declared far end, so a floor
# exactly there (and the rounding in a mesh file) is not material inside it.
SCREW_END_SLACK_MM = 0.01
SCREW_SIDES = 16            # directions in which the wall around a hole is looked for
SCREW_SIDES_NEEDED = 12     # a teardrop hole is open in a few; a slot is open in more
# Less wall than this along the axis is no hole, and an option may have this
# much less of it than Option 1 (a chamfer, for example).
SCREW_WALL_MM = 0.5
MAX_VENTS = 24
VENT_END_SLACK_MM = 0.01    # a part flush with the end of a vent's box is not in it
# The area is counted on a grid, so a smaller loss than this share is not told apart.
VENT_AREA_SHARE = 0.02
MAX_LOAD_PATHS = 8
LOAD_SECTION_SHARE = 0.02   # less loss than this can come from how a curve is drawn
LOAD_OFF_MM = 1.0           # material this much farther from the path than in Option 1 is named
WORKING_TEMPERATURE_C = (0.0, 300.0)
HEAT_MARGIN_C = 10.0        # a filament that softens this close above the working temperature is named

NOT_MEASURED = ("Not measured for any option: strength, heat or creep, fastener fit, thread and "
                "torque, airflow and slicer clearance.")


# ---------------------------------------------------------------- declarations

_OPTION = re.compile(r"^[ \t]*//[ \t]*option[ \t]+(\d+)[ \t]*:[ \t]*(.*?)[ \t]*$", re.I | re.M)
_OPTION_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*options?\b(?=[^\r\n]*\d)(?:[ \t]*\d+[ \t]*:|[^\r\n]*\bparts?\b)[^\r\n]*$",
    re.I | re.M)
_USE = re.compile(r"^[ \t]*//[ \t]*use[ \t]+option[ \t]*:[ \t]*(\d+)[ \t]*$", re.I | re.M)
_USE_ATTEMPT = re.compile(r"^[ \t]*//[ \t]*use[ \t]+option\b[^\r\n]*$", re.I | re.M)
_PRINT = re.compile(r"^[ \t]*//[ \t]*print[ \t]+(\d+)[ \t]*:[ \t]*(.*?)[ \t]*$", re.I | re.M)
_PRINT_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*print\b(?:[ \t]*\d+[ \t]*:|[^\r\n]*\b(?:colou?rs?|materials?|supports?|brim|after|orientation)"
    r"[ \t]*[=:])[^\r\n]*$", re.I | re.M)
_PRINT_TOGETHER = re.compile(r"^[ \t]*//[ \t]*print[ \t]+together[ \t]*:[ \t]*(.*?)[ \t]*$", re.I | re.M)
# "Print together" alone, or followed by a colon, "=", a bracket or a number, is meant as the
# declaration; a comment that carries on in words ("// Print together with the lid") is prose.
_PRINT_TOGETHER_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*print[ \t]+together[ \t]*(?:[:=\[\d][^\r\n]*)?$", re.I | re.M)
_ZONE = re.compile(r"^[ \t]*//[ \t]*keep[ \t-]+clear[ \t]+([^:\[\r\n]{1,60}?)[ \t]*:[ \t]*"
                   r"(\[[^\]\r\n]*\])[ \t]*to[ \t]*(\[[^\]\r\n]*\])"
                   r"(?:[ \t]*;[ \t]*open[ \t]*=[ \t]*([+-][xyz]))?[ \t]*$", re.I | re.M)
_ZONE_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*keep[ \t-]+clear\b(?:[^\r\n]*\[|[^\r\n]*:[^\r\n]*\d)[^\r\n]*$", re.I | re.M)
_REQUIRES = re.compile(r"^[ \t]*//[ \t]*requires?\b[ \t]*:?[ \t]*(.*?)[ \t]*$", re.I | re.M)
_MAY_JOIN = re.compile(r"^[ \t]*//[ \t]*may[ \t]+join[ \t]*:[ \t]*(\[[^\]\r\n]*\])[ \t]*$",
                       re.I | re.M)
_MAY_JOIN_ATTEMPT = re.compile(r"^[ \t]*//[ \t]*may[ \t-]+join\b[^\r\n]*$", re.I | re.M)
_SCREW_SHAPE = "// Screw <name>: at=[x, y, z]; direction=-z; diameter=4.3; length=12"
_SCREW = re.compile(r"^[ \t]*//[ \t]*screw[ \t]+([^\s:\[][^:\[\r\n]{0,59}?)[ \t]*:[ \t]*(.*?)[ \t]*$",
                    re.I)
# Meant as the declaration: "at=[", or after a colon a field, a point of three numbers or a
# bare "; -z". Other comments that start with the word ("// Screw the lid down last",
# "// Screw size: M4", "// Screw hole at [10, 20, 8]") are prose.
_SCREW_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*screws?(?=[ \t:;])[^\r\n]*?(?:"
    r":[^\r\n]*?(?:\b(?:at|direction|diameter|length)[ \t]*=|;[ \t]*[+-][xyz]\b)"
    r"|\bat[ \t]*=[ \t]*\["
    r"|:[ \t]*\[[ \t]*[-+.\d]+[ \t]*,[ \t]*[-+.\d]+[ \t]*,[ \t]*[-+.\d]+[ \t]*\]"
    r")[^\r\n]*", re.I | re.M)
_VENT_SHAPE = "// Vent <name>: [x0, y0, z0] to [x1, y1, z1]; through=y"
_VENT = re.compile(r"^[ \t]*//[ \t]*vent[ \t]+([^\s:\[][^:\[\r\n]{0,59}?)[ \t]*:[ \t]*"
                   r"(\[[^\]\r\n]*\])[ \t]*to[ \t]*(\[[^\]\r\n]*\])"
                   r"[ \t]*;[ \t]*through[ \t]*=[ \t]*([xyz])[ \t]*$", re.I | re.M)
# Meant as the declaration: a corner after the colon, two corners, or through=. Other
# comments that start with the word ("// Vent slots: 3 mm wide") are prose.
_VENT_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*vents?(?=[ \t:;])[^\r\n]*?(?::[ \t]*\[|\][ \t]*to[ \t]*\[|\bthrough[ \t]*=)"
    r"[^\r\n]*", re.I | re.M)
_LOAD_SHAPE = "// Load path <name>: [x0, y0, z0] to [x1, y1, z1]"
_LOAD = re.compile(r"^[ \t]*//[ \t]*load[ \t]+path[ \t]+([^\s:\[][^:\[\r\n]{0,59}?)[ \t]*:[ \t]*"
                   r"(\[[^\]\r\n]*\])[ \t]*to[ \t]*(\[[^\]\r\n]*\])[ \t]*$", re.I | re.M)
# A point after the colon, or two points, with or without brackets, is meant as the declaration;
# other words are prose.
_LOAD_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*load[ \t]+paths?[ \t]+[^:\[\r\n]{1,60}:[^\r\n]*$"
    r"|^[ \t]*//[ \t]*load[ \t]+paths?(?=[ \t:;=\d\[(])[^\r\n]*?"
    r"(?::[ \t]*[\[({]|\][ \t]*to[ \t]*\[|[:=][^\r\n]*\d[ \t]*,[ \t]*-?\d"
    r"|\d[ \t]*(?:mm)?[)\]]?[ \t]*to[ \t]*[(\[]?-?\d)[^\r\n]*", re.I | re.M)
_HEAT_SHAPE = "// Working temperature: 60 C"
_HEAT = re.compile(r"^[ \t]*//[ \t]*working[ \t]+temperature[ \t]*:[ \t]*(-?\d+(?:\.\d+)?)[ \t]*"
                   r"(?:\u00b0[ \t]*)?C[ \t]*$", re.I | re.M)
# A colon, "=" or number after it, or a temperature later on, is meant as the declaration; other
# words are prose.
_HEAT_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*working[ \t]+temp(?:erature)?s?\b[ \t]*(?:[(\[][^)\]\r\n]*[)\]][ \t]*)?"
    r"(?:[:=\d]|[^\r\n]*?\d[ \t]*(?:\u00b0|deg(?:rees)?\b)?[ \t]*[CF]\b)[^\r\n]*$", re.I | re.M)
_JOIN_HEADER = (
    "// Print Handy joined option: composed by the engine, never from model text.\n"
)
_AUTO_JOIN_DECISION = (
    "parts were joined from '// May join:'; strength, heat, airflow, fastener fit and snaps "
    "are not checked"
)
_HOLE_WORD = re.compile(r"\b(?:screws?|bolts?|nuts?|fasteners?|holes?)\b", re.I)
_FASTENER_WORD = re.compile(r"\b(?:screws?|bolts?|nuts?|fasteners?)\b", re.I)
_HOLES_KEPT = "holes are kept as drawn, not filled"


def _strict(attempt, strict, text, shape):
    """Refuse a line that is meant as a declaration but does not read as one."""
    for line in attempt.findall(text):
        if not strict.fullmatch(line):
            raise ValueError(f"'{line.strip()}' is not readable; write it as '{shape}'")


def _fields(body, where, allowed):
    out = {}
    for field in (f.strip() for f in body.split(";")):
        if not field:
            continue
        key, sep, value = field.partition("=")
        key, value = key.strip().casefold(), value.strip()
        if not sep or key not in allowed:
            raise ValueError(f"{where} may only set {', '.join(f'{k}=' for k in allowed)} "
                             f"separated by ';'; got '{field}'")
        if key in out:
            raise ValueError(f"{where} sets {key}= twice")
        if not value:
            raise ValueError(f"{where} sets {key}= to nothing")
        out[key] = value
    if not out:
        raise ValueError(f"{where} declares nothing; fill it in or remove it")
    return out


def _part_numbers(text, where, count):
    values = [v for v in re.split(r"[\s,]+", text.strip().strip("[]").strip()) if v]
    if not values or not all(re.fullmatch(r"\d{1,3}", v) for v in values):
        raise ValueError(f"{where} needs part numbers like [1, 2]; got '{text}'")
    numbers = [int(v) for v in values]
    if len(set(numbers)) != len(numbers):
        raise ValueError(f"{where} names a part twice")
    for number in numbers:
        if not 1 <= number <= count:
            raise ValueError(f"{where} names part {number}, but the Parts line declares "
                             f"parts 1 to {count}")
    return numbers


def _corner(text, where, needs="two corners like [0, 0, 0] to [10, 10, 10]"):
    values = [v for v in re.split(r"[\s,]+", text.strip("[] \t")) if v]
    try:
        numbers = [float(v) for v in values]
    except ValueError:
        numbers = []
    if len(numbers) != 3 or not all(math.isfinite(v) for v in numbers):
        raise ValueError(f"{where} needs {needs}")
    return numbers


def _words(text):
    return [" ".join(v.split())[:40] for v in text.strip("[] \t").split(",") if v.strip()]


def _read_print(text, count):
    out = {}
    for index_text, body in _PRINT.findall(text):
        index, where = int(index_text), f"the '// Print {index_text}:' line"
        if not 1 <= index <= count:
            raise ValueError(f"{where} names part {index}, but the Parts line declares "
                             f"parts 1 to {count}")
        if index in out:
            raise ValueError(f"part {index} has two '// Print {index}:' lines; declare it once")
        fields = _fields(body, where, ("color", "material", "supports", "brim", "after", "orientation"))
        row = {}
        if "color" in fields:
            row["colors"] = _words(fields["color"])
            if not row["colors"]:
                raise ValueError(f"{where} sets color= to nothing")
        if "material" in fields:
            materials = _words(fields["material"])
            if not materials:
                raise ValueError(f"{where} sets material= to nothing")
            row["material"] = ", ".join(materials)
            row["materials"] = materials
        if "supports" in fields:
            row["supports"] = fields["supports"].casefold()
            if row["supports"] not in SUPPORT_KINDS:
                raise ValueError(f"{where} has supports={fields['supports']}; use one of "
                                 f"{', '.join(SUPPORT_KINDS)}")
        if "brim" in fields:
            match = re.fullmatch(r"(\d+(?:\.\d+)?)[ \t]*(?:mm)?", fields["brim"], re.I)
            if not match or float(match[1]) > 50:
                raise ValueError(f"{where} needs a brim width from 0 to 50 mm; got "
                                 f"'{fields['brim']}'")
            row["brim_mm"] = float(match[1])
        if "after" in fields:
            row["after"] = _part_numbers(fields["after"], f"{where} after=", count)
            if index in row["after"]:
                raise ValueError(f"{where} makes part {index} wait for itself")
        if "orientation" in fields:
            angles = _corner(fields["orientation"], f"{where} orientation=")
            row["orientation_deg"] = angles
        out[index] = row
    return out


def _read_screws(text):
    """[{"name", "at", "direction", "diameter", "length"}] of the '// Screw' lines."""
    out = []
    for line in _SCREW_ATTEMPT.findall(text):
        name, body = _SCREW.fullmatch(line).groups()
        name = " ".join(name.split())
        where = f"the '// Screw {name}:' line"
        fields = _fields(body, where, ("at", "direction", "diameter", "length"))
        absent = [key for key in ("at", "direction", "diameter", "length") if key not in fields]
        if absent:
            raise ValueError(f"{where} needs {', '.join(f'{key}=' for key in absent)}; write it "
                             f"as '{_SCREW_SHAPE}'")
        row = {"name": name, "at": _corner(fields["at"], where, "at= as one point like [10, 20, 8]"),
               "direction": fields["direction"].lower()}
        if not re.fullmatch(r"[+-][xyz]", row["direction"]):
            raise ValueError(f"{where} needs direction= as the way the screw travels: +x, -x, +y, "
                             f"-y, +z or -z; got '{fields['direction']}'")
        for key, (least, most) in (("diameter", SCREW_DIAMETER_MM), ("length", SCREW_LENGTH_MM)):
            match = re.fullmatch(r"(\d+(?:\.\d+)?)[ \t]*(?:mm)?", fields[key], re.I)
            if not match or not least <= float(match[1]) <= most:
                raise ValueError(f"{where} needs {key}= from {least:g} to {most:g} mm; got "
                                 f"'{fields[key]}'")
            row[key] = float(match[1])
        if name.casefold() in {screw["name"].casefold() for screw in out}:
            raise ValueError(f"{where} appears twice; give every screw its own name")
        out.append(row)
    if len(out) > MAX_SCREWS:
        raise ValueError(f"at most {MAX_SCREWS} '// Screw' lines are checked")
    return out


def _read_vents(text):
    """[{"name", "lo", "hi", "through"}] of the '// Vent' lines."""
    out = []
    for name, low, high, through in _VENT.findall(text):
        name = " ".join(name.split())
        where = f"the '// Vent {name}:' line"
        lo, hi = _corner(low, where), _corner(high, where)
        if any(b - a < 0.1 for a, b in zip(lo, hi, strict=True)):
            raise ValueError(f"{where} must run from its low corner to its high corner, at least "
                             "0.1 mm in each direction")
        if name.casefold() in {vent["name"].casefold() for vent in out}:
            raise ValueError(f"{where} appears twice; give every vent its own name")
        out.append({"name": name, "lo": lo, "hi": hi, "through": through.lower()})
    if len(out) > MAX_VENTS:
        raise ValueError(f"at most {MAX_VENTS} '// Vent' lines are checked")
    return out


def _read_load_paths(text):
    """[{"name", "from", "to"}] of the '// Load path' lines."""
    out = []
    for name, start, end in _LOAD.findall(text):
        name = " ".join(name.split())
        where = f"the '// Load path {name}:' line"
        needs = "two points like [0, 0, 10] to [120, 0, 10]"
        row = {"name": name, "from": _corner(start, where, needs), "to": _corner(end, where, needs)}
        if math.dist(row["from"], row["to"]) < 1.0:
            raise ValueError(f"{where} must run at least 1 mm, from where the load sits to where it is held")
        if name.casefold() in {path["name"].casefold() for path in out}:
            raise ValueError(f"{where} appears twice; give every load path its own name")
        out.append(row)
    if len(out) > MAX_LOAD_PATHS:
        raise ValueError(f"at most {MAX_LOAD_PATHS} '// Load path' lines are checked")
    return out


def _read_heat(text):
    """The declared working temperature in C, or None."""
    found = [float(value) for value in _HEAT.findall(text)]
    if len(found) > 1:
        raise ValueError("the '// Working temperature:' line must appear only once")
    least, most = WORKING_TEMPERATURE_C
    if found and not least <= found[0] <= most:
        raise ValueError(f"the '// Working temperature:' line needs {least:g} to {most:g} C; got "
                         f"{found[0]:g}")
    return found[0] if found else None


def _levels(members, prints):
    """{part: how many printed-before steps precede it}; ValueError on a loop."""
    levels = {}

    def level(index, path):
        if index in path:
            raise ValueError("the after= print order goes in a loop through part "
                             f"{index}; no order can satisfy it")
        if index not in levels:
            before = [b for b in (prints.get(index) or {}).get("after") or [] if b in members]
            levels[index] = max((level(b, path | {index}) + 1 for b in before), default=0)
        return levels[index]

    # A wait for a part outside ``members`` is refused before this matters:
    # by read_options for Option 1, by _compare for every other option.
    for index in members:
        level(index, frozenset())
    return levels


def read_options(source, names) -> dict:
    """What a multi-part design declares about its build options, validated.

    Returns ``{"options": [{"number", "parts", "joints", "hardware"}...],
    "use": int | None, "print": {part: {...}}, "keep_clear": [{"name", "lo",
    "hi", "open": "+x".."-z" | None}], "requires": [text], "screws": [{"name",
    "at", "direction", "diameter", "length"}], "vents": [{"name", "lo", "hi",
    "through": "x" | "y" | "z"}], "working_temperature_c": float | None,
    "load_paths": [{"name", "from", "to"}]}``. Without ``// Option N:`` lines
    there is one option holding every part. Raises ValueError in words the model can act on;
    a line that is meant as a declaration is refused, never skipped.
    """
    text, count = str(source or ""), len(names)
    everything = list(range(1, count + 1))
    out = {"options": [{"number": 1, "parts": everything, "joints": None, "hardware": None}],
           "use": None, "print": {}, "print_together": [], "keep_clear": [], "requires": [],
           "may_join": [], "screws": [], "vents": [],
           "working_temperature_c": None, "load_paths": []}
    if not names:
        return out
    _strict(_OPTION_ATTEMPT, _OPTION, text,
            "// Option N: parts=[1, 2]; joints=2; hardware=4 M4 screws")
    _strict(_USE_ATTEMPT, _USE, text, "// Use option: N")
    _strict(_PRINT_ATTEMPT, _PRINT, text,
            "// Print N: color=black; material=PETG; supports=none; brim=5; after=[1]; orientation=[0, 0, 0]")
    _strict(_PRINT_TOGETHER_ATTEMPT, _PRINT_TOGETHER, text, "// Print together: [1, 2]")
    _strict(_ZONE_ATTEMPT, _ZONE, text, "// Keep clear <name>: [x0, y0, z0] to [x1, y1, z1]; open=+z")
    _strict(_MAY_JOIN_ATTEMPT, _MAY_JOIN, text, "// May join: [2, 3]")
    _strict(_SCREW_ATTEMPT, _SCREW, text, _SCREW_SHAPE)
    _strict(_VENT_ATTEMPT, _VENT, text, _VENT_SHAPE)
    _strict(_HEAT_ATTEMPT, _HEAT, text, _HEAT_SHAPE)
    _strict(_LOAD_ATTEMPT, _LOAD, text, _LOAD_SHAPE)

    found = {}
    for number_text, body in _OPTION.findall(text):
        number, where = int(number_text), f"the '// Option {number_text}:' line"
        if number in found:
            raise ValueError(f"there are two '// Option {number}:' lines; number each option once")
        fields = _fields(body, where, ("parts", "joints", "hardware"))
        if "parts" not in fields:
            raise ValueError(f"{where} needs parts=[...], the part numbers it is built from")
        joints = fields.get("joints")
        if joints is not None and not re.fullmatch(r"\d{1,3}", joints):
            raise ValueError(f"{where} needs a whole number of joints; got '{joints}'")
        found[number] = {"number": number,
                         "parts": sorted(_part_numbers(fields["parts"], f"{where} parts=", count)),
                         "joints": None if joints is None else int(joints),
                         "hardware": (" ".join(fields["hardware"].split())[:120]
                                      if "hardware" in fields else None)}
    if found:
        if sorted(found) != list(range(1, len(found) + 1)) or len(found) > MAX_OPTIONS:
            raise ValueError("number the '// Option N:' lines 1, 2, 3 and so on, with Option 1 the "
                             f"safe design and at most {MAX_OPTIONS} options")
        options = [found[n] for n in sorted(found)]
        if len({tuple(o["parts"]) for o in options}) != len(options):
            raise ValueError("two '// Option N:' lines name the same parts")
        unused = sorted(set(everything) - {p for o in options for p in o["parts"]})
        if unused:
            raise ValueError(f"part {unused[0]} is in no '// Option N:' line; add it to the "
                             "options that print it")
        out["options"] = options
    first = set(out["options"][0]["parts"])
    may_join = []
    for raw in _MAY_JOIN.findall(text):
        group = sorted(_part_numbers(raw, "the '// May join:' line", count))
        if len(group) < 2:
            raise ValueError("the '// May join:' line needs at least two parts to join, like "
                             "'// May join: [2, 3]'")
        for index in group:
            if index not in first:
                raise ValueError(f"the '// May join:' line names part {index}, which Option 1 "
                                 "does not print")
        if group in may_join:
            raise ValueError("two '// May join:' lines name the same parts")
        may_join.append(group)
    if len(out["options"]) + len(may_join) > MAX_OPTIONS:
        raise ValueError(f"at most {MAX_OPTIONS} options are supported (including "
                         "'// May join:' groups)")
    out["may_join"] = may_join
    total_options = len(out["options"]) + len(may_join)
    uses = _USE.findall(text)
    if uses:
        if len(uses) > 1 or not 1 <= int(uses[0]) <= total_options:
            raise ValueError("the '// Use option:' line must appear once and name one of the "
                             f"{total_options} options")
        out["use"] = int(uses[0])
    out["print"] = _read_print(text, count)
    _levels(everything, out["print"])
    for index in sorted(first):
        outside = set((out["print"].get(index) or {}).get("after") or []) - first
        if outside:
            raise ValueError(f"part {index} waits for part {min(outside)}, which Option 1 does "
                             "not print")
    for name, low, high, way in _ZONE.findall(text):
        name, where = " ".join(name.split()), f"the '// Keep clear {name.strip()}:' line"
        lo, hi = _corner(low, where), _corner(high, where)
        if any(b - a < 0.1 for a, b in zip(lo, hi, strict=True)):
            raise ValueError(f"{where} must run from its low corner to its high corner, at least "
                             "0.1 mm in each direction")
        if name.casefold() in {z["name"].casefold() for z in out["keep_clear"]}:
            raise ValueError(f"{where} appears twice; give every zone its own name")
        out["keep_clear"].append({"name": name, "lo": lo, "hi": hi, "open": way.lower() or None})
    if len(out["keep_clear"]) > MAX_KEEP_CLEAR:
        raise ValueError(f"at most {MAX_KEEP_CLEAR} '// Keep clear' zones are checked")
    out["screws"] = _read_screws(text)
    out["vents"] = _read_vents(text)
    out["working_temperature_c"] = _read_heat(text)
    out["load_paths"] = _read_load_paths(text)
    for line in _REQUIRES.findall(text):
        for item in _words(line):
            if item.casefold() not in {r.casefold() for r in out["requires"]}:
                out["requires"].append(item)
    if len(out["requires"]) > MAX_REQUIREMENTS:
        raise ValueError(f"at most {MAX_REQUIREMENTS} '// Requires:' items are kept; combine some")
    option_one = set(out["options"][0]["parts"])
    for body in _PRINT_TOGETHER.findall(text):
        group = _part_numbers(body, "the '// Print together:' line", count)
        if len(group) < 2:
            raise ValueError("the '// Print together:' line needs at least two part numbers like [1, 2]")
        for number in group:
            if number not in option_one:
                raise ValueError(f"the '// Print together:' line names part {number}, "
                                 "which Option 1 does not print")
        out["print_together"].append(sorted(group))
    return out


_CHOOSE = re.compile(r"^\s*(?:please\s+)?(?:use|pick|choose|take|go\s+with)\s+option\s+"
                     r"(\d{1,2}|auto(?:matic)?)\s*[.!]?\s*$", re.I)


def choose_option(source, names, instruction):
    """'use option 2' as an edit of the source: (new source, changes) or None.

    'use option auto' removes the choice. An option the design does not have
    is not handled here, so the request goes to the model like any change.
    """
    match = _CHOOSE.match(str(instruction or ""))
    if not match or not names:
        return None
    try:
        declared = read_options(source, names)
    except ValueError:
        return None
    wanted = None if match[1].casefold().startswith("auto") else int(match[1])
    total = len(declared["options"]) + len(declared.get("may_join") or [])
    if total < 2 or (wanted and not 1 <= wanted <= total):
        return None
    body = re.sub(_USE.pattern + r"\n?", "", source, flags=re.I | re.M)
    if wanted:
        body = f"// Use option: {wanted}\n" + body
    return body, [("option", declared["use"], wanted)]


# ---------------------------------------------------------------- measurement

def _steep_overhang_mm2(triangles):
    """Area facing down more steeply than 45 degrees and off the bed, as printed."""
    limit = -math.cos(math.radians(STEEP_OVERHANG_DEG))
    floor = min(p[2] for tri in triangles for p in tri)
    total = 0.0
    for a, b, c in triangles:
        ux, uy, uz = (b[i] - a[i] for i in range(3))
        vx, vy, vz = (c[i] - a[i] for i in range(3))
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        size = math.sqrt(nx * nx + ny * ny + nz * nz)
        if size > 1e-12 and nz / size < limit - 1e-9 and min(a[2], b[2], c[2]) > floor + 0.2:
            total += size / 2.0
    return total


def _measure(path, row, prints):
    """One exported part, measured. Raises when the file is not a readable mesh."""
    from . import assembly_check
    from .geometry_layout import _xy_hull
    from .orca_adapter import read_stl_triangles
    path = Path(path)
    report = assembly_check.describe_part(
        path, declaration={k: row[k] for k in ("role", "assembly_transform") if row.get(k)})
    triangles = read_stl_triangles(path)
    if not len(triangles):
        raise ValueError("the part has no triangles")
    bounds = None
    if report.transform:
        points = {tuple(float(v) for v in p) for tri in triangles for p in tri}
        placed = [assembly_check.apply_transform(report.transform, p) for p in points]
        bounds = ([min(p[i] for p in placed) for i in range(3)],
                  [max(p[i] for p in placed) for i in range(3)])
    return {"index": row["index"], "name": row["part"], "path": path, "row": row,
            "report": report, "role": report.declared_role or report.role,
            "hull": [tuple(p) for p in _xy_hull(triangles)], "dims": report.dims,
            "faces": int(report.info["faces"]), "volume": report.volume,
            "overhang": _steep_overhang_mm2(triangles), "bounds": bounds,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "print": prints.get(row["index"]) or {}}


# ---------------------------------------------------------------- plates

def _skirt(cfg):
    """({"width_mm", "per_object"}, "") from the target printer's slicer profile.

    ``width_mm`` is how far the skirt reaches past the part and its brim. The
    second value says why it is unknown; an unknown skirt counts as none and
    the plan says so. Loops the slicer adds to reach a minimum skirt length
    are not known here.
    """
    folder = ((cfg or {}).get("orca") or {}).get("templates")
    if not folder:
        return None, "the printer's slicer profile is not configured"

    def number(key):
        value = process.get(key)
        return float(value[0] if isinstance(value, list) and value else value)
    try:
        process = json.loads((Path(folder) / "process.json").read_text(encoding="utf-8"))
        loops = number("skirt_loops")
        if loops == 0:
            return {"width_mm": 0.0, "per_object": False}, ""
        distance, line = number("skirt_distance"), number("initial_layer_line_width")
        width = distance + loops * line
        if loops < 0 or distance < 0 or line <= 0 or not math.isfinite(width):
            raise ValueError("a skirt setting is out of range")
        # OrcaSlicer writes "combined" or "perobject" (s_keys_map_SkirtType), and means
        # combined when the key is absent. Anything else could need more room.
        kind = process.get("skirt_type")
        kind = str(kind[0] if isinstance(kind, list) and kind else kind or "combined").casefold()
        if kind not in ("combined", "perobject"):
            raise ValueError(f"unknown skirt_type {kind!r}")
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.info("skirt settings could not be read: %r", exc)
        return None, "the skirt in the printer's slicer profile could not be read"
    return {"width_mm": round(width, 3), "per_object": kind == "perobject"}, ""


def _bed(cfg):
    """The target printer's packing geometry, or (None, why it is unknown)."""
    from . import orca_adapter, plate_merge
    from .design import build_volume
    from .split_fit import _declared_exclusions
    volume = build_volume(cfg)
    if volume is None:
        return None, "the printer's bed size is not configured"
    model = ((cfg or {}).get("printer") or {}).get("model")
    try:
        exclusions = _declared_exclusions({"printer_model": model} if model else None)
    except RuntimeError:
        return None, "the printer's bed exclusion zones could not be read"
    layout, tower = (cfg or {}).get("layout") or {}, (cfg or {}).get("prime_tower") or {}
    skirt, skirt_problem = _skirt(cfg)
    reach = skirt["width_mm"] if skirt else 0.0
    own_skirts = bool(skirt and skirt["per_object"])
    # The edge settings may already leave room for the skirt (docs/SETTINGS.md
    # says to raise them), so the larger of the two holds, never their sum.
    least = MIN_EDGE_MM + reach if reach else 0.0
    single = max(least, float(layout.get("single_copy_edge_mm", orca_adapter.SINGLE_COPY_EDGE_MM)))
    spacing = float(layout.get("merge_spacing_mm", plate_merge.SPACING_MM))
    return {"xy": (volume[0], volume[1]), "z": volume[2] or math.inf, "exclusions": exclusions,
            "single_edge": single,
            "edge": max(single, float(layout.get("merge_edge_margin_mm",
                                                 plate_merge.EDGE_MARGIN_MM))),
            "spacing": max(spacing, 2 * reach) if own_skirts else spacing,
            "skirt": reach, "own_skirts": own_skirts, "skirt_problem": skirt_problem,
            "tower": float(tower.get("size_mm", plate_merge.TOWER_MM)),
            "tower_gap": float(tower.get("part_clearance_mm", plate_merge.TOWER_CLEARANCE_MM)),
            }, ""


def _hull_for(part, *, bare=False):
    """The XY hull used for placement: measured printed hull when present, else bare mesh hull."""
    if bare:
        return part["hull"]
    return part.get("measured_hull") or part["hull"]


def _extra_mm(part, support_allowance=SUPPORT_ALLOWANCE_MM):
    """What prints outside the part's own outline: declared brim, support allowance.

    A part with a ``measured_hull`` already carries its printed supports and brim.
    """
    if part.get("measured_hull") is not None:
        return 0.0
    return (float(part["print"].get("brim_mm") or 0.0)
            + (float(support_allowance) if part["print"].get("supports") == "slicer" else 0.0))


def _yaws(part, *, bare=False):
    from .split_fit import lay_flat_yaw
    laid = lay_flat_yaw(_hull_for(part, bare=bare))
    extra = [laid[0], laid[0] + 90.0] if laid and laid[0] >= 0.01 else []
    return [0.0, 90.0, *extra]


def _place(members, bed, *, edge, bare=False, support_allowance=SUPPORT_ALLOWANCE_MM):
    """{part index: corner} for ``[(part, yaw)]`` on one bed, or None.

    ``bare`` asks only whether the outlines fit the bed clear of exclusions,
    with no margin, brim, skirt or tower.
    """
    from .plate_merge import _polygon_area, pack_polygon
    from .split_fit import _rotate_hull_xy
    hulls = {part["index"]: _rotate_hull_xy(_hull_for(part, bare=bare), yaw) for part, yaw in members}
    feature = 0.0 if bare else max(_extra_mm(part, support_allowance) for part, _yaw in members)
    if not bare and any(len(part["print"].get("colors") or ()) > 1
                        or len(part["print"].get("materials") or ()) > 1 for part, _yaw in members):
        grown = max(0.0, bed["tower_gap"] - bed["spacing"] - 2 * feature)
        side = bed["tower"] + 2 * grown
        hulls["tower"] = [(0.0, 0.0), (side, 0.0), (side, side), (0.0, side)]
    if sum(_polygon_area(h) for h in hulls.values()) > bed["xy"][0] * bed["xy"][1]:
        return None
    skirt = 0.0 if bare else bed["skirt"]
    zones = [(x0 - skirt, y0 - skirt, x1 + skirt, y1 + skirt)
             for x0, y0, x1, y1 in bed["exclusions"]]
    corners = pack_polygon(hulls, bed["xy"], spacing=bed["spacing"], edge=edge,
                           exclusions=zones, feature=feature, max_nodes=PACK_NODES)
    if corners and skirt and zones and len(hulls) > 1 and not bed["own_skirts"] \
            and _skirt_meets(hulls, corners, zones, feature):
        return None  # another plate instead: more plates, never a wrong one
    return corners


def _skirt_meets(hulls, corners, zones, feature):
    """Whether the one skirt around every part of a plate crosses an exclusion.

    ``zones`` are already grown by the skirt. The skirt runs around all the
    parts together, so it can cross a zone that lies between them.
    """
    from .orca_adapter import _hull
    from .plate_merge import _polygons_overlap, _rect_polygon, hull_distance
    points = []
    for key, hull in hulls.items():
        low = min(p[0] for p in hull), min(p[1] for p in hull)
        points += [(x - low[0] + corners[key][0], y - low[1] + corners[key][1]) for x, y in hull]
    around = _hull(points)
    return any(_polygons_overlap(around, _rect_polygon(zone))
               or hull_distance(around, _rect_polygon(zone)) < feature - 1e-9 for zone in zones)


def _plate_key(part):
    """Parts share a plate only with the same declared material and colors."""
    declared = part["print"]
    return (str(declared.get("material") or "").casefold(),
            tuple(sorted(c.casefold() for c in declared.get("colors") or ())))


def plan_plates(parts, bed, *, support_allowance=SUPPORT_ALLOWANCE_MM):
    """(plates, problem): the fewest plates a bounded first-fit search finds.

    Largest outline first, each part joins the first plate it fits in one of
    its flat turns. A part printed after another is never on the same or an
    earlier plate, and parts of different declared material or color never
    share one. A part that fits the bed only without its margin, brim, skirt
    or tower gets its own plate marked ``tight``. ``problem`` names a part that
    fits no plate.
    """
    from .plate_merge import _polygon_area
    levels = _levels([p["index"] for p in parts], {p["index"]: p["print"] for p in parts})
    plates, tries = [], 0
    for part in sorted(parts, key=lambda p: (levels[p["index"]], _plate_key(p),
                                             -_polygon_area(_hull_for(p)), p["index"])):
        if part["dims"][2] > bed["z"]:
            return None, f"{part['name']} is {part['dims'][2]:g} mm tall, over the build height"
        group = (levels[part["index"]], _plate_key(part))
        for plate in plates:
            if plate["group"] != group or plate["tight"]:
                continue
            corners = None
            for yaw in _yaws(part, bare=False):
                if tries >= MAX_JOIN_TRIES:
                    break
                tries += 1
                members = [*plate["members"], (part, yaw)]
                corners = _place(members, bed, edge=bed["edge"],
                                 support_allowance=support_allowance)
                if corners is not None:
                    plate["members"], plate["corners"] = members, corners
                    break
            if corners is not None:
                break
        else:
            solo = None
            for tight, yaw in [(t, y) for t in (False, True) for y in _yaws(part, bare=t)]:
                corners = _place([(part, yaw)], bed, bare=tight,
                                 edge=0.0 if tight else bed["single_edge"],
                                 support_allowance=support_allowance)
                if corners is not None:
                    solo = (yaw, corners)
                    break
            if solo is None:
                return None, (f"{part['name']} ({part['dims'][0]:g} x {part['dims'][1]:g} mm) does "
                              "not fit the bed on its own")
            plates.append({"group": group, "members": [(part, solo[0])], "corners": solo[1],
                           "tight": tight})
    return [{"tight": plate["tight"], "tower": "tower" in plate["corners"],
             "parts": [{"index": part["index"], "name": part["name"], "yaw_deg": yaw,
                        "corner_mm": [round(v, 3) for v in plate["corners"][part["index"]]]}
                       for part, yaw in plate["members"]]} for plate in plates], ""


def _plate_signature(plates):
    if plates is None:
        return None
    return tuple((bool(plate["tight"]), bool(plate["tower"]),
                  tuple(sorted(part["index"] for part in plate["parts"])))
                 for plate in plates)


def _support_sensitive(printed, bed, plates_default):
    """True when planning with 0, 5 and 15 mm of support room does not give identical plates."""
    if not bed or not any(p["print"].get("supports") == "slicer" for p in printed):
        return False
    signatures = {_plate_signature(plates_default)}
    for allowance in SUPPORT_TRIAL_ALLOWANCES_MM:
        if allowance == SUPPORT_ALLOWANCE_MM:
            continue
        trial, _problem = plan_plates(printed, bed, support_allowance=allowance)
        signatures.add(_plate_signature(trial))
        if len(signatures) > 1:
            return True
    return False


def _default_measure_part(part, *, cfg, state, timeout):
    from . import orca_adapter
    return orca_adapter.measure_support_footprint(
        part["path"], cfg=cfg, state=state,
        brim_mm=float(part["print"].get("brim_mm") or 0.0),
        declared_material=part["print"].get("material"),
        timeout=timeout)


# ---------------------------------------------------------------- comparison

def _structural(parts):
    return [p for p in parts if p["role"] not in ("coupon", "reference")]


def _assembled(parts):
    """The placed size of the structural parts, or None when one is not placed."""
    bounds = [p["bounds"] for p in _structural(parts)]
    if not bounds or any(b is None for b in bounds):
        return None
    return [[min(b[0][i] for b in bounds) for i in range(3)],
            [max(b[1][i] for b in bounds) for i in range(3)]]


def _way_out(zone, parts):
    """(lo, hi) of an opening's box carried straight out past every placed part."""
    lo, hi = list(zone["lo"]), list(zone["hi"])
    for i in range(3):
        inset = min(OPENING_INSET_MM, (hi[i] - lo[i]) / 4.0)
        lo[i], hi[i] = lo[i] + inset, hi[i] - inset
    axis, placed = "xyz".index(zone["open"][1]), [p["bounds"] for p in parts if p["bounds"]]
    if zone["open"][0] == "+":
        hi[axis] = max([hi[axis], *(b[1][axis] + 1.0 for b in placed)])
    else:
        lo[axis] = min([lo[axis], *(b[0][axis] - 1.0 for b in placed)])
    return lo, hi


def _check_zones(parts, zones, folder):
    """([(level, text)] of what is in a declared keep-clear zone, [zones shown clear]).

    ``fail`` is a blocked zone, ``warn`` one that could not be told, ``note``
    something the person should know.

    A zone is clear only when every part that belongs in the assembly has a
    declared place and the solid test found each one out of the zone.
    Reference geometry in a zone or in the way out of an opening is a note: it
    may be fitted after the opening is used.
    """
    from . import assembly_check
    from .geometry_layout import write_binary_stl
    out, clear = [], []
    assembled = [p for p in parts if p["role"] != "coupon"]
    for number, zone in enumerate(zones, 1):
        way = zone.get("open")
        found = len(out)
        (x0, y0, z0), (x1, y1, z1) = _way_out(zone, assembled) if way else (zone["lo"], zone["hi"])
        v = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
             (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
        faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
                 (2, 3, 7), (2, 7, 6), (1, 2, 6), (1, 6, 5), (3, 0, 4), (3, 4, 7)]
        box = assembly_check.describe_part(
            write_binary_stl([[v[a], v[b], v[c]] for a, b, c in faces],
                             Path(folder) / f"zone-{number}.stl"),
            declaration={"role": "reference", "assembly_transform": {"translate_mm": [0, 0, 0]}})
        where = (f"the way into '{zone['name']}' from {way.upper()}" if way
                 else f"the keep-clear zone '{zone['name']}'")
        for part in assembled:
            if part["report"].transform is None:
                continue
            for finding in assembly_check.check_assembly_collision(part["report"], box):
                if finding.level == "fail" and part["role"] == "reference":
                    out.append(("note", f"the reference part {part['name']} is in {where}"))
                elif finding.level == "fail":
                    out.append(("fail", f"{part['name']} blocks {where}"))
                elif finding.level == "warn":
                    out.append(("warn", f"{part['name']} touches {where} too closely to tell"))
        if len(out) == found and all(p["report"].transform is not None for p in assembled):
            clear.append(zone["name"] + (f" (open to {way.upper()})" if way else ""))
    return out, clear


def _screw_frame(screw):
    """(axis the screw travels along, +1 or -1, the two axes across it)."""
    axis = "xyz".index(screw["direction"][1])
    return (axis, 1.0 if screw["direction"][0] == "+" else -1.0,
            [i for i in range(3) if i != axis])


def _cut(polygon, limit, side):
    """The part of a (depth, u, v) polygon at or past ``limit``; ``side`` -1 keeps the rest."""
    out = []
    for i, end in enumerate(polygon):
        start = polygon[i - 1]
        a, b = side * (start[0] - limit), side * (end[0] - limit)
        if (a < 0) != (b < 0):
            t = a / (a - b)
            out.append(tuple(start[k] + (end[k] - start[k]) * t for k in range(3)))
        if b >= 0:
            out.append(end)
    return out


def _axis_distance(polygon):
    """How near a flat (depth, u, v) polygon comes to the depth axis."""
    best, sides = math.inf, []
    for i, (_depth, x1, y1) in enumerate(polygon):
        _start, x0, y0 = polygon[i - 1]
        dx, dy = x1 - x0, y1 - y0
        size = dx * dx + dy * dy
        t = min(1.0, max(0.0, -(x0 * dx + y0 * dy) / size)) if size > 0 else 0.0
        best = min(best, math.hypot(x0 + t * dx, y0 + t * dy))
        sides.append(x0 * dy - y0 * dx)
    # The axis goes through the polygon when it is on the same side of every edge.
    if min(sides) >= 0 < max(sides) or max(sides) <= 0 > min(sides):
        return 0.0
    return best


def _in_column(solid, screw, radius, start, stop):
    """Whether the solid's surface enters the round column along the screw between two depths.

    Depth 0 is the declared place and grows the way the screw travels. This is
    exact for the triangles, so a thin skin or a small bump is not missed.
    """
    if start >= stop:
        return False
    (axis, sign, (u, v)), at = _screw_frame(screw), screw["at"]
    lo, hi = [c - radius for c in at], [c + radius for c in at]
    lo[axis], hi[axis] = sorted((at[axis] + sign * start, at[axis] + sign * stop))
    for index in solid._in_box(lo, hi):
        polygon = [(sign * (p[axis] - at[axis]), p[u] - at[u], p[v] - at[v])
                   for p in solid.triangles[index]]
        polygon = _cut(_cut(polygon, start, 1.0), stop, -1.0)
        if polygon and _axis_distance(polygon) < radius:
            return True
    return False


def _wall_mm(solids, screw):
    """How much of the screw's length has material all around the hole.

    Lines beside the hole, just outside its radius, are followed along the
    axis. Depths where enough of them are inside a part count.
    """
    from . import assembly_check
    (axis, sign, (u, v)), length = _screw_frame(screw), screw["length"]
    reach, spans = screw["diameter"] / 2.0 + SCREW_TOLERANCE_MM, []
    way = [0.0, 0.0, 0.0]
    way[axis] = sign * length
    for side in range(SCREW_SIDES):
        # Half a step off, so no line lies in a plane where two parts meet.
        angle = 2.0 * math.pi * (side + 0.5) / SCREW_SIDES
        start = list(screw["at"])
        start[u] += reach * math.cos(angle)
        start[v] += reach * math.sin(angle)
        end = [start[i] + way[i] for i in range(3)]
        lo, hi = [min(p) for p in zip(start, end, strict=True)], \
            [max(p) for p in zip(start, end, strict=True)]
        stops = {0.0, 1.0}
        for solid in solids:
            found = (assembly_check._segment_triangle_t(start, way, solid.triangles[index])
                     for index in solid._in_box(lo, hi))
            stops.update(t for t in found if t is not None)
        for a, b in itertools.pairwise(sorted(stops)):
            middle = tuple(start[i] + way[i] * (a + b) / 2.0 for i in range(3))
            if any(solid.strictly_inside(middle) for solid in solids):
                spans.append((a * length, b * length))
    marks = sorted({mark for span in spans for mark in span})
    return sum(b - a for a, b in itertools.pairwise(marks)
               if sum(lo <= a and b <= hi for lo, hi in spans) >= SCREW_SIDES_NEEDED)


def _judge_screw(screw, assembled, solids, work):
    """(problems, why it was not checked, wall length or None, notes) for one screw hole.

    ``solids`` keeps the placed solids already built for this option.
    """
    from . import assembly_check
    (axis, sign, across), at, length = _screw_frame(screw), screw["at"], screw["length"]
    radius, name = screw["diameter"] / 2.0, screw["name"]
    middle = list(at)
    middle[axis] += sign * length / 2.0
    filling, covering, walls, unsure = [], [], [], []
    for part in assembled:
        if part["bounds"] is None:
            continue
        lo, hi = part["bounds"]
        near, far = sorted(sign * (end[axis] - at[axis]) for end in (lo, hi))
        if near >= length or any(at[i] + radius + SCREW_TOLERANCE_MM <= lo[i]
                                 or at[i] - radius - SCREW_TOLERANCE_MM >= hi[i] for i in across):
            continue  # nowhere near the hole or the way in
        if part["index"] not in solids:
            solids[part["index"]] = assembly_check._placed_solid(part["report"], work)
        solid, info = solids[part["index"]], part["report"].info
        # Only one closed solid has an inside that can be told for certain.
        sound = (assembly_check._closed(info) and assembly_check._resolved(part["report"])
                 and int(info.get("shell_count") or 1) == 1)
        open_radius = radius - SCREW_TOLERANCE_MM
        if _in_column(solid, screw, open_radius, SCREW_TOLERANCE_MM, length - SCREW_END_SLACK_MM) \
                or (sound and solid.strictly_inside(tuple(middle))):
            filling.append(part)
        elif _in_column(solid, screw, open_radius, near - 1.0, SCREW_TOLERANCE_MM):
            covering.append(part)
        if not sound:
            unsure.append(part["name"])
        if far > 0 and part["role"] != "reference":
            walls.append(solid)

    def named(parts):
        return ", ".join(p["name"] for p in parts if p["role"] != "reference")

    # Reference geometry may be put in after the screw, as for a keep-clear zone: said, not judged.
    notes = [f"the reference part {p['name']} is in {where} '{name}'"
             for parts, where in ((filling, "the screw hole"),
                                  (covering, "the straight way in for the screw"))
             for p in parts if p["role"] == "reference"]
    problems, wall = [], None
    if named(filling):
        problems.append(f"the screw hole '{name}' is moved, smaller, too shallow or filled: there "
                        f"is material of {named(filling)} inside the declared "
                        f"{screw['diameter']:g} mm hole")
    if named(covering):
        problems.append(f"the straight way in for the screw '{name}' is blocked by "
                        f"{named(covering)}")
    loose = [p["name"] for p in assembled if p["report"].transform is None]
    if not named(filling):
        wall = round(_wall_mm(walls, screw), 2)
        if wall < SCREW_WALL_MM and not loose and not unsure:
            problems.append(f"the screw hole '{name}' is gone: no printed part has a wall around a "
                            f"{screw['diameter']:g} mm hole at the declared place")
    why = ""
    if not problems and loose:
        why = f"no declared place for {', '.join(loose)}"
    elif not problems and unsure:
        why = f"{', '.join(unsure)} is not one closed solid"
    return problems, why, wall, notes


def _check_screws(parts, screws, expired):
    """([one row for each declared screw hole], [notes]) for one option's placed parts.

    A row's ``state`` is ``kept`` (open inside, a wall around it and a straight
    way in), ``not_kept`` with its ``problems``, ``not_checked`` with ``why``,
    or ``reference_in_way`` when only reference geometry is in it. A hole that
    could not be measured is never ``kept``.
    """
    from . import assembly_check
    rows, notes = [], []
    assembled = [p for p in parts if p["role"] != "coupon"]
    work, solids = assembly_check._Work(assembly_check.MAX_PAIR_WORK), {}
    for screw in screws:
        problems, why, wall, found = [], "", None, []
        if sum(p["faces"] for p in parts) > MAX_OPTION_FACES:
            why = "the parts have too many faces"
        elif expired():
            why = "the time limit for comparing options ran out"
        else:
            try:
                problems, why, wall, found = _judge_screw(screw, assembled, solids, work)
            except assembly_check._WorkLimit:
                why = "it passed the limit on how much one comparison looks at"
        rows.append({"name": screw["name"], "problems": problems, "why": why, "wall_mm": wall,
                     "state": ("not_kept" if problems else "not_checked" if why
                               else "reference_in_way" if found else "kept")})
        notes += found
    return rows, notes


def _shorter_walls(rows, base_rows):
    """Mark the holes that lost part of their wall against Option 1.

    A screw can pass through several parts, and one of them may be gone while
    the rest of the hole is still there.
    """
    measured = ("kept", "reference_in_way")
    before = {row["name"]: row["wall_mm"] for row in base_rows if row["state"] in measured}
    for row in rows:
        was = before.get(row["name"])
        if row["state"] in measured and was is not None and row["wall_mm"] < was - SCREW_WALL_MM:
            row["state"] = "not_kept"
            row["problems"].append(f"part of the screw hole '{row['name']}' is gone: "
                                   f"{row['wall_mm']:g} mm of it has a wall around it, "
                                   f"{was:g} mm in Option 1")


def _screw_texts(result):
    """What the person must know about an option's declared screw holes."""
    out = []
    for row in result.get("screws") or []:
        out += row["problems"]
        if row["state"] == "not_checked":
            out.append(f"the screw hole '{row['name']}' was not checked: {row['why']}")
        elif row["state"] == "reference_in_way":
            out.append(f"a reference part is in the straight way in for the screw hole "
                       f"'{row['name']}', so it was not confirmed kept")
    return out


def _open_area(vent, solids):
    """mm2 of a vent's box that a straight line passes without meeting a part."""
    from . import design_sections
    axis = "xyz".index(vent["through"])
    across = [i for i in range(3) if i != axis]
    us, vs, cell = design_sections.grid([vent["lo"][i] for i in across],
                                        [vent["hi"][i] for i in across])
    blocked = None
    for triangles in solids:
        inside, crossed = design_sections.look_along(
            triangles[:, :, [*across, axis]], us, vs, vent["lo"][axis] + VENT_END_SLACK_MM,
            vent["hi"][axis] - VENT_END_SLACK_MM)
        blocked = inside | crossed if blocked is None else blocked | inside | crossed
    count = len(us) * len(vs) - (0 if blocked is None else int(blocked.sum()))
    return round(count * cell, 1)


def _placed_solids(parts):
    """(placed triangles of each printed part, why they cannot be measured or '')."""
    from . import assembly_check, design_sections
    printed = _structural(parts)
    loose = [p["name"] for p in printed if p["report"].transform is None]
    unsure = [p["name"] for p in printed
              if not (assembly_check._closed(p["report"].info)
                      and assembly_check._resolved(p["report"])
                      and int(p["report"].info.get("shell_count") or 1) == 1)]
    if sum(p["faces"] for p in parts) > MAX_OPTION_FACES:
        return [], "the parts have too many faces"
    if loose:
        return [], f"no declared place for {', '.join(loose)}"
    if unsure:
        return [], f"{', '.join(unsure)} is not one closed solid"
    return [design_sections.placed_triangles(p) for p in printed], ""


def _check_vents(parts, vents, expired):
    """[{"name", "open_mm2" or None, "why"}] for one option's placed parts.

    Reference geometry and coupons are left out: they are not printed parts of
    the assembly.
    """
    if not vents:
        return []
    (solids, why), rows = _placed_solids(parts), []
    for vent in vents:
        late = "" if why or not expired() else "the time limit for comparing options ran out"
        rows.append({"name": vent["name"], "why": why or late,
                     "open_mm2": None if why or late else _open_area(vent, solids)})
    return rows


def _vent_losses(rows, base_rows):
    """What the person must decide about an option's declared vents."""
    out = []
    for row, was in zip(rows, base_rows, strict=True):
        if row["open_mm2"] is None:
            out.append(f"the vent '{row['name']}' was not checked: {row['why']}")
        elif was["open_mm2"] is None:
            out.append(f"the vent '{row['name']}' was not compared: {was['why']} (Option 1)")
        elif row["open_mm2"] < was["open_mm2"] * (1.0 - VENT_AREA_SHARE):
            out.append(f"the vent '{row['name']}' has less open area: {row['open_mm2']:g} mm2, "
                       f"{was['open_mm2']:g} mm2 in Option 1")
    return out


def _vent_line(result, base):
    """The measured open areas of one option, or ''."""
    before = {row["name"]: row["open_mm2"] for row in base.get("vents") or []}
    out = []
    for row in result.get("vents") or []:
        if row["open_mm2"] is None:
            out.append(f"{row['name']} not checked ({row['why']})")
            continue
        was = before.get(row["name"])
        change = ("" if result is base or was is None
                  else f" ({row['open_mm2'] - was:+g} mm2 against Option 1)")
        out.append(f"{row['name']} {row['open_mm2']:g} mm2{change}")
    return "Vent open area, straight through: " + "; ".join(out) + "." if out else ""


def _check_load_paths(parts, paths, expired):
    """[{"name", "section_mm2" or None, "at_mm", "off_mm", "why"}] for one option's placed parts."""
    from . import design_sections
    if not paths:
        return []
    (solids, why), rows = _placed_solids(parts), []
    for path in paths:
        row = {"name": path["name"], "section_mm2": None, "at_mm": None, "off_mm": None, "why": why}
        rows.append(row)
        if why:
            continue
        try:
            area, at, off = design_sections.smallest_section(solids, path["from"], path["to"], expired)
        except TimeoutError:
            row["why"] = "the time limit for comparing options ran out"
        except design_sections.SectionError as exc:
            row["why"] = str(exc)
        else:
            row.update(section_mm2=round(area, 1), at_mm=round(at, 1),
                       off_mm=None if off is None else round(off, 2))
    return rows


def _load_losses(rows, base_rows):
    """What the person must decide about an option's declared load paths."""
    out = []
    for row, was in zip(rows, base_rows, strict=True):
        name, now, before = f"the load path '{row['name']}'", row["section_mm2"], was["section_mm2"]
        if now is None:
            out.append(f"{name} was not checked: {row['why']}")
        elif before is None:
            out.append(f"{name} was not compared: {was['why']} (Option 1)")
        elif now < before * (1.0 - LOAD_SECTION_SHARE):
            out.append(f"{name} has a smaller section: {now:g} mm2 at its smallest, {before:g} mm2 "
                       "in Option 1")
        elif row["off_mm"] is not None and was["off_mm"] is not None \
                and row["off_mm"] > was["off_mm"] + LOAD_OFF_MM:
            out.append(f"the material along {name} is up to {row['off_mm']:g} mm away from it, "
                       f"{was['off_mm']:g} mm in Option 1")
    return out


def _load_line(result, base):
    """The smallest sections of one option, or ''."""
    before = {row["name"]: row["section_mm2"] for row in base.get("load_paths") or []}
    out = []
    for row in result.get("load_paths") or []:
        now, was = row["section_mm2"], before.get(row["name"])
        if now is None:
            out.append(f"{row['name']} not checked ({row['why']})")
            continue
        change = ("" if result is base or was is None
                  else f" ({now - was:+g} mm2 against Option 1)")
        out.append(f"{row['name']} {now:g} mm2, {row['at_mm']:g} mm from its start{change}"
                   if now else f"{row['name']} has a gap {row['at_mm']:g} mm from its start{change}")
    return ("Smallest section on the load path: " + "; ".join(out)
            + ". Joints between parts are not judged." if out else "")


def _check_heat(parts, temperature, state):
    """One row per printed part and filament, against the declared working temperature.

    The filament is the declared one, or the only kind loaded on the printer.
    A row's ``state`` is ``near`` (it softens at or near the temperature),
    ``above`` or ``not_checked`` with ``why``.
    """
    from . import assembly_check, filament_families, printer_state
    if temperature is None:
        return []
    loaded = assembly_check._loaded_materials(state, None) or []
    if len({printer_state.material_family(m) for m in loaded}) != 1:
        loaded = []
    rows = []
    for part in _structural(parts):
        materials = part["print"].get("materials") or (
            [part["print"]["material"]] if part["print"].get("material") else loaded[:1])
        for material in materials or [None]:
            row = {"part": part["name"], "material": material, "softens_c": None, "source": None,
                   "state": "not_checked", "why": ""}
            rows.append(row)
            if material is None:
                row["why"] = "no filament is declared, and the printer's is not known or not one kind"
                continue
            try:
                known = filament_families.softening(material)
            except filament_families.FilamentFamilyError as exc:
                logger.warning("softening temperatures could not be read: %r", exc)
                known = None
            if known is None:
                row["why"] = f"no softening temperature is known for {material}"
                continue
            row["softens_c"], row["source"] = known
            row["state"] = "near" if temperature >= known[0] - HEAT_MARGIN_C else "above"
    return rows


def _heat_texts(rows, temperature):
    """[(state, text)] of the rows that are not clear, parts with the same finding in one text."""
    groups = {}
    for row in rows:
        if row["state"] != "above":
            groups.setdefault((row["state"], row["material"], row["why"]), []).append(row)
    out = []
    for (state, material, why), same in groups.items():
        names, first = ", ".join(row["part"] for row in same), same[0]
        many = len(same) > 1
        out.append((state, (
            f"{names} {'were' if many else 'was'} not checked against {temperature:g} C: {why}"
            if state == "not_checked" else
            f"{names} in {material} {'soften' if many else 'softens'} near the working temperature: "
            f"about {first['softens_c']:g} C ({first['source']}), declared {temperature:g} C")))
    return out


def _heat_losses(rows, base_rows, temperature):
    """What an option's filaments add to Option 1's heat warnings.

    A part is compared with itself in Option 1, and a new part with all the
    parts it replaces: one block for two halves in the same filament adds
    nothing, one in place of a part that did not soften does.
    """
    before, parts = {}, {row["part"] for row in rows}
    for row in base_rows:
        before.setdefault(row["part"], set()).add((row["state"], row["material"]))
    gone = [found for part, found in before.items() if part not in parts]
    replaced = set.intersection(*gone) if gone else set()
    return [text for _state, text in _heat_texts(
        [row for row in rows if (row["state"], row["material"]) not in before.get(row["part"], replaced)],
        temperature)]


def _heat_lines(rows, temperature):
    """The chosen option's filaments against the working temperature, in chat words."""
    lines = [("Warning: " if state == "near" else "Note: ") + text + "."
             for state, text in _heat_texts(rows, temperature)]
    clear = {f"{row['material']} about {row['softens_c']:g} C ({row['source']})": None
             for row in rows if row["state"] == "above"}
    if clear:
        lines.append(f"Softens over {HEAT_MARGIN_C:g} C above the declared {temperature:g} C: "
                     + "; ".join(clear) + ". That does not show that a part keeps its shape under load.")
    return lines


def _describe(option, parts, bed, bed_problem):
    """The counts and measurements of one option, each under its own name."""
    printed = [p for p in parts if p["role"] != "reference"]
    plates, problem = plan_plates(printed, bed) if bed else (None, bed_problem)
    volumes = [p["volume"] for p in printed]
    return {"number": option["number"], "parts": option["parts"],
            "printed_parts": len(printed), "structural_parts": len(_structural(parts)),
            "distinct_files": len({p["sha256"] for p in printed}),
            "slicer_objects": len(printed), "plates": plates, "plate_problem": problem,
            "joints": option["joints"], "hardware": option["hardware"],
            "solid_volume_cm3": (None if any(v is None for v in volumes)
                                 else round(sum(volumes) / 1000.0, 2)),
            "steep_overhang_cm2": round(sum(p["overhang"] for p in printed) / 100.0, 2),
            "assembled_mm": _assembled(parts), "rejected": [], "needs_decision": [], "notes": [],
            "clear_zones": [], "screws": [], "vents": [], "heat": [],
            "load_paths": [],
            "measured": [{"index": p["index"], "name": p["name"], "role": p["role"],
                          "file": p["path"].name, "sha256": p["sha256"],
                          "dimensions_mm": list(p["dims"]), "volume_mm3": p["volume"],
                          "steep_overhang_mm2": round(p["overhang"], 2), "faces": p["faces"],
                          "assembly_transform": p["report"].transform,
                          "print": p["print"]} for p in parts]}


def _dropped(kept, removed, added):
    """What an option loses by replacing ``removed`` with ``added`` (never allowed)."""
    out = []
    waited_for = {b for p in [*kept, *removed] for b in p["print"].get("after") or []}
    for part in removed:
        if part["role"] in ("coupon", "reference"):
            out.append(f"it leaves out {part['name']} ({part['role']})")
        if part["print"].get("supports") == "designed":
            out.append(f"it leaves out {part['name']}, which carries designed supports")
        if part["print"].get("after") or part["index"] in waited_for:
            out.append(f"it leaves out {part['name']}, which has a declared print order")
    if any(p["role"] == "rack_ear" for p in removed) and not any(p["role"] == "rack_ear"
                                                                  for p in added):
        out.append("no part takes over the declared rack ear role")
    finishes = {_plate_key(p) for p in removed}
    if len(finishes) > 1:
        out.append("it joins parts of different declared color or material, which one part file "
                   "cannot keep apart")
    elif finishes and {_plate_key(p) for p in added} != finishes:
        out.append("it changes the declared color or material")
    return out


def _mesh_has_through_hole(path: Path) -> bool:
    """True when a closed mesh has genus > 0 (V - E + F < 2), indicating a through hole."""
    from .orca_adapter import read_stl_triangles
    triangles = read_stl_triangles(path)
    if not triangles:
        return False
    verts = set()
    edges = set()
    for tri in triangles:
        pts = [tuple(round(float(c), 4) for c in p) for p in tri]
        verts.update(pts)
        for a, b in ((pts[0], pts[1]), (pts[1], pts[2]), (pts[2], pts[0])):
            if a != b:
                edges.add((a, b) if a < b else (b, a))
    return len(verts) - len(edges) + len(triangles) < 2


def _leftover_holes_note(joined_part, base_option, group_parts, zones) -> str:
    """Return a note when leftover holes are kept as drawn, else ''.

    They are called screw holes only when the declared hardware or a part or zone name says fastener.
    A hole the mesh alone shows may be for a cable or for air, so it is named as a through hole.
    """
    hardware = base_option.get("hardware")
    if hardware and _FASTENER_WORD.search(str(hardware)):
        return f"leftover screw holes ({hardware}) are kept as drawn, not filled"
    names = [str(hardware or "")] + [p["name"] for p in group_parts] + [z["name"] for z in zones]
    if any(_FASTENER_WORD.search(name) for name in names):
        return f"leftover screw {_HOLES_KEPT}"
    if any(_HOLE_WORD.search(name) for name in names):
        return f"leftover {_HOLES_KEPT}"
    try:
        if _mesh_has_through_hole(joined_part["path"]):
            return f"through {_HOLES_KEPT}"
    except Exception as exc:
        logger.debug("joined mesh leftover hole check failed: %r", exc)
        return ""
    return ""


def _join_parts(group_parts, out_stl: Path, *, timeout_s: float, runner=None):
    """Union exported part STLs in their declared places with OpenSCAD.

    Never writes model text and never modifies Option 1's files.
    Returns ``(ok, error_text, origin_mm)``.
    """
    from . import design
    origin = [min(p["bounds"][0][k] for p in group_parts) for k in range(3)]
    lines = [_JOIN_HEADER,
             f"translate([{-origin[0]:.6f}, {-origin[1]:.6f}, {-origin[2]:.6f}])",
             "union() {"]
    with tempfile.TemporaryDirectory(prefix="ph-join-") as stage_str:
        stage = Path(stage_str)
        for part in group_parts:
            staged_name = f"part-{part['index']}.stl"
            shutil.copyfile(part["path"], stage / staged_name)
            transform = part["report"].transform or {}
            tx, ty, tz = (float(v) for v in transform.get("translate_mm") or (0.0, 0.0, 0.0))
            rx, ry, rz = (float(v) for v in transform.get("rotate_deg") or (0.0, 0.0, 0.0))
            lines.append(
                f"  translate([{tx:.6f}, {ty:.6f}, {tz:.6f}]) "
                f"rotate([{rx:.6f}, {ry:.6f}, {rz:.6f}]) "
                f'import("{staged_name}", convexity=10);'
            )
        lines.append("}")
        scad_path = stage / "join.scad"
        rendered_stl = stage / "joined.stl"
        scad_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            ok, error = design.render_scad(scad_path, rendered_stl,
                                           timeout_s=timeout_s, runner=runner)
        except Exception as exc:
            return False, str(exc), origin
        if not ok:
            return False, error, origin
        shutil.copyfile(rendered_stl, out_stl)
    return True, "", origin


def _joined_print_settings(group_parts):
    """Print settings inherited by a synthesized joined part when compatible."""
    out = {}
    keys = {_plate_key(p) for p in group_parts}
    if len(keys) == 1:
        first_print = group_parts[0]["print"]
        if first_print.get("material"):
            out["material"] = first_print["material"]
        if first_print.get("materials"):
            out["materials"] = list(first_print["materials"])
        if first_print.get("colors"):
            out["colors"] = list(first_print["colors"])
    brims = [float(p["print"].get("brim_mm") or 0.0) for p in group_parts]
    if any(b > 0.0 for b in brims):
        out["brim_mm"] = max(brims)
    if any(p["print"].get("supports") == "slicer" for p in group_parts):
        out["supports"] = "slicer"
    return out


def _compare(option, base, parts, base_parts, *, declared, record, review, expired,
             auto_joined=False, state=None):
    """Fill ``rejected`` and ``needs_decision`` of one alternative against Option 1."""
    rejected, decision = option["rejected"], option["needs_decision"]
    base_ids, ids = {p["index"] for p in base_parts}, {p["index"] for p in parts}
    kept = [p for p in base_parts if p["index"] in ids]
    removed = [p for p in base_parts if p["index"] not in ids]
    added = [p for p in parts if p["index"] not in base_ids]
    rejected += _dropped(kept, removed, added)
    # Plates are planned among the option's own parts, so a wait for a part it
    # does not print would otherwise vanish there.
    for part in parts:
        absent = sorted(set(part["print"].get("after") or []) - ids)
        if absent:
            rejected.append(f"{part['name']} must print after part "
                            f"{', '.join(map(str, absent))}, which this option does not print")
    for part in added:
        info = part["report"].info
        solids = max(int(info.get("shell_count") or 1), int(info.get("separate_bodies") or 1))
        if auto_joined and solids > 1:
            rejected.append(f"{part['name']} has a gap between the joined parts ({solids} "
                            "separate solids, not one solid)")
        elif int(info.get("shell_count") or 1) > 1:
            rejected.append(f"{part['name']} is {info['shell_count']} separate pieces, not one "
                            "printed part")
    if option["plates"] is None:
        rejected.append(option["plate_problem"])
    else:
        new = {p["index"] for p in added}
        rejected += [f"{row['name']} fits the bed only without its margin, brim, skirt or tower"
                     for plate in option["plates"] if plate["tight"]
                     for row in plate["parts"] if row["index"] in new]
    option["screws"], notes = _check_screws(parts, declared.get("screws") or [], expired)
    _shorter_walls(option["screws"], base["screws"])
    option["notes"] += notes
    decision += _screw_texts(option)
    option["vents"] = _check_vents(parts, declared.get("vents") or [], expired)
    decision += _vent_losses(option["vents"], base["vents"])
    option["load_paths"] = _check_load_paths(parts, declared.get("load_paths") or [], expired)
    decision += _load_losses(option["load_paths"], base["load_paths"])
    temperature = declared.get("working_temperature_c")
    option["heat"] = _check_heat(parts, temperature, state)
    decision += _heat_losses(option["heat"], base["heat"], temperature)
    if sum(p["faces"] for p in parts) > MAX_OPTION_FACES:
        rejected.append(f"its parts have over {MAX_OPTION_FACES} faces, too many to compare here")
        return
    # The same review the final files get, on this option's own files, roles
    # and placements.
    verdict = review([p["path"] for p in parts], dict(record, parts=[p["row"] for p in parts]))
    if verdict["blocked"]:
        rejected += verdict["failures"]
    with tempfile.TemporaryDirectory() as folder:
        found, option["clear_zones"] = _check_zones(parts, declared["keep_clear"], folder)
        rejected += [text for level, text in found if level != "note"]
        option["notes"] += [text for level, text in found if level == "note"]
    ours, theirs = option["assembled_mm"], base["assembled_mm"]
    if ours is None or theirs is None:
        decision.append("not every part has a declared place in the assembly, so it cannot be "
                        "compared in place")
    else:
        off = max(abs(a - b) for x, y in zip(ours, theirs, strict=True)
                  for a, b in zip(x, y, strict=True))
        if off > SAME_BOUNDS_MM:
            rejected.append(f"the assembled outline differs from Option 1 by {off:.1f} mm")
    if option["solid_volume_cm3"] is None or base["solid_volume_cm3"] is None \
            or option["solid_volume_cm3"] < MIN_VOLUME_RATIO * base["solid_volume_cm3"]:
        if auto_joined:
            rejected.append("it has clearly less material than Option 1, or its volume is unknown")
        else:
            decision.append("it has clearly less material than Option 1, or its volume is unknown")
    unmeasured = list(declared["requires"])
    if record.get("rack_units") or any(p["role"] == "rack_ear" for p in base_parts):
        unmeasured.append("rack load path")
    if unmeasured:
        decision.append("geometry cannot show that it keeps: " + ", ".join(unmeasured))
    if auto_joined and not rejected:
        decision.append(_AUTO_JOIN_DECISION)


def _count(number, noun):
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _option_line(option):
    if option.get("joined_names"):
        title = f"Option {option['number']} joins {' and '.join(option['joined_names'])}"
    else:
        title = f"Option {option['number']}" + (" (as designed)" if option["number"] == 1 else "")
    if "printed_parts" not in option:
        return f"{title}: not measured."
    plates = option["plates"]
    text = f"{title}: {_count(option['printed_parts'], 'printed part')} " + (
        f"on {_count(len(plates), 'plate')}" if plates
        else f"with no plate plan ({option['plate_problem']})")
    details = []
    if option["structural_parts"] != option["printed_parts"]:
        details.append(f"{option['structural_parts']} structural")
    details.append(_count(option["distinct_files"], "different file"))
    details.append(_count(option["slicer_objects"], "slicer object"))
    details.append("joints not declared" if option["joints"] is None
                   else _count(option["joints"], "declared joint"))
    if option["hardware"]:
        details.append(f"hardware: {option['hardware']}")
    if option["solid_volume_cm3"] is not None:
        details.append(f"{option['solid_volume_cm3']:g} cm3 solid volume")
    details.append(f"{option['steep_overhang_cm2']:g} cm2 of steep overhang")
    return f"{text}; " + ", ".join(details) + "."


def _plate_lines(option, parts, *, bed=None, support_mode="assumed", support_fallback=None,
                 filament_source=None, filament_material=None):
    by_index = {p["index"]: p for p in parts}
    out = []
    for number, plate in enumerate(option["plates"] or [], 1):
        declared = by_index[plate["parts"][0]["index"]]["print"]
        finish = ", ".join([*(declared.get("colors") or []),
                            *([declared["material"]] if declared.get("material") else [])])
        out.append(f"Plate {number}: " + ", ".join(p["name"] for p in plate["parts"])
                   + (f" ({finish})" if finish else "")
                   + (", with room for a prime tower" if plate["tower"] else "")
                   + (", fits only without its normal margin, brim, skirt or tower"
                      if plate["tight"] else "") + ".")
    if any(p["print"].get("after") for p in parts):
        out.append("The plates are listed in the declared print order; start them in that order.")
    supported = [p for p in parts if p["print"].get("supports") == "slicer"]
    if supported:
        measured_names = [p["name"] for p in supported if p.get("measured_hull") is not None]
        assumed_names = [p["name"] for p in supported if p.get("measured_hull") is None]
        if measured_names and support_mode == "measured":
            mat_note = ""
            if filament_source == "loaded" and filament_material:
                mat_note = f" using loaded {filament_material}"
            elif filament_source == "printer_default" and filament_material:
                mat_note = f" using printer default {filament_material}"
            out.append("Support and brim room was measured by slicing "
                       + ", ".join(measured_names) + f" alone{mat_note}.")
        if assumed_names:
            if support_fallback == "timeout":
                reason = " Support room is assumed because the time limit ran out; Option 1 is kept."
            elif support_fallback == "failed":
                reason = " Support room is assumed because the support slice failed; Option 1 is kept."
            else:
                reason = " Support room is assumed because 0, 5 and 15 mm give the same plates."
            out.append(f"Supports are counted as a fixed {SUPPORT_ALLOWANCE_MM:g} mm around "
                       + ", ".join(assumed_names) + ", not measured." + reason)
    if any(plate["tower"] for plate in option.get("plates") or []) and bed is not None:
        out.append(f"Prime tower room is assumed ({bed['tower']:g} mm configured square, "
                   "not measured: a single-part slice has no color changes).")
    if support_fallback is not None and not any(
            p["print"].get("supports") == "slicer" for p in parts if p["role"] != "reference"):
        if support_fallback == "timeout":
            out.append("Support room is assumed at 5 mm because the time limit ran out; "
                       "Option 1 is kept.")
        elif support_fallback == "failed":
            out.append("Support room is assumed at 5 mm because the support slice failed; "
                       "Option 1 is kept.")
    return out


def minimize(paths, record, *, cfg, review, clock=time.monotonic, state=None,
             measure_part=None, join_runner=None) -> dict:
    """Compare a multi-part design's options and return the one to hand over.

    ``paths`` and ``record`` are ``design.multipart_handoff``'s;
    ``record["design_options"]`` holds the declarations (absent when the
    design declared none). ``review(paths, record)`` is the assembly review.
    Returns ``paths`` and ``record`` for the chosen option only, with the
    declarations resolved off the record; ``lines`` in chat words; ``plan``,
    the JSON-ready record of every option with its measurements and reasons;
    and ``blocked``, True when the choice may not be handed over. The final
    review of the chosen files is still the caller's to run.
    """
    from .owned_worker import WorkerTimeout

    started = clock()
    declared = record.get("design_options") or {
        "options": [{"number": 1, "parts": [r["index"] for r in record["parts"]],
                     "joints": None, "hardware": None}],
        "use": None, "print": {}, "keep_clear": [], "requires": [], "may_join": []}
    clean = {k: v for k, v in record.items() if k != "design_options"}
    files = {row["index"]: (Path(path), row) for path, row in zip(paths, record["parts"], strict=True)}
    missing = {row["index"]: row for row in declared.get("missing") or []}
    bed, bed_problem = _bed(cfg)
    measured, unreadable = {}, {}
    for index, (path, row) in files.items():
        try:
            measured[index] = _measure(path, row, declared["print"])
        except Exception as exc:
            logger.info("design part %s could not be measured: %r", path.name, exc)
            unreadable[index] = f"{row['part']} could not be read as a mesh"

    def expired():
        return clock() - started > TIME_LIMIT_S

    results, late = [], False
    described = []  # (option_spec, result, parts) for options that were measured
    sensitive_parts = set()
    first = declared["options"][0]
    base_parts = [measured[i] for i in first["parts"] if i in measured]
    for option in declared["options"]:
        lost = [unreadable.get(i) or f"{(missing.get(i) or {}).get('name') or f'part {i}'} "
                "did not render" for i in option["parts"] if i not in measured]
        if lost or (results and "printed_parts" not in results[0]):
            results.append({"number": option["number"], "parts": option["parts"],
                            "rejected": lost or ["Option 1 could not be measured to compare with"],
                            "needs_decision": [], "notes": []})
            continue
        if results and clock() - started > TIME_LIMIT_S:
            late = True
            results.append({"number": option["number"], "parts": option["parts"],
                            "rejected": ["the time limit for comparing options ran out"],
                            "needs_decision": [], "notes": []})
            continue
        parts = [measured[i] for i in option["parts"]]
        result = _describe(option, parts, bed, bed_problem)
        results.append(result)
        described.append((option, result, parts))
        printed = [p for p in parts if p["role"] != "reference"]
        if _support_sensitive(printed, bed, result["plates"]):
            sensitive_parts.update(
                p["index"] for p in printed if p["print"].get("supports") == "slicer")

    support_mode = "assumed"
    support_fallback = None
    filament_source = None
    filament_material = None
    keep_option_1 = False
    if sensitive_parts:
        measure_fn = measure_part or _default_measure_part
        measured_hulls = {}
        for index in sorted(sensitive_parts):
            remaining = TIME_LIMIT_S - (clock() - started)
            if remaining <= 0:
                support_fallback = "timeout"
                late = True
                break
            try:
                outcome = measure_fn(measured[index], cfg=cfg, state=state, timeout=remaining)
            except (TimeoutError, WorkerTimeout):
                support_fallback = "timeout"
                late = True
                break
            except Exception as exc:
                logger.info("support room slice failed for %s: %r",
                            measured[index]["path"].name, exc)
                support_fallback = "failed"
                break
            raw_hull = outcome.get("hull") if isinstance(outcome, dict) else None
            valid_hull = None
            if isinstance(raw_hull, (list, tuple)) and len(raw_hull) >= 3:
                try:
                    pts = [(float(p[0]), float(p[1])) for p in raw_hull]
                    if all(math.isfinite(x) and math.isfinite(y) for x, y in pts):
                        valid_hull = pts
                except (TypeError, ValueError, IndexError):
                    valid_hull = None
            if valid_hull is None:
                logger.info("support room slice returned an invalid hull for %s",
                            measured[index]["path"].name)
                support_fallback = "failed"
                break
            if clock() - started > TIME_LIMIT_S:
                support_fallback = "timeout"
                late = True
                break
            measured_hulls[index] = valid_hull
            if filament_source is None:
                filament_source = outcome.get("filament_source")
                filament_material = outcome.get("filament_material")
        if support_fallback is None and len(measured_hulls) == len(sensitive_parts):
            for index, hull in measured_hulls.items():
                measured[index]["measured_hull"] = hull
            for _option, result, parts in described:
                if any(p["index"] in measured_hulls for p in parts if p["role"] != "reference"):
                    printed = [p for p in parts if p["role"] != "reference"]
                    result["plates"], result["plate_problem"] = plan_plates(printed, bed)
            support_mode = "measured"
        else:
            keep_option_1 = True

    for option, result, parts in described:
        if option is first:
            # The design's own hole may be missing too. That is said, and stops nothing.
            result["screws"], notes = _check_screws(parts, declared.get("screws") or [], expired)
            result["notes"] += notes
            result["vents"] = _check_vents(parts, declared.get("vents") or [], expired)
            result["load_paths"] = _check_load_paths(parts, declared.get("load_paths") or [], expired)
            result["heat"] = _check_heat(parts, declared.get("working_temperature_c"), state)
            zones = declared["keep_clear"]
            if zones and sum(p["faces"] for p in parts) > MAX_OPTION_FACES:
                result["notes"].append("the keep-clear zones were not checked: the parts have too "
                                       "many faces")
            elif zones:
                with tempfile.TemporaryDirectory() as folder:
                    found, result["clear_zones"] = _check_zones(parts, zones, folder)
                for level, text in found:
                    result["rejected" if level == "fail" else "notes"].append(text)
                judged = ([p for p in parts if p["role"] != "coupon"]
                          if any(zone.get("open") for zone in zones) else _structural(parts))
                loose = [p["name"] for p in judged if p["report"].transform is None]
                if loose:
                    result["notes"].append("the keep-clear zones were not checked against "
                                           + ", ".join(loose) + ", which has no declared place")
        elif clock() - started > TIME_LIMIT_S:
            # Measuring support room can use up the limit; an option that would no longer
            # be chosen is not compared either.
            late = True
            result["rejected"].append("the time limit for comparing options ran out")
        else:
            _compare(result, results[0], parts, base_parts, declared=declared, record=clean,
                     review=review, expired=expired, state=state)

    for group in declared.get("may_join") or []:
        num = len(results) + 1
        joined_names = [
            measured[i]["name"] if i in measured
            else (missing.get(i) or {}).get("name") or f"part {i}"
            for i in group
        ]
        lost = [unreadable.get(i) or f"{(missing.get(i) or {}).get('name') or f'part {i}'} "
                "did not render" for i in group if i not in measured]
        if lost or "printed_parts" not in results[0]:
            results.append({"number": num, "parts": list(first["parts"]), "auto_joined": True,
                            "joined_names": joined_names, "joined_parts": list(group),
                            "rejected": lost or ["Option 1 could not be measured to compare with"],
                            "needs_decision": [], "notes": []})
            continue
        group_parts = [measured[i] for i in group]
        kept = [measured[i] for i in first["parts"] if i not in group and i in measured]
        loose = [p["name"] for p in group_parts if p["report"].transform is None]
        if loose:
            results.append({"number": num, "parts": list(first["parts"]), "auto_joined": True,
                            "joined_names": joined_names, "joined_parts": list(group),
                            "rejected": [f"{', '.join(loose)} has no declared place in the "
                                         "assembly, so it cannot be joined"],
                            "needs_decision": [], "notes": []})
            continue
        syn_idx = max(files, default=0) + 1
        synth_print = _joined_print_settings(group_parts)
        synth_role = "rack_ear" if any(p["role"] == "rack_ear" for p in group_parts) else "structural"
        early_refusals = _dropped(kept, group_parts, [{"index": syn_idx, "role": synth_role,
                                                       "print": synth_print}])
        if early_refusals:
            results.append({"number": num, "parts": list(first["parts"]), "auto_joined": True,
                            "joined_names": joined_names, "joined_parts": list(group),
                            "rejected": early_refusals, "needs_decision": [], "notes": []})
            continue
        if sum(p["faces"] for p in [*kept, *group_parts]) > MAX_OPTION_FACES:
            results.append({"number": num, "parts": list(first["parts"]), "auto_joined": True,
                            "joined_names": joined_names, "joined_parts": list(group),
                            "rejected": [f"its parts have over {MAX_OPTION_FACES} faces, too many "
                                         "to join here"],
                            "needs_decision": [], "notes": []})
            continue
        remaining = TIME_LIMIT_S - (clock() - started)
        if remaining <= 0:
            late = True
            results.append({"number": num, "parts": list(first["parts"]), "auto_joined": True,
                            "joined_names": joined_names, "joined_parts": list(group),
                            "rejected": ["OpenSCAD did not run: the time limit for comparing "
                                         "options ran out"],
                            "needs_decision": [], "notes": []})
            continue
        out_stl = Path(paths[0]).parent / f"joined-option-{num}.stl"
        ok, err, origin = _join_parts(
            group_parts, out_stl, timeout_s=min(JOIN_TIMEOUT_S, remaining), runner=join_runner)
        if not ok:
            if "timeout" in err.casefold():
                late = True
            results.append({"number": num, "parts": list(first["parts"]), "auto_joined": True,
                            "joined_names": joined_names, "joined_parts": list(group),
                            "rejected": [f"OpenSCAD could not join {' and '.join(joined_names)}: "
                                         f"{err}"],
                            "needs_decision": [], "notes": []})
            continue
        joined_row = {
            "index": syn_idx,
            "part": " and ".join(joined_names),
            "file": out_stl.name,
            "role": synth_role,
            "assembly_transform": {
                "translate_mm": [round(float(v), 4) for v in origin],
                "rotate_deg": [0.0, 0.0, 0.0],
            },
        }
        try:
            joined_part = _measure(out_stl, joined_row, {syn_idx: synth_print})
        except Exception as exc:
            logger.info("joined option %s could not be measured: %r", num, exc)
            results.append({"number": num, "parts": list(first["parts"]), "auto_joined": True,
                            "joined_names": joined_names, "joined_parts": list(group),
                            "rejected": [f"the joined part {' and '.join(joined_names)} could not "
                                         "be read as a mesh"],
                            "needs_decision": [], "notes": []})
            continue
        measured[syn_idx] = joined_part
        files[syn_idx] = (out_stl, joined_row)
        opt_spec = {"number": num, "parts": sorted([*(p["index"] for p in kept), syn_idx]),
                    "joints": None, "hardware": None}
        opt_parts = [measured[i] for i in opt_spec["parts"]]
        result = _describe(opt_spec, opt_parts, bed, bed_problem)
        result["auto_joined"] = True
        result["joined_names"] = joined_names
        result["joined_parts"] = list(group)
        _compare(result, results[0], opt_parts, base_parts, declared=declared, record=clean,
                 review=review, expired=expired, auto_joined=True, state=state)
        if not result["rejected"] and not _screw_texts(result):
            hole_note = _leftover_holes_note(
                joined_part, results[0], group_parts, declared["keep_clear"])
            if hole_note:
                result["notes"].append(hole_note)
        results.append(result)
    late = late or clock() - started > TIME_LIMIT_S

    def jobs(result):
        return (len(result["plates"]) if result.get("plates") else math.inf,
                result.get("printed_parts", math.inf))

    chosen = results[0]
    if declared["use"]:
        chosen = results[declared["use"] - 1]
        why = f"Option {chosen['number']} is used because you chose it."
    elif len(results) == 1:
        why = ""
    else:
        for result in results[1:]:
            if not late and not keep_option_1 and not result.get("auto_joined") \
                    and not result["rejected"] \
                    and not result["needs_decision"] and jobs(result) < jobs(chosen):
                chosen = result
        why = (f"Option {chosen['number']} is used: it needs the fewest print jobs, then the "
               "fewest printed parts, of the options that passed."
               if chosen is not results[0] else "Option 1 is kept, as designed.")
    blocked = bool(chosen["rejected"]) and "printed_parts" in chosen
    # A chosen alternative that could not be measured is refused here. An
    # unreadable Option 1 goes on to the review, which names the bad file.
    blocked = blocked or (chosen is not results[0] and bool(chosen["rejected"]))

    opening = ("Part and plate plan. Provisional: intake and the slicer decide the final plates."
               if support_mode == "measured"
               else "Part and plate plan. Provisional: nothing is sliced yet, and intake and the "
                    "slicer decide the final plates.")
    lines = [opening]
    for result in results:
        lines.append(_option_line(result))
        holes = _screw_texts(result)
        if result["rejected"]:
            more = len(result["rejected"]) - 3
            lines.append(("Problem: " if result is chosen else "Not used: ")
                         + "; ".join(result["rejected"][:3])
                         + (f"; and {more} more" if more > 0 else "") + ".")
        elif result.get("auto_joined") and result is not chosen:
            extra = [d for d in result["needs_decision"]
                     if d != _AUTO_JOIN_DECISION and d not in holes]
            detail = (" Not shown by these checks: " + "; ".join(extra) + "." if extra else "")
            lines.append(f"Not checked: strength, heat, airflow, fastener fit, snaps.{detail} "
                         f'Say "use option {result["number"]}" to choose it.')
        elif result["needs_decision"] and result is not chosen:
            lines.append("Not used on its own: " + "; ".join(result["needs_decision"])
                         + f". It is yours to choose: say \"use option {result['number']}\" on the "
                           "design before Slice it.")
            holes = []  # just said
        elif [d for d in result["needs_decision"] if d not in holes]:
            lines.append("Not shown by these checks: " + "; ".join(
                d for d in result["needs_decision"] if d not in holes) + ".")
        elif result is not chosen and result is not results[0]:
            lines.append("Not used: it does not need fewer plates or parts, or the time limit ran "
                         "out.")
        if holes:
            lines.append("Screw holes: " + "; ".join(holes) + ".")
        lines += [text for text in (_vent_line(result, results[0]), _load_line(result, results[0]))
                  if text]
        lines += [f"Note: {note}." for note in result["notes"]]
    if why:
        lines.append(why)
    ids = [i for i in chosen["parts"] if i in files]
    # A part that could not be read as a mesh has no measurement; the review names it.
    chosen_parts = [measured[i] for i in ids if i in measured]
    if chosen.get("plates"):
        lines += _plate_lines(
            chosen, chosen_parts, bed=bed, support_mode=support_mode,
            support_fallback=support_fallback, filament_source=filament_source,
            filament_material=filament_material)
        if bed["skirt"]:
            lines.append(f"Room is kept for the {bed['skirt']:g} mm skirt in the printer's slicer "
                         "profile.")
        elif bed["skirt_problem"]:
            lines.append(f"No room is kept for a skirt: {bed['skirt_problem']}.")
    if chosen.get("clear_zones"):
        lines.append("Shown clear of every placed part: " + "; ".join(chosen["clear_zones"]) + ".")
    kept = [row["name"] for row in chosen.get("screws") or [] if row["state"] == "kept"]
    if kept:
        lines.append("Declared screw holes found open, with a wall around them and a straight way "
                     "in: " + "; ".join(kept) + ". Room for the screw head and a tool is not checked.")
    lines += _heat_lines(chosen.get("heat") or [], declared.get("working_temperature_c"))
    if declared["requires"]:
        lines.append("Declared to be kept, not measured here: " + ", ".join(declared["requires"])
                     + ".")
    lines.append(NOT_MEASURED)
    has_slicer_supports = any(
        p["print"].get("supports") == "slicer" for p in chosen_parts if p["role"] != "reference")
    return {"paths": [files[i][0] for i in ids],
            "all_paths": [path for path, _row in files.values()],
            "record": dict(clean, parts=[files[i][1] for i in ids]),
            "lines": lines, "blocked": blocked,
            "plan": {"schema": "design_part_plan_v1", "provisional": True,
                     "chosen": chosen["number"], "chosen_by": "user" if declared["use"] else "pass",
                     "blocked": blocked, "time_limit_reached": late,
                     "bed_mm": list(bed["xy"]) if bed else None,
                     "footprints": {
                         "skirt_mm": bed["skirt"] if bed and not bed["skirt_problem"] else None,
                         "support_allowance_mm": SUPPORT_ALLOWANCE_MM,
                         "supports": ("measured" if support_mode == "measured"
                                      else "assumed" if has_slicer_supports
                                      else "none"),
                         "support_fallback": support_fallback,
                         "filament_source": filament_source if support_mode == "measured" else None,
                         "filament_material": (filament_material
                                               if support_mode == "measured" else None),
                         "prime_tower": "assumed",
                         "prime_tower_mm": bed["tower"] if bed else None,
                         "part_hulls": ({measured[i]["path"].name: measured[i]["measured_hull"]
                                         for i in sorted(measured)
                                         if measured[i].get("measured_hull")}
                                        if support_mode == "measured" else {}),
                         "sliced": support_mode == "measured"},
                     "print_together": [[files[p][0].name for p in grp if p in files]
                                        for grp in declared.get("print_together") or []],
                     # The chosen option's plates by file name, which is how the review
                     # knows its parts; the plates above name parts as the design does.
                     "chosen_plate_files": [[files[p["index"]][0].name for p in plate["parts"]
                                             if p["index"] in files]
                                            for plate in chosen.get("plates") or []],
                     "keep_clear": declared["keep_clear"], "requires": declared["requires"],
                     "may_join": declared.get("may_join") or [],
                     "screws": declared.get("screws") or [],
                     "vents": declared.get("vents") or [],
                     "working_temperature_c": declared.get("working_temperature_c"),
                     "load_paths": declared.get("load_paths") or [],
                     "options": results}}


# ---------------------------------------------------------------- pictures

def assembled_previews(plan, paths, folder, stem, *, clock=time.monotonic):
    """Draw each option of a finished comparison assembled: (chat lines, picture paths).

    ``plan`` is ``minimize``'s and ``paths`` the part files it was given. Each
    picture is ``<stem>-option-N.png`` in ``folder``; the option's entry in
    ``plan`` gets its name as ``assembled_preview``, or None and
    ``assembled_preview_problem``. An option is drawn only when every part
    but test coupons has a declared place, so a picture never leaves a part
    out unsaid. The pictures decide nothing, and one that cannot be drawn is
    said and never stops the design.
    """
    from . import assembly_preview
    deadline = clock() + PREVIEW_LIMIT_S
    files, lines, made = {Path(p).name: Path(p) for p in paths}, [], []
    for option in plan["options"]:
        number = option["number"]
        target = Path(folder) / f"{stem}-option-{number}.png"
        problem = ""
        parts = [p for p in option.get("measured") or [] if p["role"] != "coupon"]
        loose = [p["name"] for p in parts if not p["assembly_transform"]]
        try:
            target.unlink(missing_ok=True)  # one from an earlier Slice it of this turn
            if not parts:
                problem = "it was not measured"
            elif loose:
                problem = ", ".join(loose) + (" has" if len(loose) == 1 else " have") \
                    + " no declared place in the assembly"
            elif sum(p["faces"] for p in parts) > MAX_OPTION_FACES:
                problem = f"its parts have over {MAX_OPTION_FACES} faces"
            else:
                target.write_bytes(assembly_preview.render(
                    [(p["name"], files[p["file"]], p["assembly_transform"],
                      p["role"] == "reference") for p in parts],
                    title=f"Option {number} assembled", expired=lambda: clock() > deadline))
                made.append(target)
        except assembly_preview.TooMuchWork as exc:
            problem = str(exc)
        except Exception as exc:
            logger.warning("option %s could not be drawn assembled: %r", number, exc)
            problem = "the picture could not be drawn"
        option["assembled_preview"] = None if problem else target.name
        if problem:
            option["assembled_preview_problem"] = problem
            lines.append(f"No assembled picture of option {number}: {problem}.")
    if made:
        lines.append("The attached pictures show each option assembled, placed as the design "
                     "declares. They are not a check of fit." if len(made) > 1 else
                     "The attached picture shows the design assembled, placed as it declares. It is "
                     "not a check of fit." if len(plan["options"]) == 1 else
                     "The attached picture shows one option assembled, placed as the design "
                     "declares. It is not a check of fit.")
    return lines, made


__all__ = ["MAX_OPTIONS", "NOT_MEASURED", "assembled_previews", "choose_option", "minimize",
           "plan_plates", "read_options"]
