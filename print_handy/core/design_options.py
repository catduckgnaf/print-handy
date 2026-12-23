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
  with the target printer's margins, spacing and bed exclusions, plus the
  brim and prime tower the design declares. No slicer has run, so a plate
  plan is always *provisional*: intake and the slicer decide the real plates.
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
import logging
import math
import re
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_OPTIONS = 4
MAX_KEEP_CLEAR = 24
MAX_REQUIREMENTS = 12
MAX_OPTION_FACES = 60_000   # per option, for the exact in-place geometry checks
TIME_LIMIT_S = 30.0
SAME_BOUNDS_MM = 1.0        # an option's assembled size may differ from Option 1's by this
MIN_VOLUME_RATIO = 0.9      # less solid material than this needs the person's decision
# Slicer-made supports can reach outside a part's outline. This is a fixed
# allowance for that, not a measurement; the plan stays provisional.
SUPPORT_ALLOWANCE_MM = 5.0
STEEP_OVERHANG_DEG = 45.0
# Joining attempts per option, and the packer's search nodes per attempt. A plan
# that runs out of attempts opens a new plate instead: more plates, never a wrong one.
MAX_JOIN_TRIES = 80
PACK_NODES = 1500
SUPPORT_KINDS = ("none", "slicer", "designed")

NOT_MEASURED = ("Not measured for any option: strength, heat or creep, fastener fit, airflow "
                "and slicer clearance.")


# ---------------------------------------------------------------- declarations

_OPTION = re.compile(r"^[ \t]*//[ \t]*option[ \t]+(\d+)[ \t]*:[ \t]*(.*?)[ \t]*$", re.I | re.M)
_OPTION_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*options?\b(?=[^\r\n]*\d)(?:[ \t]*\d+[ \t]*:|[^\r\n]*\bparts?\b)[^\r\n]*$",
    re.I | re.M)
_USE = re.compile(r"^[ \t]*//[ \t]*use[ \t]+option[ \t]*:[ \t]*(\d+)[ \t]*$", re.I | re.M)
_USE_ATTEMPT = re.compile(r"^[ \t]*//[ \t]*use[ \t]+option\b[^\r\n]*$", re.I | re.M)
_PRINT = re.compile(r"^[ \t]*//[ \t]*print[ \t]+(\d+)[ \t]*:[ \t]*(.*?)[ \t]*$", re.I | re.M)
_PRINT_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*print\b(?:[ \t]*\d+[ \t]*:|[^\r\n]*\b(?:colou?rs?|materials?|supports?|brim|after)"
    r"[ \t]*[=:])[^\r\n]*$", re.I | re.M)
_ZONE = re.compile(r"^[ \t]*//[ \t]*keep[ \t-]+clear[ \t]+([^:\[\r\n]{1,60}?)[ \t]*:[ \t]*"
                   r"(\[[^\]\r\n]*\])[ \t]*to[ \t]*(\[[^\]\r\n]*\])[ \t]*$", re.I | re.M)
_ZONE_ATTEMPT = re.compile(
    r"^[ \t]*//[ \t]*keep[ \t-]+clear\b(?:[^\r\n]*\[|[^\r\n]*:[^\r\n]*\d)[^\r\n]*$", re.I | re.M)
_REQUIRES = re.compile(r"^[ \t]*//[ \t]*requires?\b[ \t]*:?[ \t]*(.*?)[ \t]*$", re.I | re.M)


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


def _corner(text, where):
    values = [v for v in re.split(r"[\s,]+", text.strip("[] \t")) if v]
    try:
        numbers = [float(v) for v in values]
    except ValueError:
        numbers = []
    if len(numbers) != 3 or not all(math.isfinite(v) for v in numbers):
        raise ValueError(f"{where} needs two corners like [0, 0, 0] to [10, 10, 10]")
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
        fields = _fields(body, where, ("color", "material", "supports", "brim", "after"))
        row = {}
        if "color" in fields:
            row["colors"] = _words(fields["color"])
            if not row["colors"]:
                raise ValueError(f"{where} sets color= to nothing")
        if "material" in fields:
            row["material"] = " ".join(fields["material"].split())[:40]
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
        out[index] = row
    return out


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
    "hi"}], "requires": [text]}``. Without ``// Option N:`` lines there is one
    option holding every part. Raises ValueError in words the model can act on;
    a line that is meant as a declaration is refused, never skipped.
    """
    text, count = str(source or ""), len(names)
    everything = list(range(1, count + 1))
    out = {"options": [{"number": 1, "parts": everything, "joints": None, "hardware": None}],
           "use": None, "print": {}, "keep_clear": [], "requires": []}
    if not names:
        return out
    _strict(_OPTION_ATTEMPT, _OPTION, text,
            "// Option N: parts=[1, 2]; joints=2; hardware=4 M4 screws")
    _strict(_USE_ATTEMPT, _USE, text, "// Use option: N")
    _strict(_PRINT_ATTEMPT, _PRINT, text,
            "// Print N: color=black; material=PETG; supports=none; brim=5; after=[1]")
    _strict(_ZONE_ATTEMPT, _ZONE, text, "// Keep clear <name>: [x0, y0, z0] to [x1, y1, z1]")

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
    uses = _USE.findall(text)
    if uses:
        if len(uses) > 1 or not 1 <= int(uses[0]) <= len(out["options"]):
            raise ValueError("the '// Use option:' line must appear once and name one of the "
                             f"{len(out['options'])} options")
        out["use"] = int(uses[0])
    out["print"] = _read_print(text, count)
    _levels(everything, out["print"])
    first = set(out["options"][0]["parts"])
    for index in sorted(first):
        outside = set((out["print"].get(index) or {}).get("after") or []) - first
        if outside:
            raise ValueError(f"part {index} waits for part {min(outside)}, which Option 1 does "
                             "not print")
    for name, low, high in _ZONE.findall(text):
        name, where = " ".join(name.split()), f"the '// Keep clear {name.strip()}:' line"
        lo, hi = _corner(low, where), _corner(high, where)
        if any(b - a < 0.1 for a, b in zip(lo, hi, strict=True)):
            raise ValueError(f"{where} must run from its low corner to its high corner, at least "
                             "0.1 mm in each direction")
        if name.casefold() in {z["name"].casefold() for z in out["keep_clear"]}:
            raise ValueError(f"{where} appears twice; give every zone its own name")
        out["keep_clear"].append({"name": name, "lo": lo, "hi": hi})
    if len(out["keep_clear"]) > MAX_KEEP_CLEAR:
        raise ValueError(f"at most {MAX_KEEP_CLEAR} '// Keep clear' zones are checked")
    for line in _REQUIRES.findall(text):
        for item in _words(line):
            if item.casefold() not in {r.casefold() for r in out["requires"]}:
                out["requires"].append(item)
    if len(out["requires"]) > MAX_REQUIREMENTS:
        raise ValueError(f"at most {MAX_REQUIREMENTS} '// Requires:' items are kept; combine some")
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
    if len(declared["options"]) < 2 or (wanted and not 1 <= wanted <= len(declared["options"])):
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
    single = float(layout.get("single_copy_edge_mm", orca_adapter.SINGLE_COPY_EDGE_MM))
    return {"xy": (volume[0], volume[1]), "z": volume[2] or math.inf, "exclusions": exclusions,
            "single_edge": single,
            "edge": max(single, float(layout.get("merge_edge_margin_mm",
                                                 plate_merge.EDGE_MARGIN_MM))),
            "spacing": float(layout.get("merge_spacing_mm", plate_merge.SPACING_MM)),
            "tower": float(tower.get("size_mm", plate_merge.TOWER_MM)),
            "tower_gap": float(tower.get("part_clearance_mm", plate_merge.TOWER_CLEARANCE_MM)),
            }, ""


def _extra_mm(part):
    """What prints outside the part's own outline: declared brim, support allowance."""
    return (float(part["print"].get("brim_mm") or 0.0)
            + (SUPPORT_ALLOWANCE_MM if part["print"].get("supports") == "slicer" else 0.0))


def _yaws(part):
    from .split_fit import lay_flat_yaw
    laid = lay_flat_yaw(part["hull"])
    extra = [laid[0], laid[0] + 90.0] if laid and laid[0] >= 0.01 else []
    return [0.0, 90.0, *extra]


def _place(members, bed, *, edge, bare=False):
    """{part index: corner} for ``[(part, yaw)]`` on one bed, or None.

    ``bare`` asks only whether the outlines fit the bed clear of exclusions,
    with no margin, brim or tower.
    """
    from .plate_merge import _polygon_area, pack_polygon
    from .split_fit import _rotate_hull_xy
    hulls = {part["index"]: _rotate_hull_xy(part["hull"], yaw) for part, yaw in members}
    feature = 0.0 if bare else max(_extra_mm(part) for part, _yaw in members)
    if not bare and any(len(part["print"].get("colors") or ()) > 1 for part, _yaw in members):
        grown = max(0.0, bed["tower_gap"] - bed["spacing"] - 2 * feature)
        side = bed["tower"] + 2 * grown
        hulls["tower"] = [(0.0, 0.0), (side, 0.0), (side, side), (0.0, side)]
    if sum(_polygon_area(h) for h in hulls.values()) > bed["xy"][0] * bed["xy"][1]:
        return None
    return pack_polygon(hulls, bed["xy"], spacing=bed["spacing"], edge=edge,
                        exclusions=bed["exclusions"], feature=feature, max_nodes=PACK_NODES)


def _plate_key(part):
    """Parts share a plate only with the same declared material and colors."""
    declared = part["print"]
    return (str(declared.get("material") or "").casefold(),
            tuple(sorted(c.casefold() for c in declared.get("colors") or ())))


def plan_plates(parts, bed):
    """(plates, problem): the fewest plates a bounded first-fit search finds.

    Largest outline first, each part joins the first plate it fits in one of
    its flat turns. A part printed after another is never on the same or an
    earlier plate, and parts of different declared material or color never
    share one. A part that fits the bed only without its margin, brim or
    tower gets its own plate marked ``tight``. ``problem`` names a part that
    fits no plate.
    """
    from .plate_merge import _polygon_area
    levels = _levels([p["index"] for p in parts], {p["index"]: p["print"] for p in parts})
    plates, tries = [], 0
    for part in sorted(parts, key=lambda p: (levels[p["index"]], _plate_key(p),
                                             -_polygon_area(p["hull"]), p["index"])):
        if part["dims"][2] > bed["z"]:
            return None, f"{part['name']} is {part['dims'][2]:g} mm tall, over the build height"
        group = (levels[part["index"]], _plate_key(part))
        for plate in plates:
            if plate["group"] != group or plate["tight"]:
                continue
            corners = None
            for yaw in _yaws(part):
                if tries >= MAX_JOIN_TRIES:
                    break
                tries += 1
                members = [*plate["members"], (part, yaw)]
                corners = _place(members, bed, edge=bed["edge"])
                if corners is not None:
                    plate["members"], plate["corners"] = members, corners
                    break
            if corners is not None:
                break
        else:
            solo = None
            for tight, yaw in [(t, y) for t in (False, True) for y in _yaws(part)]:
                corners = _place([(part, yaw)], bed, bare=tight,
                                 edge=0.0 if tight else bed["single_edge"])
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


def _zone_problems(parts, zones, folder):
    """[(level, text)] for declared keep-clear zones that a placed part enters."""
    from . import assembly_check
    from .geometry_layout import write_binary_stl
    out = []
    for number, zone in enumerate(zones, 1):
        (x0, y0, z0), (x1, y1, z1) = zone["lo"], zone["hi"]
        v = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
             (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
        faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
                 (2, 3, 7), (2, 7, 6), (1, 2, 6), (1, 6, 5), (3, 0, 4), (3, 4, 7)]
        box = assembly_check.describe_part(
            write_binary_stl([[v[a], v[b], v[c]] for a, b, c in faces],
                             Path(folder) / f"zone-{number}.stl"),
            declaration={"role": "reference", "assembly_transform": {"translate_mm": [0, 0, 0]}})
        for part in _structural(parts):
            if part["report"].transform is None:
                continue
            for finding in assembly_check.check_assembly_collision(part["report"], box):
                if finding.level == "fail":
                    out.append(("fail", f"{part['name']} blocks the keep-clear zone "
                                        f"'{zone['name']}'"))
                elif finding.level == "warn":
                    out.append(("warn", f"{part['name']} touches the keep-clear zone "
                                        f"'{zone['name']}' too closely to tell"))
    return out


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
            "measured": [{"index": p["index"], "name": p["name"], "role": p["role"],
                          "file": p["path"].name, "sha256": p["sha256"],
                          "dimensions_mm": list(p["dims"]), "volume_mm3": p["volume"],
                          "steep_overhang_mm2": round(p["overhang"], 2),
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


def _compare(option, base, parts, base_parts, *, declared, record, review):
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
        if int(info.get("shell_count") or 1) > 1:
            rejected.append(f"{part['name']} is {info['shell_count']} separate pieces, not one "
                            "printed part")
    if option["plates"] is None:
        rejected.append(option["plate_problem"])
    else:
        new = {p["index"] for p in added}
        rejected += [f"{row['name']} fits the bed only without its margin, brim or tower"
                     for plate in option["plates"] if plate["tight"]
                     for row in plate["parts"] if row["index"] in new]
    if sum(p["faces"] for p in parts) > MAX_OPTION_FACES:
        rejected.append(f"its parts have over {MAX_OPTION_FACES} faces, too many to compare here")
        return
    # The same review the final files get, on this option's own files, roles
    # and placements.
    verdict = review([p["path"] for p in parts], dict(record, parts=[p["row"] for p in parts]))
    if verdict["blocked"]:
        rejected += verdict["failures"]
    with tempfile.TemporaryDirectory() as folder:
        rejected += [text for _level, text in _zone_problems(parts, declared["keep_clear"], folder)]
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
        decision.append("it has clearly less material than Option 1, or its volume is unknown")
    unmeasured = list(declared["requires"])
    if record.get("rack_units") or any(p["role"] == "rack_ear" for p in base_parts):
        unmeasured.append("rack load path")
    if unmeasured:
        decision.append("geometry cannot show that it keeps: " + ", ".join(unmeasured))


def _count(number, noun):
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _option_line(option):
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


def _plate_lines(option, parts):
    by_index = {p["index"]: p for p in parts}
    out = []
    for number, plate in enumerate(option["plates"] or [], 1):
        declared = by_index[plate["parts"][0]["index"]]["print"]
        finish = ", ".join([*(declared.get("colors") or []),
                            *([declared["material"]] if declared.get("material") else [])])
        out.append(f"Plate {number}: " + ", ".join(p["name"] for p in plate["parts"])
                   + (f" ({finish})" if finish else "")
                   + (", with room for a prime tower" if plate["tower"] else "")
                   + (", fits only without its normal margin, brim or tower" if plate["tight"]
                      else "") + ".")
    if any(p["print"].get("after") for p in parts):
        out.append("The plates are listed in the declared print order; start them in that order.")
    return out


def minimize(paths, record, *, cfg, review, clock=time.monotonic) -> dict:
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
    started = clock()
    declared = record.get("design_options") or {
        "options": [{"number": 1, "parts": [r["index"] for r in record["parts"]],
                     "joints": None, "hardware": None}],
        "use": None, "print": {}, "keep_clear": [], "requires": []}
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

    results, late = [], False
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
        if option is first:
            zones = declared["keep_clear"]
            if zones and sum(p["faces"] for p in parts) > MAX_OPTION_FACES:
                result["notes"].append("the keep-clear zones were not checked: the parts have too "
                                       "many faces")
            elif zones:
                with tempfile.TemporaryDirectory() as folder:
                    for level, text in _zone_problems(parts, zones, folder):
                        result["rejected" if level == "fail" else "notes"].append(text)
                loose = [p["name"] for p in _structural(parts) if p["report"].transform is None]
                if loose:
                    result["notes"].append("the keep-clear zones were not checked against "
                                           + ", ".join(loose) + ", which has no declared place")
        else:
            _compare(result, results[0], parts, base_parts, declared=declared, record=clean,
                     review=review)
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
            if not late and not result["rejected"] and not result["needs_decision"] \
                    and jobs(result) < jobs(chosen):
                chosen = result
        why = (f"Option {chosen['number']} is used: it needs the fewest print jobs, then the "
               "fewest printed parts, of the options that passed."
               if chosen is not results[0] else "Option 1 is kept, as designed.")
    blocked = bool(chosen["rejected"]) and "printed_parts" in chosen
    # A chosen alternative that could not be measured is refused here. An
    # unreadable Option 1 goes on to the review, which names the bad file.
    blocked = blocked or (chosen is not results[0] and bool(chosen["rejected"]))

    lines = ["Part and plate plan. Provisional: nothing is sliced yet, and intake and the slicer "
             "decide the final plates."]
    for result in results:
        lines.append(_option_line(result))
        if result["rejected"]:
            more = len(result["rejected"]) - 3
            lines.append(("Problem: " if result is chosen else "Not used: ")
                         + "; ".join(result["rejected"][:3])
                         + (f"; and {more} more" if more > 0 else "") + ".")
        elif result["needs_decision"] and result is not chosen:
            lines.append("Not used on its own: " + "; ".join(result["needs_decision"])
                         + f". It is yours to choose: say \"use option {result['number']}\" on the "
                           "design before Slice it.")
        elif result["needs_decision"]:
            lines.append("Not shown by these checks: " + "; ".join(result["needs_decision"]) + ".")
        elif result is not chosen and result is not results[0]:
            lines.append("Not used: it does not need fewer plates or parts, or the time limit ran "
                         "out.")
        lines += [f"Note: {note}." for note in result["notes"]]
    if why:
        lines.append(why)
    ids = [i for i in chosen["parts"] if i in files]
    if chosen.get("plates"):
        lines += _plate_lines(chosen, [measured[i] for i in ids])
    if declared["requires"]:
        lines.append("Declared to be kept, not measured here: " + ", ".join(declared["requires"])
                     + ".")
    lines.append(NOT_MEASURED)
    return {"paths": [files[i][0] for i in ids],
            "record": dict(clean, parts=[files[i][1] for i in ids]),
            "lines": lines, "blocked": blocked,
            "plan": {"schema": "design_part_plan_v1", "provisional": True,
                     "chosen": chosen["number"], "chosen_by": "user" if declared["use"] else "pass",
                     "blocked": blocked, "time_limit_reached": late,
                     "bed_mm": list(bed["xy"]) if bed else None,
                     "keep_clear": declared["keep_clear"], "requires": declared["requires"],
                     "options": results}}


__all__ = ["MAX_OPTIONS", "NOT_MEASURED", "choose_option", "minimize", "plan_plates",
           "read_options"]
