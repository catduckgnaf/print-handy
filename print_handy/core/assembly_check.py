"""Deterministic engineering checks for multi-part design projects (#998).

The multi-part design feature must never take a model's word that a part
fits, is watertight or mates with another: these checks measure the
exported geometry itself and judge it against stated standards and the
real printer. They are offline, stdlib + the repo's own STL reader, and
make no claim beyond what they measure — a passing review says nothing
about load capacity, creep, heat or print success.

What is checked (each finding carries the measured evidence):

* **Per part** — readable, non-empty, watertight, manifold, consistent
  winding, one shell, positive volume; measured extents. A file that is
  missing or is not an STL fails as ``unreadable_stl`` and the other
  parts are still measured. A file whose bodies cannot touch each other is
  not one printed part and fails; coordinates too large for the file to
  resolve the contact distance fail, because nothing measured from them
  can be trusted; a mesh turned inside out is a warning.
* **Bed fit** — the part's footprint on the actual bed in either flat
  orientation (90° about Z allowed), the height against the build height,
  and the edge margin. A margin under ``min_margin_mm`` is a warning, not
  a pass: a 3 mm edge is unproven until a real slice shows skirts, brims,
  purge and exclusion zones fit.
* **Rack ears** — a 19-inch rack unit's *pitch* (44.45 mm per U) is not
  the height a panel may occupy: EIA-310 panels are 1/32 in (0.794 mm)
  shorter per installation, so a 2U ear may be at most 88.106 mm, not
  88.9 mm. An ear above the panel clearance fails even though it is
  below the pitch. A part with a declared placement is measured as
  installed (its height along the assembly's Z), otherwise as exported.
* **Mirrored pairs** — left/right parts must agree in extents and volume,
  and their volume must be distributed as mirror images. The same part
  exported twice under both names fails; a pair that is neither is a
  warning. Individual holes and mating faces are not compared.
* **Project shape** — a "two or more pieces" request is not satisfied by
  one part, coupons, or a reference model: at least two distinct
  structural printable parts must exist, and reference geometry named as
  not-for-printing is never counted or offered as printable.
* **Declared roles** (#1017) — a part may *declare* its role on its
  project manifest (``project_v1``) instead of having it inferred from
  the file name: a declared role wins, is reported as ``declared``, and a
  part declared a ``rack_ear`` earns the panel-clearance check by
  declaration rather than by the height heuristic that undeclared parts
  still get. A declared ear with no rack size to check against is a
  warning, never a silent pass.
* **Assembly transforms and collisions** (#1017) — when parts declare an
  ``assembly_transform`` placement (again on the manifest), placed parts
  are checked against each other: disjoint placed bounds prove no
  collision; overlapping bounds get an exact interpenetration test (a
  vertex strictly inside the other solid, an edge piercing a face with
  its interior inside the other solid, a face patch lying in the other
  solid's volume, or coplanar faces overlapping in area with both
  solids on the same side of the shared plane — flush contact is *not*
  a collision). An overlap no deeper than the contact epsilon cannot be
  told from contact and is reported as unchecked, never as clearance.
  Parts without a declared placement are named as unchecked;
  a review where nothing is placed still states transforms and
  collisions as not checked. The pairwise work of one review is limited
  (``MAX_PAIR_TRIANGLES``, ``MAX_PAIR_WORK``); a pair past the limit is
  unchecked, never clear.

Not covered here (stated, not implied): every review carries one
``not_checked`` finding per aspect of ``NOT_CHECKED``, which names what no
check in this module measures. Nothing a manifest says removes one. The
openings and footprints a design declares are judged by
``core.design_options`` before this review.
"""
from __future__ import annotations

import itertools
import logging
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

RACK_UNIT_MM = 44.45
EIA_PANEL_ALLOWANCE_MM = 0.79375  # 1/32 inch per panel (EIA-310)
RACK_FLANGE_WIDTH_MM = 482.6
DEFAULT_MIN_MARGIN_MM = 5.0
MIRROR_TOLERANCE_MM = 0.05
MIRROR_VOLUME_TOLERANCE = 0.001  # relative
NOT_FOR_PRINTING_MARKERS = ("NOT_FOR_PRINTING", "REFERENCE_", "_REFERENCE")
COUPON_MARKERS = ("_TEST_", "TEST_", "COUPON")
CONTACT_EPS_MM = 0.01  # within this of a surface is contact, not penetration
MIRROR_SHAPE_TOLERANCE = 1e-5  # on volume moments scaled by volume and size
# From here on, neighboring binary STL (float32) coordinates are further
# apart than CONTACT_EPS_MM: 2**17 mm.
MAX_COORDINATE_MM = 131072.0
# Limits on one review. They bound time and memory on a huge or hostile
# file and are far above what a designed part needs. Work is counted, not
# timed, so the same files always get the same verdict.
MAX_PART_BYTES = 200 * 1024 * 1024
MAX_PAIR_TRIANGLES = 100_000  # per part, for the pairwise tests
MAX_PAIR_WORK = 10_000_000  # triangles looked at, over all pairs of a review
MAX_SHELLS_COMPARED = 1000

# What no check here measures. Stated with every review.
NOT_CHECKED = {
    "strength": "strength (load, thin walls, layer-direction strength, and undeclared snap fits "
                "or cantilevers)",
    "heat_creep": "softening or creep of the plastic under heat and long-term load",
    "slicer_clearance": "skirt loops, slicer toolpaths, and any undeclared brim, purge tower "
                        "or bed exclusion zones",
    "plate_packing": "final slicer plate packing (provisional plate counts come from part "
                     "outlines only)",
    "print_orientation": "real slicer supports and hole tolerances (orientation warnings check "
                         "geometry only)",
    "openings": "whether holes, nut recesses, ports and air intakes stay open, apart from any "
                "keep-clear zone the part plan shows clear (undeclared openings covered by a "
                "neighbor are only warned)",
    "joints": "whether touching parts are joined, and how tight fits are",
    "materials": "colors, materials and purge",
}

SNAP_STRAIN_FORMULA = "1.5 * thickness * deflection / length^2"
SNAP_STRAIN_LIMITS = {
    "PLA": (0.015, "FDM-derated cantilever limit for rigid PLA (1.5%, Covestro/BASF snap-fit formula)"),
    "PETG": (0.025, "FDM-derated cantilever limit for PETG (2.5%, Covestro/BASF snap-fit formula)"),
    "ABS": (0.015, "Covestro Snap-Fit Joints for Plastics ABS baseline, FDM-derated (1.5%)"),
    "ASA": (0.015, "Covestro Snap-Fit Joints for Plastics ABS/ASA baseline, FDM-derated (1.5%)"),
    "PC": (0.020, "Covestro Snap-Fit Joints for Plastics polycarbonate baseline, FDM-derated (2.0%)"),
    "PA": (0.025, "BASF Snap-Fit Design Manual polyamide baseline, FDM-derated (2.5%)"),
    "TPU": (0.050, "FDM flexible elastomer cantilever limit for TPU (5.0%, Covestro/BASF snap-fit formula)"),
}
_SNAP_REINFORCED_LIMIT = (
    0.010, "FDM-derated fiber-reinforced thermoplastic limit (1.0%, Covestro/BASF snap-fit formula)"
)
_SNAP_DEFAULT_LIMIT = (
    0.015, "conservative PLA baseline (1.5%, Covestro/BASF snap-fit formula; material not declared)"
)
MIN_OPENING_AREA_MM2 = 1.0


@dataclass
class Finding:
    level: str  # "fail" | "warn" | "info"
    code: str
    message: str
    part: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _rotation_rows(rotate_deg) -> tuple[tuple[float, float, float], ...]:
    """Rotation matrix rows for degrees about X, then Y, then Z (Rz·Ry·Rx)."""
    ax, ay, az = (math.radians(float(v)) for v in rotate_deg)
    cx, sx, cy, sy, cz, sz = (math.cos(ax), math.sin(ax), math.cos(ay),
                              math.sin(ay), math.cos(az), math.sin(az))
    return (
        (cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx),
        (sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx),
        (-sy, cy * sx, cy * cx),
    )


def apply_transform(transform: dict, point) -> tuple[float, float, float]:
    """One local point in assembly coordinates under a declared transform."""
    rows = _rotation_rows(transform.get("rotate_deg") or (0.0, 0.0, 0.0))
    tx, ty, tz = (float(v) for v in transform.get("translate_mm") or (0.0, 0.0, 0.0))
    x, y, z = (float(v) for v in point)
    return (rows[0][0] * x + rows[0][1] * y + rows[0][2] * z + tx,
            rows[1][0] * x + rows[1][1] * y + rows[1][2] * z + ty,
            rows[2][0] * x + rows[2][1] * y + rows[2][2] * z + tz)


@dataclass
class PartReport:
    name: str
    role: str  # "structural" | "coupon" | "reference" (declared "rack_ear" counts as structural)
    info: dict[str, Any]
    role_source: str = "inferred"  # "declared" | "inferred"
    declared_role: str | None = None
    transform: dict[str, Any] | None = None  # normalized assembly_transform, or None
    path: str = ""
    optional: bool = False  # the manifest says ``required: false``
    print_decl: dict[str, Any] = field(default_factory=dict)
    print_orientation: tuple[float, float, float] | None = None
    snaps: list[dict[str, Any]] = field(default_factory=list)

    @property
    def dims(self) -> tuple[float, float, float]:
        return tuple(float(v) for v in self.info.get("dimensions_mm") or (0.0, 0.0, 0.0))

    @property
    def volume(self) -> float | None:
        value = self.info.get("abs_volume_mm3")
        return float(value) if value is not None else None

    @property
    def placed_bounds(self) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
        """(min, max) in assembly coordinates: the local bounds under the
        declared transform, or the local bounds themselves when unplaced."""
        lo = tuple(float(v) for v in self.info.get("bounds_min_mm") or (0.0, 0.0, 0.0))
        hi = tuple(float(v) for v in self.info.get("bounds_max_mm") or (0.0, 0.0, 0.0))
        if not self.transform:
            return lo, hi
        corners = [apply_transform(self.transform, (x, y, z))
                   for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])]
        return (tuple(min(c[i] for c in corners) for i in range(3)),
                tuple(max(c[i] for c in corners) for i in range(3)))


def panel_clearance_mm(units: int) -> float:
    """The height a panel of ``units`` rack units may occupy (EIA-310)."""
    return round(units * RACK_UNIT_MM - EIA_PANEL_ALLOWANCE_MM, 3)


def part_role(name: str) -> str:
    upper = Path(name).name.upper()
    if any(marker in upper for marker in NOT_FOR_PRINTING_MARKERS):
        return "reference"
    if any(marker in upper for marker in COUPON_MARKERS):
        return "coupon"
    return "structural"


def _validate_declaration(declaration, name: str) -> tuple[str | None, dict | None, list[dict]]:
    """(declared role, normalized transform, validated snaps) from one declaration dict.

    Validation is the manifest's own (``core.projects``), so a declaration
    means the same thing on the manifest and in a review; an invalid one
    raises instead of being silently treated as undeclared.
    """
    if declaration is None:
        return None, None, []
    if not isinstance(declaration, dict):
        raise ValueError(f"a declaration for {name} must be an object; got {declaration!r}")
    from . import projects

    role = None
    if declaration.get("role") is not None:
        role = projects.validate_component_role(declaration["role"])
    transform = None
    if declaration.get("assembly_transform") is not None:
        transform = projects.validate_assembly_transform(declaration["assembly_transform"])
    snaps: list[dict] = []
    if declaration.get("snaps") is not None:
        snaps = projects.validate_snaps(declaration["snaps"])
    return role, transform, snaps


def describe_part(path: Path | str, role: str | None = None, *,
                  declaration: dict | None = None) -> PartReport:
    """Measure one STL: extents, topology and volume.

    ``declaration`` is the part's manifest entry (``role`` /
    ``assembly_transform`` / ``snaps``): a declared role beats the file-name
    inference and is labeled ``declared``; ``rack_ear`` counts as
    structural here and is kept on ``declared_role`` for the ear check.
    """
    from .geometry_layout import describe_triangles
    from .mesh_fast import bounds_and_volume
    from .orca_adapter import read_stl_triangles

    path = Path(path)
    triangles = read_stl_triangles(path)
    if not all(math.isfinite(v) for tri in triangles for point in tri for v in point):
        raise ValueError(f"{path.name} has a coordinate that is not a finite number")
    info = describe_triangles(triangles)
    if _closed(info):
        info["inside_out"] = bounds_and_volume(triangles)[2] < 0
        if int(info.get("shell_count") or 1) > 1 and len(triangles) <= MAX_PAIR_TRIANGLES:
            info["separate_bodies"] = _separate_bodies(triangles)
    declared_role, transform, snaps = _validate_declaration(declaration, path.name)
    print_decl = _normalize_print_declaration(declaration)
    print_orientation = _declared_orientation(declaration)
    if declared_role is not None:
        coarse = "structural" if declared_role == "rack_ear" else declared_role
        return PartReport(path.name, coarse, info, role_source="declared",
                          declared_role=declared_role, transform=transform, path=str(path),
                          print_decl=print_decl, print_orientation=print_orientation,
                          snaps=snaps)
    return PartReport(path.name, role or part_role(path.name), info,
                      transform=transform, path=str(path), print_decl=print_decl,
                      print_orientation=print_orientation, snaps=snaps)


def _closed(info: dict) -> bool:
    """Whether the mesh has an inside at all: closed, manifold, one winding."""
    return bool(info.get("watertight") and not info.get("non_manifold_edges")
                and info.get("winding_consistent", True))


def _separate_bodies(triangles) -> int:
    """How many groups of shells provably cannot touch each other.

    Two shells are apart when their bounds are, or when their bounds meet
    only along an edge or at a point (no area to join them). Shells whose
    bounds do overlap, such as a cavity inside its body, are not judged and
    count as one group, so a result over 1 is a proof and 1 is not.
    """
    from .geometry_layout import split_disconnected_shells

    shells = split_disconnected_shells(triangles)
    if len(shells) > MAX_SHELLS_COMPARED:
        return 1
    boxes = [(tuple(min(p[i] for tri in shell for p in tri) for i in range(3)),
              tuple(max(p[i] for tri in shell for p in tri) for i in range(3)))
             for shell in shells]

    def apart(a, b):
        shared = [min(a[1][i], b[1][i]) - max(a[0][i], b[0][i]) for i in range(3)]
        return (min(shared) < -CONTACT_EPS_MM
                or sum(v <= CONTACT_EPS_MM for v in shared) >= 2)

    groups, waiting = 0, set(range(len(boxes)))
    while waiting:
        groups += 1
        stack = [waiting.pop()]
        while stack:
            box = boxes[stack.pop()]
            near = {i for i in waiting if not apart(box, boxes[i])}
            waiting -= near
            stack.extend(near)
    return groups


def declarations_from_project(project: dict, stl_paths) -> dict[str, dict]:
    """Declarations keyed by STL path, matched from a project_v1 manifest.

    Components match reviewed files by name, in order — two components
    sharing one file name consume successive components, which is the
    manifest's own ordering. A component with no declared role or
    transform contributes no declaration.
    """
    paths = [Path(raw) for raw in stl_paths]
    matched, _missing = _match_components(project, paths)
    return {str(path): declaration for path, component in zip(paths, matched)
            if (declaration := _declaration(component))}


_DECL_PRINT_KEYS = ("print", "material", "materials", "color", "colors", "brim_mm", "supports",
                    "prime_tower", "measured_hull", "print_orientation", "print_together")


def _split_words(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [" ".join(v.split()) for v in value.strip("[] \t").split(",") if v.strip()]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(_split_words(item))
        return out
    return [" ".join(str(value).split())] if str(value).strip() else []


def _dedupe_words(words: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for word in words:
        key = word.casefold()
        if word and key not in seen:
            seen.add(key)
            out.append(word)
    return out


def _norm_hull(value: Any) -> list[tuple[float, float]] | None:
    if not isinstance(value, (list, tuple)) or len(value) < 3:
        return None
    try:
        pts = [(float(p[0]), float(p[1])) for p in value]
    except (TypeError, ValueError, IndexError):
        return None
    if not all(math.isfinite(x) and math.isfinite(y) for x, y in pts):
        return None
    return pts


def _norm_orientation(value: Any) -> tuple[float, float, float] | None:
    if isinstance(value, dict):
        value = value.get("rotate_deg")
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    try:
        angles = tuple(float(v) for v in value)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in angles):
        return None
    return (angles[0], angles[1], angles[2])


def _declared_orientation(declaration: dict | None) -> tuple[float, float, float] | None:
    """The print orientation one part declares, or None."""
    if not isinstance(declaration, dict):
        return None
    if declaration.get("print_orientation") is not None:
        return _norm_orientation(declaration["print_orientation"])
    nested = declaration.get("print") if isinstance(declaration.get("print"), dict) else {}
    return _norm_orientation(nested.get("orientation_deg"))


def _normalize_print_declaration(declaration: dict | None) -> dict[str, Any]:
    """Normalize what one part declares about printing: colors, materials, brim, supports,
    a prime tower, a measured outline, print order and printing together."""
    if not isinstance(declaration, dict):
        return {"materials": [], "colors": [], "brim_mm": 0.0, "supports": "",
                "prime_tower": False, "measured_hull": None, "print_together": False}
    nested = declaration.get("print") if isinstance(declaration.get("print"), dict) else {}
    materials = _dedupe_words([
        *_split_words(nested.get("materials")),
        *_split_words(nested.get("material")),
        *_split_words(declaration.get("materials")),
        *_split_words(declaration.get("material")),
    ])
    colors = _dedupe_words([
        *_split_words(nested.get("colors")),
        *_split_words(nested.get("color")),
        *_split_words(declaration.get("colors")),
        *_split_words(declaration.get("color")),
    ])
    raw_brim = nested.get("brim_mm") if nested.get("brim_mm") is not None else declaration.get("brim_mm")
    try:
        brim_mm = float(raw_brim or 0.0)
        if not math.isfinite(brim_mm) or brim_mm < 0.0:
            brim_mm = 0.0
    except (TypeError, ValueError):
        brim_mm = 0.0
    supports = str(nested.get("supports") or declaration.get("supports") or "").strip().casefold()
    info: dict[str, Any] = {
        "materials": materials, "colors": colors, "brim_mm": brim_mm, "supports": supports,
        "prime_tower": bool(nested.get("prime_tower") or declaration.get("prime_tower")),
        "measured_hull": _norm_hull(declaration.get("measured_hull") or nested.get("measured_hull")),
        "print_together": bool(declaration.get("print_together")),
    }
    if materials:
        # One label for the plate plan, which keeps parts of different materials apart.
        info["material"] = ", ".join(materials)
    if nested.get("after"):
        info["after"] = list(nested["after"])
    return info


def _declaration(component: dict | None) -> dict:
    return {key: component[key]
            for key in ("role", "assembly_transform", "snaps", *_DECL_PRINT_KEYS)
            if component and component.get(key) is not None}


def _match_components(project: dict, paths: list[Path]):
    """(each file's component or None, names of components with no file)."""
    components = list((project or {}).get("components") or [])
    used: set[int] = set()
    matched: list[dict | None] = []
    for path in paths:
        found = next((idx for idx, component in enumerate(components)
                      if idx not in used and component.get("name") == path.name), None)
        if found is not None:
            used.add(found)
        matched.append(None if found is None else components[found])
    return matched, [str(component.get("name")) for idx, component in enumerate(components)
                     if idx not in used]


def _validate_project(project: dict) -> None:
    """Refuse a manifest whose declarations cannot be read reliably."""
    from .projects import SCHEMA

    if not isinstance(project, dict) or project.get("schema") != SCHEMA:
        found = project.get("schema") if isinstance(project, dict) else type(project).__name__
        raise ValueError(f"the project manifest must be a {SCHEMA}; got {found!r}")
    ids = [component["component_id"] for component in project.get("components") or []
           if component.get("component_id") is not None]
    repeated = sorted({str(value) for value in ids if ids.count(value) > 1})
    if repeated:
        raise ValueError("the project manifest uses a component id twice: " + ", ".join(repeated))
    for component in project.get("components") or []:
        if not isinstance(component.get("required", True), bool):
            raise ValueError(f"required must be true or false for {component.get('name')}; "
                             f"got {component['required']!r}")


# ---------------------------------------------------------------- checks

def check_part(part: PartReport) -> list[Finding]:
    info = part.info
    out: list[Finding] = []
    if not info.get("faces"):
        return [Finding("fail", "empty_mesh", "the part has no triangles", part.name)]
    problems = {
        "not watertight": not info.get("watertight"),
        "non-manifold edges": bool(info.get("non_manifold_edges")),
        "inconsistent winding": not info.get("winding_consistent", True),
        "more than one shell": int(info.get("shell_count") or 1) > 1,
        "degenerate triangles": bool(info.get("degenerate_triangles")),
    }
    bad = [name for name, failed in problems.items() if failed]
    evidence = {k: info.get(k) for k in ("watertight", "boundary_edges", "non_manifold_edges",
                                         "winding_inconsistencies", "shell_count",
                                         "degenerate_triangles", "faces")}
    if bad:
        level = "fail" if ("not watertight" in bad or "non-manifold edges" in bad) else "warn"
        out.append(Finding(level, "mesh_topology", "mesh problems: " + ", ".join(bad), part.name, evidence))
    if part.volume is not None and part.volume <= 0:
        out.append(Finding("fail", "no_volume", "the mesh encloses no volume", part.name,
                           {"abs_volume_mm3": part.volume}))
    if int(info.get("separate_bodies") or 1) > 1:
        out.append(Finding("fail", "disconnected_bodies",
                           f"the file holds {info['separate_bodies']} bodies that do not touch, "
                           "so it is not one printed part. Join them, or export each as its own "
                           "part", part.name, {"separate_bodies": info["separate_bodies"]}))
    if info.get("inside_out"):
        out.append(Finding("warn", "mesh_inside_out",
                           "every face points inward; the outside of the part is a guess until "
                           "the mesh is exported the right way out", part.name, evidence))
    if not _resolved(part):
        out.append(Finding("fail", "coordinates_too_large",
                           "the part sits so far from its origin that its file cannot resolve "
                           f"{CONTACT_EPS_MM:g} mm, so its measurements cannot be trusted. "
                           "Export it near the origin", part.name,
                           {"bounds_mm": [info.get("bounds_min_mm"), info.get("bounds_max_mm")]}))
    out.append(Finding("info", "measured", "measured extents and volume", part.name,
                       {"dimensions_mm": list(part.dims), "abs_volume_mm3": part.volume}))
    return out


def _resolved(part: PartReport) -> bool:
    """Whether the file's coordinates can express the contact distance."""
    return all(abs(float(v)) < MAX_COORDINATE_MM for key in ("bounds_min_mm", "bounds_max_mm")
               for v in part.info.get(key) or ())


def check_bed_fit(part: PartReport, bed_mm: Iterable[float],
                  min_margin_mm: float = DEFAULT_MIN_MARGIN_MM) -> list[Finding]:
    """The part flat on the bed, in its best 90°-about-Z orientation."""
    bx, by, bz = (float(v) for v in bed_mm)
    dx, dy, dz = part.dims
    options = [(dx, dy), (dy, dx)]
    fitting = [(x, y) for x, y in options if x <= bx and y <= by]
    evidence = {"part_mm": [dx, dy, dz], "bed_mm": [bx, by, bz]}
    if dz > bz:
        return [Finding("fail", "too_tall", f"{dz:g} mm tall on a {bz:g} mm build height", part.name, evidence)]
    if not fitting:
        return [Finding("fail", "exceeds_bed", f"{dx:g} x {dy:g} mm does not fit a {bx:g} x {by:g} mm bed "
                        "in either flat orientation", part.name, evidence)]
    x, y = max(fitting, key=lambda xy: min(bx - xy[0], by - xy[1]))
    margin = round(min(bx - x, by - y) / 2.0, 3)
    evidence["edge_margin_mm"] = margin
    if margin < min_margin_mm:
        return [Finding("warn", "bed_margin_unproven",
                        f"fits with only {margin:g} mm per side; unproven until a real slice shows "
                        "skirt, brim, purge and bed exclusion zones fit", part.name, evidence)]
    return [Finding("info", "bed_fit", f"fits with {margin:g} mm per side", part.name, evidence)]


def _rack_height(part: PartReport) -> float:
    """The part's height in the rack: along the assembly's Z when its
    placement is declared (an ear may print lying down), else as exported."""
    rotate = (part.transform or {}).get("rotate_deg") or (0.0, 0.0, 0.0)
    if not any(rotate):
        return part.dims[2]
    from .orca_adapter import read_stl_triangles

    row = _rotation_rows(rotate)[2]
    heights = [_dot(row, point) for tri in read_stl_triangles(Path(part.path)) for point in tri]
    return round(max(heights) - min(heights), 4)


def check_rack_ear(part: PartReport, units: int) -> list[Finding]:
    """A rack-mounted part's height against the panel clearance, not the pitch."""
    height = _rack_height(part)
    pitch = round(units * RACK_UNIT_MM, 3)
    clearance = panel_clearance_mm(units)
    evidence = {"height_mm": height, "units": units, "unit_pitch_mm": pitch,
                "panel_clearance_mm": clearance,
                "measured": "as placed" if part.transform else "as exported"}
    if height > pitch:
        return [Finding("fail", "rack_over_pitch", f"{height:g} mm is taller than {units}U ({pitch:g} mm)",
                        part.name, evidence)]
    if height > clearance:
        return [Finding("fail", "rack_panel_clearance",
                        f"{height:g} mm is under the {units}U pitch ({pitch:g} mm) but over the "
                        f"{clearance:g} mm a {units}U panel may occupy; it can foul the device above "
                        "or below. Reduce the ear height or measure the rack", part.name, evidence)]
    return [Finding("info", "rack_clearance_ok", f"{height:g} mm {evidence['measured']} is within the {clearance:g} mm "
                    f"{units}U panel clearance", part.name, evidence)]


def check_mirrored_pair(a: PartReport, b: PartReport) -> list[Finding]:
    da, db = a.dims, b.dims
    deltas = [round(abs(x - y), 4) for x, y in zip(da, db)]
    evidence = {"a_mm": list(da), "b_mm": list(db), "deltas_mm": deltas,
                "a_volume": a.volume, "b_volume": b.volume}
    if max(deltas) > MIRROR_TOLERANCE_MM:
        return [Finding("fail", "mirror_mismatch", f"{a.name} and {b.name} differ in extents",
                        f"{a.name}|{b.name}", evidence)]
    if a.volume and b.volume and abs(a.volume - b.volume) / max(a.volume, b.volume) > MIRROR_VOLUME_TOLERANCE:
        return [Finding("fail", "mirror_mismatch", f"{a.name} and {b.name} differ in volume",
                        f"{a.name}|{b.name}", evidence)]
    if (not (_closed(a.info) and _closed(b.info) and a.volume and b.volume
             and _resolved(a) and _resolved(b))
            or max(int(a.info["faces"]), int(b.info["faces"])) > MAX_PAIR_TRIANGLES):
        return [Finding("warn", "mirror_unchecked",
                        f"{a.name} and {b.name} agree in extents, but whether they are mirror "
                        "images could not be measured", f"{a.name}|{b.name}", evidence)]
    mirrored, same = _mirror_residuals(a, b)
    evidence["mirrored_residual"], evidence["same_hand_residual"] = mirrored, same
    if mirrored <= MIRROR_SHAPE_TOLERANCE:
        return [Finding("info", "mirror_ok", f"{a.name} and {b.name} match as a mirrored pair in "
                        "extents, volume and how the volume is distributed",
                        f"{a.name}|{b.name}", evidence)]
    if same <= MIRROR_SHAPE_TOLERANCE:
        return [Finding("fail", "mirror_same_hand",
                        f"{a.name} and {b.name} are the same part, not mirror images. Mirror one "
                        "of them, or do not name them left and right if one shape serves both "
                        "sides", f"{a.name}|{b.name}", evidence)]
    return [Finding("warn", "mirror_unconfirmed",
                    f"{a.name} and {b.name} agree in extents and volume, but their shapes are not "
                    "mirror images of each other", f"{a.name}|{b.name}", evidence)]


def _shape_moments(part: PartReport):
    """First, second and third volume moments about the bounds' center,
    scaled by the volume and the largest extent. They do not depend on how
    the surface is cut into triangles."""
    from .orca_adapter import read_stl_triangles

    lo, hi = part.info["bounds_min_mm"], part.info["bounds_max_mm"]
    center = [(lo[i] + hi[i]) / 2.0 for i in range(3)]
    size = max(part.dims)
    index2 = [(i, j) for i in range(3) for j in range(i, 3)]
    index3 = [(i, j, k) for i, j in index2 for k in range(j, 3)]
    volume = 0.0
    first, second, third = [0.0] * 3, dict.fromkeys(index2, 0.0), dict.fromkeys(index3, 0.0)
    for tri in read_stl_triangles(Path(part.path)):
        a, b, c = (tuple((p[i] - center[i]) / size for i in range(3)) for p in tri)
        # The signed tetrahedron from the center to this face.
        v = _dot(a, _cross(b, c)) / 6.0
        volume += v
        s = tuple(a[i] + b[i] + c[i] for i in range(3))
        t = {(i, j): a[i] * a[j] + b[i] * b[j] + c[i] * c[j] for i, j in index2}
        for i in range(3):
            first[i] += v * s[i] / 4.0
        for i, j in index2:
            second[i, j] += v * (s[i] * s[j] + t[i, j]) / 20.0
        for i, j, k in index3:
            third[i, j, k] += v * (
                s[i] * s[j] * s[k] + s[i] * t[j, k] + s[j] * t[i, k] + s[k] * t[i, j]
                + 2.0 * (a[i] * a[j] * a[k] + b[i] * b[j] * b[k] + c[i] * c[j] * c[k])) / 120.0
    moments = {(i,): value for i, value in enumerate(first)} | second | third
    return {key: value / volume for key, value in moments.items()}


def _mirror_residuals(a: PartReport, b: PartReport) -> tuple[float, float]:
    """(how far ``b`` is from a mirror image of ``a``, how far from ``a``
    itself), each the smallest over the quarter turns that keep the extents."""
    of_a, of_b = _shape_moments(a), _shape_moments(b)
    best = {-1: math.inf, 1: math.inf}
    for order in itertools.permutations(range(3)):
        if any(abs(a.dims[order[i]] - b.dims[i]) > MIRROR_TOLERANCE_MM for i in range(3)):
            continue
        parity = 1 if order in ((0, 1, 2), (1, 2, 0), (2, 0, 1)) else -1
        for signs in itertools.product((1, -1), repeat=3):
            residual = max(
                abs(value - math.prod(signs[i] for i in key)
                    * of_a[tuple(sorted(order[i] for i in key))])
                for key, value in of_b.items())
            hand = parity * math.prod(signs)
            best[hand] = min(best[hand], residual)
    return best[-1], best[1]


def check_project_shape(parts: list[PartReport], min_structural: int = 2) -> list[Finding]:
    # One file listed twice is one part, and a part the manifest marks as
    # not required can be left out, so neither makes the project multi-part.
    counted = {p.path or id(p): p for p in parts if p.role == "structural" and not p.optional}
    structural = [p.name for p in counted.values()]
    evidence = {"structural": structural,
                "optional": [p.name for p in parts if p.optional],
                "coupons": [p.name for p in parts if p.role == "coupon"],
                "reference": [p.name for p in parts if p.role == "reference"],
                "role_source": {p.name: p.role_source for p in parts}}
    if len(structural) < min_structural:
        return [Finding("fail", "too_few_parts", f"{len(structural)} structural printable part(s); "
                        f"the request needs at least {min_structural}", None, evidence)]
    return [Finding("info", "parts", f"{len(structural)} structural printable parts", None, evidence)]


# ------------------------------------------------- transforms and collisions

def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


_RAY_SHIFT_MM = (0.00137, 0.00211)  # well under CONTACT_EPS_MM, along no common angle


class _WorkLimit(Exception):
    """The pairwise tests looked at more triangles than one review may."""


class _Work:
    """What is left of one review's pairwise work."""

    def __init__(self, limit: int):
        self.left = limit

    def spend(self, amount: int) -> None:
        self.left -= amount
        if self.left < 0:
            raise _WorkLimit


class _Solid:
    """One part's triangles in assembly coordinates, with the indexes the
    interpenetration test needs: a YZ grid for ray casting and a uniform
    3D grid for near-surface and segment queries."""

    def __init__(self, triangles, work: _Work):
        self.work = work
        work.spend(10 * len(triangles))
        self.triangles = [[tuple(float(v) for v in point) for point in tri]
                          for tri in triangles]
        lo = tuple(min(p[i] for tri in self.triangles for p in tri) for i in range(3))
        hi = tuple(max(p[i] for tri in self.triangles for p in tri) for i in range(3))
        self.bounds = (lo, hi)
        span = max(hi[i] - lo[i] for i in range(3)) or 1.0
        self.cell = max(span / 24.0, 0.05)
        self.yz: dict[tuple[int, int], list[int]] = {}
        self.grid: dict[tuple[int, int, int], list[int]] = {}
        for idx, tri in enumerate(self.triangles):
            tlo = tuple(min(p[i] for p in tri) for i in range(3))
            thi = tuple(max(p[i] for p in tri) for i in range(3))
            work.spend(4 * math.prod(int(thi[i] // self.cell) - int(tlo[i] // self.cell) + 1
                                     for i in range(3)))
            for j in range(int(tlo[1] // self.cell), int(thi[1] // self.cell) + 1):
                for k in range(int(tlo[2] // self.cell), int(thi[2] // self.cell) + 1):
                    self.yz.setdefault((j, k), []).append(idx)
            for i in range(int(tlo[0] // self.cell), int(thi[0] // self.cell) + 1):
                for j in range(int(tlo[1] // self.cell), int(thi[1] // self.cell) + 1):
                    for k in range(int(tlo[2] // self.cell), int(thi[2] // self.cell) + 1):
                        self.grid.setdefault((i, j, k), []).append(idx)
        self.vertices = sorted({p for tri in self.triangles for p in tri})
        edges = set()
        for tri in self.triangles:
            for a, b in ((0, 1), (1, 2), (2, 0)):
                edges.add((min(tri[a], tri[b]), max(tri[a], tri[b])))
        self.edges = sorted(edges)

    def _candidates_near(self, point):
        i, j, k = (int(point[axis] // self.cell) for axis in range(3))
        out = set()
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for dk in (-1, 0, 1):
                    out.update(self.grid.get((i + di, j + dj, k + dk), ()))
        self.work.spend(27 + len(out))
        return out

    def _in_box(self, lo, hi):
        """The triangles in the grid cells of a box."""
        cells = [range(int(lo[i] // self.cell), int(hi[i] // self.cell) + 1) for i in range(3)]
        # Outside the solid's own cells there is nothing to look up.
        cells = [range(max(r.start, int(self.bounds[0][i] // self.cell)),
                       min(r.stop, int(self.bounds[1][i] // self.cell) + 1))
                 for i, r in enumerate(cells)]
        self.work.spend(1 + math.prod(len(r) for r in cells))
        out = set()
        for key in itertools.product(*cells):
            out.update(self.grid.get(key, ()))
        self.work.spend(len(out))
        return out

    def distance_to_surface(self, point) -> float:
        """Exact distance to the nearest candidate triangle (grid-narrowed)."""
        best = math.inf
        for idx in self._candidates_near(point):
            best = min(best, _point_triangle_distance(point, self.triangles[idx]))
        return best

    def _parity_inside(self, point, shift=(0.0, 0.0)) -> bool:
        """Inside by ray parity alone, surface contact included.

        A +X ray's crossings decide inside/outside (crossings closer than
        1e-7 mm are one crossing — a ray through a shared edge counts
        once). Points on the bounds are outside. ``shift`` moves the ray
        in Y and Z.
        """
        lo, hi = self.bounds
        if any(point[i] <= lo[i] or point[i] >= hi[i] for i in range(3)):
            return False
        origin = (point[0], point[1] + shift[0], point[2] + shift[1])
        candidates = self.yz.get((int(origin[1] // self.cell), int(origin[2] // self.cell)), ())
        self.work.spend(1 + len(candidates))
        hits = []
        for idx in candidates:
            t = _ray_triangle_t(origin, (1.0, 0.0, 0.0), self.triangles[idx])
            if t is not None and t > 1e-9:
                hits.append(t)
        crossings = 0
        last = None
        for t in sorted(hits):
            if last is None or t - last > 1e-7:
                crossings += 1
            last = t
        return crossings % 2 == 1

    def _inside_state(self, point) -> int:
        """0 outside, 1 inside but within CONTACT_EPS_MM of the surface
        (the contact band), 2 strictly inside."""
        inside = self._parity_inside(point)
        # A ray that only grazes a ridge or a tip crosses there once and
        # reads the wrong side of everything behind it. Away from the
        # surface a point and its close neighbor are on the same side, so a
        # slightly moved ray, which misses the tip, settles a disagreement.
        moved = self._parity_inside(point, _RAY_SHIFT_MM)
        if not inside and not moved:
            return 0
        deep = self.distance_to_surface(point) > CONTACT_EPS_MM
        if deep:
            return 2 if moved else 0
        return 1 if inside else 0

    def strictly_inside(self, point) -> bool:
        """Inside the solid, and not merely touching its surface: the
        parity test passes and the point is more than CONTACT_EPS_MM
        from the surface."""
        return self._inside_state(point) == 2

    def segment_crossing_samples(self, a, b):
        """Points of segment a→b beside where it pierces this solid's
        faces: 0.05 mm to either side of each transversal crossing, and
        halfway between neighboring crossings, which is inside a wall
        thinner than that (coplanar contact yields no samples)."""
        lo = tuple(min(a[i], b[i]) for i in range(3))
        hi = tuple(max(a[i], b[i]) for i in range(3))
        direction = _sub(b, a)
        length = math.sqrt(_dot(direction, direction))
        if length <= 0:
            return []
        crossings = set()
        for idx in self._in_box(lo, hi):
            t = _segment_triangle_t(a, direction, self.triangles[idx])
            if t is not None and 1e-9 < t < 1.0 - 1e-9:
                crossings.add(t)
        if not crossings:
            return []
        step = 0.05 / length
        stops = [0.0, *sorted(crossings), 1.0]
        where = [t + side for t in stops[1:-1] for side in (-step, step)]
        where += [(t0 + t1) / 2.0 for t0, t1 in zip(stops, stops[1:])]
        return [tuple(a[i] + direction[i] * t for i in range(3)) for t in where if 0.0 < t < 1.0]

    def ray_hit_distance(self, origin, direction, *, max_t: float = math.inf) -> float | None:
        """Distance to the nearest hit along ``direction`` (<= ``max_t``), or None."""
        norm = math.sqrt(_dot(direction, direction))
        if norm <= 1e-12:
            return None
        d = (direction[0] / norm, direction[1] / norm, direction[2] / norm)
        lo, hi = self.bounds
        t_enter, t_exit = -math.inf, math.inf
        for i in range(3):
            if abs(d[i]) < 1e-12:
                if origin[i] < lo[i] - 1e-6 or origin[i] > hi[i] + 1e-6:
                    return None
                continue
            t0 = (lo[i] - 1e-6 - origin[i]) / d[i]
            t1 = (hi[i] + 1e-6 - origin[i]) / d[i]
            if t0 > t1:
                t0, t1 = t1, t0
            t_enter = max(t_enter, t0)
            t_exit = min(t_exit, t1)
        t_start = max(0.0, t_enter)
        t_end = min(max_t, t_exit)
        if t_end < t_start:
            return None
        p0 = tuple(origin[i] + d[i] * t_start for i in range(3))
        p1 = tuple(origin[i] + d[i] * t_end for i in range(3))
        seg_lo = tuple(min(p0[i], p1[i]) for i in range(3))
        seg_hi = tuple(max(p0[i], p1[i]) for i in range(3))
        best = None
        for idx in self._in_box(seg_lo, seg_hi):
            t = _ray_triangle_t(origin, d, self.triangles[idx])
            if t is not None and 1e-6 < t <= max_t and (best is None or t < best):
                best = t
        return best


def _point_triangle_distance(point, tri) -> float:
    """Distance from a point to a triangle (Ericson's closest-point test)."""
    a, b, c = tri
    ab, ac, ap = _sub(b, a), _sub(c, a), _sub(point, a)
    d1, d2 = _dot(ab, ap), _dot(ac, ap)
    if d1 <= 0 and d2 <= 0:
        closest = a
    else:
        bp = _sub(point, b)
        d3, d4 = _dot(ab, bp), _dot(ac, bp)
        if d3 >= 0 and d4 <= d3:
            closest = b
        else:
            vc = d1 * d4 - d3 * d2
            if vc <= 0 and d1 >= 0 and d3 <= 0:
                closest = tuple(a[i] + ab[i] * (d1 / (d1 - d3)) for i in range(3))
            else:
                cp = _sub(point, c)
                d5, d6 = _dot(ab, cp), _dot(ac, cp)
                if d6 >= 0 and d5 <= d6:
                    closest = c
                else:
                    vb = d5 * d2 - d1 * d6
                    if vb <= 0 and d2 >= 0 and d6 <= 0:
                        closest = tuple(a[i] + ac[i] * (d2 / (d2 - d6)) for i in range(3))
                    else:
                        va = d3 * d6 - d5 * d4
                        if va <= 0 and (d4 - d3) >= 0 and (d5 - d6) >= 0:
                            w = (d4 - d3) / ((d4 - d3) + (d5 - d6))
                            closest = tuple(b[i] + _sub(c, b)[i] * w for i in range(3))
                        else:
                            denom = 1.0 / (va + vb + vc)
                            closest = tuple(a[i] + ab[i] * (vb * denom)
                                            + ac[i] * (vc * denom) for i in range(3))
    delta = _sub(point, closest)
    return math.sqrt(_dot(delta, delta))


def _ray_triangle_t(origin, direction, tri) -> float | None:
    """Möller–Trumbore: the ray parameter of the hit, or None."""
    a, b, c = tri
    e1, e2 = _sub(b, a), _sub(c, a)
    p = _cross(direction, e2)
    det = _dot(e1, p)
    if abs(det) < 1e-12:
        return None
    inv = 1.0 / det
    s = _sub(origin, a)
    u = _dot(s, p) * inv
    if u < -1e-9 or u > 1.0 + 1e-9:
        return None
    q = _cross(s, e1)
    v = _dot(direction, q) * inv
    if v < -1e-9 or u + v > 1.0 + 1e-9:
        return None
    t = _dot(e2, q) * inv
    return t if t > 0 else None


def _segment_triangle_t(a, direction, tri) -> float | None:
    """The segment parameter (0..1 along a→a+direction) of a transversal
    pierce, or None — a coplanar segment does not pierce."""
    t = _ray_triangle_t(a, direction, tri)
    if t is None or t <= 0.0 or t >= 1.0:
        return None
    normal = _cross(_sub(tri[1], tri[0]), _sub(tri[2], tri[0]))
    if abs(_dot(normal, direction)) < 1e-9 * max(1.0, math.sqrt(_dot(normal, normal))):
        return None
    return t


def _placed_solid(part: PartReport, work: _Work) -> _Solid:
    from .orca_adapter import read_stl_triangles

    triangles = read_stl_triangles(Path(part.path))
    if part.transform:
        triangles = [[apply_transform(part.transform, point) for point in tri]
                     for tri in triangles]
    return _Solid(triangles, work)


def _interpenetration(a: _Solid, b: _Solid):
    """A point where the two solids interpenetrate, or None.

    Two closed solids overlap in volume exactly when a vertex of one is
    strictly inside the other, or an edge of one pierces a face of the
    other with the edge's interior inside it (the crossing-slabs case,
    where no vertex is inside). Aligned solids defeat both tests —
    every candidate lies on a shared face plane — so two more witnesses
    are tried: a face patch of one solid lying in the other solid's
    volume (its centroid strictly inside), and coplanar faces
    overlapping in area with both solids on the same side of the shared
    plane (a point just off the shared patch, strictly inside both).
    Flush contact satisfies none of these: its shared plane has the
    solids on opposite sides.
    """
    for solid, other in ((a, b), (b, a)):
        for vertex in solid.vertices:
            if other.strictly_inside(vertex):
                return vertex
        for start, end in solid.edges:
            for sample in other.segment_crossing_samples(start, end):
                if other.strictly_inside(sample):
                    return sample
        for tri in solid.triangles:
            centroid = tuple(sum(p[i] for p in tri) / 3.0 for i in range(3))
            if other.strictly_inside(centroid):
                return centroid
    for point, normal in _coplanar_patches(a, b):
        for side in (0.05, -0.05):
            sample = tuple(point[i] + normal[i] * side for i in range(3))
            if a._inside_state(sample) == 2 and b._inside_state(sample) == 2:
                return sample
    return None


def _unit_normal(tri):
    """The triangle's unit normal, or None for a degenerate triangle."""
    normal = _cross(_sub(tri[1], tri[0]), _sub(tri[2], tri[0]))
    length = math.sqrt(_dot(normal, normal))
    if length <= 0:
        return None
    return tuple(v / length for v in normal)


def _clip_polygon(subject, clip):
    """The subject polygon clipped by the (convex) clip triangle's half
    planes, Sutherland–Hodgman; boundary points are kept."""
    def signed_area(poly):
        return 0.5 * sum(poly[i][0] * poly[(i + 1) % len(poly)][1]
                         - poly[(i + 1) % len(poly)][0] * poly[i][1]
                         for i in range(len(poly)))

    orient = 1.0 if signed_area(clip) >= 0 else -1.0

    def inside(p, e0, e1):
        cross = ((e1[0] - e0[0]) * (p[1] - e0[1])
                 - (e1[1] - e0[1]) * (p[0] - e0[0]))
        return cross * orient >= -1e-12

    def intersect(p, q, e0, e1):
        d = (q[0] - p[0], q[1] - p[1])
        e = (e1[0] - e0[0], e1[1] - e0[1])
        denom = d[0] * e[1] - d[1] * e[0]
        if abs(denom) < 1e-18:
            return q
        t = ((e0[0] - p[0]) * e[1] - (e0[1] - p[1]) * e[0]) / denom
        return (p[0] + d[0] * t, p[1] + d[1] * t)

    polygon = list(subject)
    for i in range(len(clip)):
        e0, e1 = clip[i], clip[(i + 1) % len(clip)]
        if not polygon:
            break
        out = []
        prev = polygon[-1]
        prev_in = inside(prev, e0, e1)
        for cur in polygon:
            cur_in = inside(cur, e0, e1)
            if cur_in:
                if not prev_in:
                    out.append(intersect(prev, cur, e0, e1))
                out.append(cur)
            elif prev_in:
                out.append(intersect(prev, cur, e0, e1))
            prev, prev_in = cur, cur_in
        polygon = out
    return polygon


def _polygon_centroid(polygon):
    """The centroid of a simple polygon, or None when its area is not
    positive (a shared edge or point is not a patch)."""
    if len(polygon) < 3:
        return None
    twice_area = 0.0
    cx = cy = 0.0
    for i in range(len(polygon)):
        x0, y0 = polygon[i]
        x1, y1 = polygon[(i + 1) % len(polygon)]
        cross = x0 * y1 - x1 * y0
        twice_area += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    if abs(twice_area) < 2e-9:  # area under 1e-9 mm^2 is not a patch
        return None
    return (cx / (3.0 * twice_area), cy / (3.0 * twice_area))


def _coplanar_patches(a: _Solid, b: _Solid):
    """(point, unit normal) for each positive-area overlap between a
    face of ``a`` and a face of ``b`` lying in the same plane.

    The point is the overlap region's centroid, on the shared plane.
    Triangle pairs are narrowed by ``b``'s grid over each ``a`` face's
    bounds; coplanarity is exacting (normals parallel, plane offset
    within 1e-6 mm) and the 2D overlap is clipped exactly, so a shared
    edge or corner — zero area — yields nothing.
    """
    for tri_a in a.triangles:
        normal_a = _unit_normal(tri_a)
        if normal_a is None:
            continue
        lo = tuple(min(p[i] for p in tri_a) for i in range(3))
        hi = tuple(max(p[i] for p in tri_a) for i in range(3))
        candidates = sorted(b._in_box(lo, hi))
        drop = max(range(3), key=lambda i: abs(normal_a[i]))
        axes = tuple(i for i in range(3) if i != drop)
        proj_a = [(p[axes[0]], p[axes[1]]) for p in tri_a]
        plane_d = _dot(normal_a, tri_a[0])
        for idx in candidates:
            tri_b = b.triangles[idx]
            normal_b = _unit_normal(tri_b)
            if normal_b is None or abs(abs(_dot(normal_a, normal_b)) - 1.0) > 1e-9:
                continue
            if abs(_dot(normal_a, tri_b[0]) - plane_d) > 1e-6:
                continue
            polygon = _clip_polygon(proj_a, [(p[axes[0]], p[axes[1]]) for p in tri_b])
            centroid = _polygon_centroid(polygon)
            if centroid is None:
                continue
            point = [0.0, 0.0, 0.0]
            point[axes[0]], point[axes[1]] = centroid
            rest = plane_d - sum(normal_a[i] * point[i] for i in axes)
            point[drop] = rest / normal_a[drop]
            yield tuple(point), normal_a


def _overlap_band(a: _Solid, b: _Solid):
    """A point where the solids' overlap sits inside the contact band,
    or None.

    Reached only when no interpenetration witness exists: a vertex of
    one solid inside the other but within CONTACT_EPS_MM of its surface,
    an edge of one passing through a wall of the other too thin to hold a
    deeper point, or a coplanar patch whose just-off-plane samples are inside both
    solids but within the band of one. Such an overlap is real but no
    deeper than the distance the check itself calls contact, so it
    cannot honestly be reported as either a collision or as clearance.
    """
    for solid, other in ((a, b), (b, a)):
        for vertex in solid.vertices:
            if other._inside_state(vertex) == 1:
                return vertex
        for start, end in solid.edges:
            for sample in other.segment_crossing_samples(start, end):
                # Exact contact (a point on the surface, give or take the
                # file's own rounding) is not an overlap.
                if other._inside_state(sample) == 1 and other.distance_to_surface(sample) > 1e-4:
                    return sample
    for point, normal in _coplanar_patches(a, b):
        # The second step reaches into parts thinner than the first.
        for side in (0.05, -0.05, 0.005, -0.005):
            sample = tuple(point[i] + normal[i] * side for i in range(3))
            states = (a._inside_state(sample), b._inside_state(sample))
            if states[0] >= 1 and states[1] >= 1 and states != (2, 2):
                return sample
    return None


def check_assembly_collision(a: PartReport, b: PartReport,
                             work: _Work | None = None) -> list[Finding]:
    """Collision between two placed parts, from their placed geometry.

    ``work`` is what is left of the review's limit; past it the pair is
    unchecked.
    """
    pair = f"{a.name}|{b.name}"
    alo, ahi = a.placed_bounds
    blo, bhi = b.placed_bounds
    raw_overlap = [min(ahi[i], bhi[i]) - max(alo[i], blo[i]) for i in range(3)]
    overlap = [round(value, 4) for value in raw_overlap]
    evidence = {"a_bounds_mm": [list(alo), list(ahi)], "b_bounds_mm": [list(blo), list(bhi)],
                "bounds_overlap_mm": overlap if all(v > 0 for v in raw_overlap) else None}
    if any(v <= 0 for v in raw_overlap):
        return [Finding("info", "assembly_no_collision",
                        "placed bounding boxes do not overlap; the placed parts cannot collide",
                        pair, evidence)]
    if any(v <= CONTACT_EPS_MM for v in raw_overlap):
        return [Finding("warn", "assembly_collision_unchecked",
                        "placed bounds overlap within the contact resolution; "
                        "clearance is not established", pair, evidence)]

    def unchecked(why):
        return [Finding("warn", "assembly_collision_unchecked",
                        f"placed bounding boxes overlap, but {why}, so whether the parts collide "
                        "was not checked", pair, evidence)]

    if not (_closed(a.info) and _closed(b.info)):
        return unchecked("a mesh that is not a closed solid has no inside to test")
    if not (_resolved(a) and _resolved(b)
            and all(abs(v) < MAX_COORDINATE_MM for v in (*alo, *ahi, *blo, *bhi))):
        return unchecked("the coordinates are too large to resolve contact")
    if max(int(a.info["faces"]), int(b.info["faces"])) > MAX_PAIR_TRIANGLES:
        return unchecked(f"a part has more than {MAX_PAIR_TRIANGLES:,} triangles")
    work = work or _Work(MAX_PAIR_WORK)
    try:
        solid_a, solid_b = _placed_solid(a, work), _placed_solid(b, work)
        point = _interpenetration(solid_a, solid_b)
        band = _overlap_band(solid_a, solid_b) if point is None else None
    except _WorkLimit:
        return unchecked("comparing the parts passed the limit on how much one review looks at")
    if point is None:
        if band is not None:
            evidence["contact_band_at_mm"] = [round(float(v), 4) for v in band]
            return [Finding("warn", "assembly_collision_unchecked",
                            "placed bounding boxes overlap and the solids meet within the "
                            f"{CONTACT_EPS_MM:g} mm contact band, so the overlap cannot be "
                            "told from contact at this resolution; it is reported as "
                            "unchecked, not as clearance", pair, evidence)]
        if max(int(part.info.get("shell_count") or 1) for part in (a, b)) > 1:
            # Where two shells of one file overlap, a point inside both
            # counts as outside, so finding nothing proves nothing.
            return unchecked("a file with more than one shell may overlap itself")
        return [Finding("info", "assembly_no_collision",
                        "placed bounding boxes overlap but the placed solids do not "
                        "interpenetrate (contact or clearance only)", pair, evidence)]
    evidence["interpenetration_at_mm"] = [round(float(v), 4) for v in point]
    evidence["overlap_mm"] = overlap
    return [Finding("fail", "assembly_collision",
                    "the placed parts interpenetrate: their placed volumes overlap",
                    pair, evidence)]


def _mirror_pairs(parts: list[PartReport]):
    """(left/right pairs by name, parts whose partner is ambiguous).

    Numbers and separators are ignored first, because export prefixes differ between the
    two sides (``02_RIGHT``, ``03_LEFT``); with several pairs of one name
    the numbers tell them apart.
    """
    sides: dict[str, dict[str, list[PartReport]]] = {}
    for part in parts:
        stem = Path(part.name.upper()).stem
        side = next((side for side in ("LEFT", "RIGHT") if side in stem), None)
        if side and part.role == "structural":
            name = stem.replace(side, "#")
            key = "".join(ch for ch in name if ch.isalpha() or ch == "#")
            sides.setdefault(key, {}).setdefault(side, []).append((name, part))
    pairs, unpaired = [], []
    for group in sides.values():
        lefts, rights = group.get("LEFT", []), group.get("RIGHT", [])
        if not lefts or not rights:
            continue
        if len(lefts) == len(rights) == 1:
            pairs.append((lefts[0][1], rights[0][1]))
            continue
        for name in sorted({name for name, _part in lefts + rights}):
            left = [part for key, part in lefts if key == name]
            right = [part for key, part in rights if key == name]
            if len(left) == len(right) == 1:
                pairs.append((left[0], right[0]))
            else:
                unpaired += left + right
    return pairs, unpaired


# ------------------------------------------- colors, materials and purge (#2337)

def _printer_filament_capacity(cfg: dict | None) -> tuple[int | None, str]:
    """Return ``(max_filaments, unit_word)`` for the target printer, or ``(None, "")``."""
    printer = (cfg or {}).get("printer") or {}
    model_key = printer.get("model")
    if model_key:
        from .. import printers
        from ..printers.base import merge_settings
        try:
            model = printers.MODELS[model_key]
            merged = merge_settings(model.defaults(), cfg or {})
            adapter = printers.get(model_key, merged)
            limit = int(adapter.slot_count)
        except (KeyError, ValueError, RuntimeError) as exc:
            logger.debug("could not resolve printer adapter %r for filament capacity: %r",
                         model_key, exc)
        else:
            if limit == 1:
                unit = "filament"
            elif adapter.color_system in ("multi_tool", "shared_tool"):
                unit = "heads"
            else:
                unit = "slots"
            return limit, unit
    raw_tools = printer.get("tool_count")
    raw_slots = printer.get("filament_slots")
    if raw_tools is not None or raw_slots is not None:
        tools = int(raw_tools or 1)
        slots = int(raw_slots or 1)
        if tools > 1:
            return tools, "heads"
        limit = max(slots, tools)
        return limit, ("filament" if limit == 1 else "slots")
    return None, ""


def _loaded_materials(hardware_state: Any, hardware_state_error: str | None) -> list[str] | None:
    """Loaded filament materials from a hardware record, or None when missing/unreadable."""
    if hardware_state_error:
        return None
    if not isinstance(hardware_state, dict):
        return None
    if "filament_slots" not in hardware_state and "spool" not in hardware_state:
        return None
    loaded: list[str] = []
    slots = hardware_state.get("filament_slots")
    if isinstance(slots, dict):
        for row in slots.values():
            if not isinstance(row, dict) or row.get("empty"):
                continue
            mat = row.get("material")
            if isinstance(mat, str) and mat.strip():
                loaded.append(mat.strip())
    spool = hardware_state.get("spool")
    if isinstance(spool, dict) and not spool.get("empty"):
        mat = spool.get("material")
        if isinstance(mat, str) and mat.strip():
            loaded.append(mat.strip())
    return _dedupe_words(loaded)


def _part_xy_hull(part: PartReport) -> list[tuple[float, float]]:
    if part.path:
        try:
            from .geometry_layout import _xy_hull
            from .orca_adapter import read_stl_triangles
            hull = _xy_hull(read_stl_triangles(Path(part.path)))
            if hull:
                return hull
        except (OSError, ValueError, RuntimeError) as exc:
            logger.debug("could not read XY hull of %s for prime tower check: %r", part.name, exc)
    dx, dy, _dz = part.dims
    return [(0.0, 0.0), (dx, 0.0), (dx, dy), (0.0, dy)]


def _prime_tower_fits(part: PartReport, bed: tuple[float, ...], cfg: dict | None) -> bool:
    """Whether ``part`` and a prime tower fit together on ``bed``."""
    from . import design_options, orca_adapter, plate_merge, split_fit
    from .split_fit import _rotate_hull_xy, lay_flat_yaw

    cfg_dict = cfg or {}
    layout = cfg_dict.get("layout") or {}
    tower_cfg = cfg_dict.get("prime_tower") or {}
    tower_mm = float(tower_cfg.get("size_mm", plate_merge.TOWER_MM))
    tower_gap_mm = float(tower_cfg.get("part_clearance_mm", plate_merge.TOWER_CLEARANCE_MM))
    spacing = float(layout.get("merge_spacing_mm", plate_merge.SPACING_MM))
    edge = float(layout.get("single_copy_edge_mm", orca_adapter.SINGLE_COPY_EDGE_MM))
    decl = part.print_decl or {}
    feature = float(decl.get("brim_mm") or 0.0) + (
        design_options.SUPPORT_ALLOWANCE_MM if decl.get("supports") == "slicer" else 0.0)
    grown = max(0.0, tower_gap_mm - spacing - 2 * feature)
    side = tower_mm + 2 * grown
    tower_hull = [(0.0, 0.0), (side, 0.0), (side, side), (0.0, side)]

    model_key = (cfg_dict.get("printer") or {}).get("model")
    exclusions: list[tuple[float, float, float, float]] = []
    if model_key:
        try:
            exclusions = split_fit._declared_exclusions({"printer_model": model_key})
        except RuntimeError as exc:
            logger.debug("could not read bed exclusions for %r during prime tower check: %r",
                         model_key, exc)
            exclusions = []

    hull = _part_xy_hull(part)
    laid = lay_flat_yaw(hull)
    yaws = [0.0, 90.0, *([laid[0], laid[0] + 90.0] if laid and laid[0] >= 0.01 else [])]
    bed_xy = (float(bed[0]), float(bed[1]))
    for yaw in yaws:
        rotated = _rotate_hull_xy(hull, yaw)
        hulls = {"part": rotated, "tower": tower_hull}
        if plate_merge.pack_polygon(hulls, bed_xy, spacing=spacing, edge=edge,
                                    exclusions=exclusions, feature=feature,
                                    max_nodes=design_options.PACK_NODES) is not None:
            return True
    return False


def check_materials_and_purge(
    parts: list[PartReport],
    *,
    bed_mm: Iterable[float],
    cfg: dict | None = None,
    hardware_state: dict | None = None,
    hardware_state_error: str | None = None,
) -> tuple[list[Finding], str | None]:
    """Check declared colors, materials and prime tower fit for printable parts (#2337).

    Returns ``(findings, materials_not_checked_note)``. When no printable part
    declares any color or material, returns ``([], None)`` so the review and
    its default ``NOT_CHECKED["materials"]`` text are unchanged.
    """
    printable = [p for p in parts if p.role != "reference"]
    declared_parts = []
    for part in printable:
        decl = part.print_decl or _normalize_print_declaration(None)
        if decl["colors"] or decl["materials"]:
            declared_parts.append((part, decl))
    if not declared_parts:
        return [], None

    from . import plate_merge, printer_state

    bed = tuple(float(v) for v in bed_mm)
    findings: list[Finding] = []
    unchecked: list[str] = []

    limit, unit = _printer_filament_capacity(cfg)
    if limit is None:
        unchecked.append("printer filament capacity (not checked: no target printer configured)")

    any_materials = any(decl["materials"] for _part, decl in declared_parts)
    loaded = _loaded_materials(hardware_state, hardware_state_error) if any_materials else []
    if any_materials and loaded is None:
        unchecked.append("whether declared materials are loaded on the printer "
                         "(not checked: hardware record missing or unreadable)")

    unknown_temp_materials = False
    tol = printer_state.MULTICOLOR_TEMPERATURE_TOLERANCE_C
    tower_mm = float(((cfg or {}).get("prime_tower") or {}).get("size_mm", plate_merge.TOWER_MM))

    for part, decl in declared_parts:
        colors = decl["colors"]
        materials = decl["materials"]
        needed = max(len(colors), len(materials))

        # 1. Too many filaments for the target printer.
        if limit is not None and needed > limit:
            if limit == 1:
                msg = (f"needs {needed} filaments at once, but this printer can only use "
                       f"{limit} filament")
            else:
                msg = f"needs {needed} filaments at once, but this printer has {limit} {unit}"
            findings.append(Finding(
                "fail", "too_many_filaments", msg, part.name,
                {"needed": needed, "limit": limit, "unit": unit,
                 "colors": colors, "materials": materials}))

        # 2. Declared material not loaded on the printer.
        if loaded is not None:
            for mat in materials:
                if not any(printer_state.same_material(have, mat) for have in loaded):
                    findings.append(Finding(
                        "warn", "material_not_loaded",
                        f"declared material {mat} is not loaded on the printer",
                        part.name, {"material": mat, "loaded": loaded}))

        # 3. Incompatible mixed materials in one part.
        if len(materials) >= 2:
            resolved: dict[str, dict[str, float]] = {}
            for mat in materials:
                try:
                    _family, temps, _sources = printer_state.resolve_material_temperatures(
                        mat, {}, config=cfg)
                    resolved[mat] = {"nozzle": float(temps["nozzle"]), "bed": float(temps["bed"])}
                except ValueError:
                    unknown_temp_materials = True
            if len(resolved) >= 2:
                nozzles = [t["nozzle"] for t in resolved.values()]
                beds = [t["bed"] for t in resolved.values()]
                nozzle_spread = max(nozzles) - min(nozzles)
                bed_spread = max(beds) - min(beds)
                if nozzle_spread > tol or bed_spread > tol:
                    detail = ", ".join(
                        f"{m} (nozzle {t['nozzle']:g} °C, bed {t['bed']:g} °C)"
                        for m, t in resolved.items())
                    diffs = []
                    if nozzle_spread > tol:
                        diffs.append(f"nozzle differs by {nozzle_spread:g} °C")
                    if bed_spread > tol:
                        diffs.append(f"bed differs by {bed_spread:g} °C")
                    findings.append(Finding(
                        "warn", "incompatible_materials",
                        f"mixes materials with incompatible temperatures: {detail} "
                        f"({', '.join(diffs)})",
                        part.name,
                        {"materials": list(resolved), "temperatures_c": resolved,
                         "nozzle_spread_c": nozzle_spread, "bed_spread_c": bed_spread,
                         "tolerance_c": tol}))

        # 4. Prime tower need and bed fit next to the part.
        if needed > 1:
            if not (len(bed) >= 2 and math.isfinite(bed[0]) and math.isfinite(bed[1])):
                findings.append(Finding(
                    "warn", "prime_tower_unchecked",
                    f"needs a prime tower ({tower_mm:g} mm), but the bed size is not configured "
                    "so fit next to the part was not checked (purge amount is not known until "
                    "slicing)",
                    part.name,
                    {"tower_mm": tower_mm, "fits": None, "purge": "not known until slicing"}))
            elif _prime_tower_fits(part, bed, cfg):
                findings.append(Finding(
                    "info", "prime_tower_needed",
                    f"needs a prime tower ({tower_mm:g} mm); it fits next to the part on the bed "
                    "(purge amount is not known until slicing)",
                    part.name,
                    {"tower_mm": tower_mm, "fits": True, "purge": "not known until slicing"}))
            else:
                findings.append(Finding(
                    "warn", "prime_tower_no_room",
                    f"needs a prime tower ({tower_mm:g} mm), which does not fit next to the part "
                    "on the bed (purge amount is not known until slicing)",
                    part.name,
                    {"tower_mm": tower_mm, "fits": False, "purge": "not known until slicing"}))

    if unknown_temp_materials:
        unchecked.append("temperatures for unrecognized declared materials")
    unchecked.append("color matching")
    unchecked.append("purge amount (not known until slicing)")
    return findings, ", ".join(unchecked)


# ---------------------------------- exclusions, plate packing & orientation (#2333)

def _resolve_exclusions(cfg: dict | None, exclusions=None) -> list[tuple[float, float, float, float]]:
    if exclusions is not None:
        return [tuple(float(v) for v in z) for z in exclusions]  # type: ignore[misc]
    model_key = ((cfg or {}).get("printer") or {}).get("model")
    if not model_key:
        return []
    from . import split_fit
    try:
        return split_fit._declared_exclusions({"printer_model": model_key})
    except RuntimeError as exc:
        logger.debug("could not resolve bed exclusions for %r: %r", model_key, exc)
        return []


def _bed_params(bed: tuple[float, ...], cfg: dict | None,
                zones: list[tuple[float, float, float, float]]) -> dict[str, Any]:
    from . import orca_adapter, plate_merge
    cfg_dict = cfg or {}
    layout = cfg_dict.get("layout") or {}
    tower = cfg_dict.get("prime_tower") or {}
    single_edge = float(layout.get("single_copy_edge_mm", orca_adapter.SINGLE_COPY_EDGE_MM))
    return {
        "xy": (float(bed[0]), float(bed[1])),
        "z": float(bed[2]) if len(bed) > 2 else math.inf,
        "exclusions": zones,
        "single_edge": single_edge,
        "edge": max(single_edge, float(layout.get("merge_edge_margin_mm",
                                                  plate_merge.EDGE_MARGIN_MM))),
        "spacing": float(layout.get("merge_spacing_mm", plate_merge.SPACING_MM)),
        "skirt": 0.0,
        "own_skirts": False,
        "skirt_problem": "",
        "tower": float(tower.get("size_mm", plate_merge.TOWER_MM)),
        "tower_gap": float(tower.get("part_clearance_mm", plate_merge.TOWER_CLEARANCE_MM)),
    }


def _can_place_clear(hull, bed_xy: tuple[float, float], bed_info: dict[str, Any], *,
                     feature: float, needs_tower: bool,
                     zones: list[tuple[float, float, float, float]]) -> bool:
    from . import design_options, plate_merge
    from .split_fit import _rotate_hull_xy, lay_flat_yaw

    spacing = bed_info["spacing"]
    edge = bed_info["single_edge"]
    tower_hull = None
    if needs_tower:
        grown = max(0.0, bed_info["tower_gap"] - spacing - 2 * feature)
        side = bed_info["tower"] + 2 * grown
        tower_hull = [(0.0, 0.0), (side, 0.0), (side, side), (0.0, side)]
    laid = lay_flat_yaw(hull)
    yaws = [0.0, 90.0, *([laid[0], laid[0] + 90.0] if laid and laid[0] >= 0.01 else [])]
    for yaw in yaws:
        hulls: dict[Any, Any] = {"part": _rotate_hull_xy(hull, yaw)}
        if tower_hull is not None:
            hulls["tower"] = tower_hull
        if plate_merge.pack_polygon(hulls, bed_xy, spacing=spacing, edge=edge,
                                    exclusions=zones, feature=feature,
                                    max_nodes=design_options.PACK_NODES) is not None:
            return True
    return False


def _format_zones(zones: list[tuple[float, float, float, float]]) -> str:
    return ", ".join(f"[{z[0]:g}, {z[1]:g}] to [{z[2]:g}, {z[3]:g}] mm" for z in zones)


def _blocking_zones(hull, bed_xy: tuple[float, float], bed_info: dict[str, Any], *,
                    feature: float, needs_tower: bool,
                    zones: list[tuple[float, float, float, float]]) -> list[tuple[float, float, float, float]]:
    single = [z for z in zones if not _can_place_clear(
        hull, bed_xy, bed_info, feature=feature, needs_tower=needs_tower, zones=[z])]
    return single if single else zones


def check_exclusion_clearance(
    parts: list[PartReport],
    *,
    bed_mm: Iterable[float],
    cfg: dict | None = None,
    exclusions=None,
    plate_plan: dict | None = None,
) -> list[Finding]:
    """Check whether each printable part with its brim, prime tower, or support room clears exclusions."""
    from . import design_options

    bed = tuple(float(v) for v in bed_mm)
    if len(bed) < 2 or not (math.isfinite(bed[0]) and math.isfinite(bed[1])):
        return []
    zones = _resolve_exclusions(cfg, exclusions)
    if not zones:
        return []
    bed_xy = (bed[0], bed[1])
    bed_info = _bed_params(bed, cfg, zones)
    plan_hulls = ((plate_plan or {}).get("footprints") or {}).get("part_hulls") or {}
    findings: list[Finding] = []

    for part in parts:
        if part.role == "reference":
            continue
        decl = part.print_decl or {}
        brim_mm = float(decl.get("brim_mm") or 0.0)
        needs_tower = (len(decl.get("colors") or ()) > 1 or len(decl.get("materials") or ()) > 1
                       or bool(decl.get("prime_tower")))
        supports_slicer = decl.get("supports") == "slicer"
        measured_hull = _norm_hull(decl.get("measured_hull") or plan_hulls.get(part.name))
        support_assumed = supports_slicer and measured_hull is None

        base_hull = measured_hull if measured_hull is not None else _part_xy_hull(part)
        base_feature = 0.0 if measured_hull is not None else brim_mm
        if not _can_place_clear(base_hull, bed_xy, bed_info, feature=base_feature,
                                needs_tower=needs_tower, zones=[]):
            continue
        if not _can_place_clear(base_hull, bed_xy, bed_info, feature=base_feature,
                                needs_tower=needs_tower, zones=zones):
            blocking = _blocking_zones(base_hull, bed_xy, bed_info, feature=base_feature,
                                       needs_tower=needs_tower, zones=zones)
            if measured_hull is not None:
                what = "measured support room and prime tower" if needs_tower else "measured support room"
            elif brim_mm > 0 and needs_tower:
                what = "brim and prime tower"
            elif brim_mm > 0:
                what = "brim"
            elif needs_tower:
                what = "prime tower"
            else:
                what = "footprint"
            findings.append(Finding(
                "fail", "exclusion_zone_blocked",
                f"with its {what} cannot be placed on the bed clear of exclusion zone "
                f"{_format_zones(blocking)}",
                part.name,
                {"zones": [list(z) for z in blocking], "brim_mm": brim_mm,
                 "prime_tower": needs_tower,
                 "support_mode": "measured" if measured_hull is not None else "none"}))
            continue

        if support_assumed:
            assumed_feature = brim_mm + design_options.SUPPORT_ALLOWANCE_MM
            if not _can_place_clear(base_hull, bed_xy, bed_info, feature=assumed_feature,
                                    needs_tower=needs_tower, zones=zones):
                blocking = _blocking_zones(base_hull, bed_xy, bed_info, feature=assumed_feature,
                                           needs_tower=needs_tower, zones=zones)
                findings.append(Finding(
                    "warn", "exclusion_zone_assumed_support",
                    f"with the assumed {design_options.SUPPORT_ALLOWANCE_MM:g} mm support room "
                    f"cannot be placed clear of exclusion zone {_format_zones(blocking)} "
                    "(assumed support room only, not measured)",
                    part.name,
                    {"zones": [list(z) for z in blocking],
                     "support_allowance_mm": design_options.SUPPORT_ALLOWANCE_MM,
                     "assumed": True}))
    return findings


def _plan_part_entry(index: int, part: PartReport, plan_hulls: dict) -> dict[str, Any]:
    decl = part.print_decl or {}
    measured = _norm_hull(decl.get("measured_hull") or plan_hulls.get(part.name))
    p_info = {
        "brim_mm": float(decl.get("brim_mm") or 0.0),
        "supports": decl.get("supports") or "",
        "colors": list(decl.get("colors") or ()),
        "materials": list(decl.get("materials") or ()),
        # The declared print order names parts by their number in the design, which the
        # review does not have, so its own plate count leaves the order out.
        "after": [],
    }
    if decl.get("material"):
        p_info["material"] = decl["material"]
    entry: dict[str, Any] = {
        "index": index,
        "name": part.name,
        "hull": _part_xy_hull(part),
        "dims": part.dims,
        "print": p_info,
    }
    if measured is not None:
        entry["measured_hull"] = measured
    return entry


def check_plate_packing(
    parts: list[PartReport],
    *,
    bed_mm: Iterable[float],
    cfg: dict | None = None,
    exclusions=None,
    plate_plan: dict | None = None,
    print_together=None,
) -> list[Finding]:
    """Report provisional plate counts and fail only when parts declared to print together cannot."""
    from . import design_options

    printable = [p for p in parts if p.role != "reference"]
    bed = tuple(float(v) for v in bed_mm)
    if len(printable) < 2 or len(bed) < 2 or not (math.isfinite(bed[0]) and math.isfinite(bed[1])):
        return []

    zones = _resolve_exclusions(cfg, exclusions)
    bed_info = _bed_params(bed, cfg, zones)
    plan_hulls = ((plate_plan or {}).get("footprints") or {}).get("part_hulls") or {}
    part_entries = {p.name: _plan_part_entry(idx, p, plan_hulls)
                    for idx, p in enumerate(printable, 1)}

    # The part plan names its plates' parts by file, as this review does.
    plate_groups = None
    if isinstance(plate_plan, dict) and plate_plan.get("chosen_plate_files"):
        plate_groups = [[str(name) for name in plate]
                        for plate in plate_plan["chosen_plate_files"]]
    if plate_groups is None:
        plates, plate_problem = design_options.plan_plates(list(part_entries.values()), bed_info)
        if plate_problem or not plates:
            return []
        plate_groups = [[p["name"] for p in plate["parts"]] for plate in plates]

    n_plates = len(plate_groups)
    plate_word = "plate" if n_plates == 1 else "plates"
    findings = [Finding(
        "info", "plate_packing",
        f"provisional plate plan needs {n_plates} {plate_word} for the {len(printable)} printable parts",
        None,
        {"plates": n_plates, "parts": len(printable), "plate_groups": plate_groups})]

    groups: list[list[str]] = []
    if print_together is True:
        groups.append([p.name for p in printable])
    elif isinstance(print_together, (list, tuple)):
        for raw in print_together:
            if isinstance(raw, (list, tuple)):
                names = [str(n) for n in raw if str(n) in part_entries]
                if len(names) >= 2:
                    groups.append(names)
    for raw in (plate_plan or {}).get("print_together") or ():
        if isinstance(raw, (list, tuple)):
            names = [str(n) for n in raw if str(n) in part_entries]
            if len(names) >= 2 and names not in groups:
                groups.append(names)
    flagged = [p.name for p in printable if (p.print_decl or {}).get("print_together")]
    if len(flagged) >= 2 and flagged not in groups:
        groups.append(flagged)

    for group in groups:
        group_set = set(group)
        if any(group_set.issubset(plate) for plate in plate_groups):
            continue
        sub_entries = [part_entries[name] for name in group]
        sub_plates, sub_problem = design_options.plan_plates(sub_entries, bed_info)
        if sub_plates and len(sub_plates) == 1:
            # The plan split them to make room for other parts; alone they share a plate.
            continue
        needed = len(sub_plates) if sub_plates else max(2, n_plates)
        why = sub_problem if sub_problem else f"they need {needed} plates and cannot fit on one plate together"
        findings.append(Finding(
            "fail", "cannot_print_together",
            f"declared to print together ({', '.join(group)}), but {why}",
            None,
            {"parts": group, "plates": needed}))
    return findings


def _tri_normal_and_area(tri) -> tuple[tuple[float, float, float], float]:
    n = _cross(_sub(tri[1], tri[0]), _sub(tri[2], tri[0]))
    length = math.sqrt(_dot(n, n))
    if length <= 1e-12:
        return (0.0, 0.0, 0.0), 0.0
    return (n[0] / length, n[1] / length, n[2] / length), 0.5 * length


def _overhang_stats(tris) -> tuple[int, float]:
    faces, area_sum = 0, 0.0
    for tri in tris:
        if min(v[2] for v in tri) <= 0.5:
            continue
        n, area = _tri_normal_and_area(tri)
        if n[2] < -0.7071 and area > 0.0:
            faces += 1
            area_sum += area
    return faces, area_sum


def _sideways_holes(tris) -> list[dict[str, Any]]:
    try:
        solid = _Solid(tris, _Work(MAX_PAIR_WORK))
    except _WorkLimit:
        return []
    lo, hi = solid.bounds
    found: list[dict[str, Any]] = []
    for axis in (0, 1):
        u, v = 1 - axis, 2
        candidates = []
        for idx, tri in enumerate(tris):
            n, area = _tri_normal_and_area(tri)
            if area <= 1e-9 or abs(n[axis]) >= 0.25:
                continue
            cx = (tri[0][0] + tri[1][0] + tri[2][0]) / 3.0
            cy = (tri[0][1] + tri[1][1] + tri[2][1]) / 3.0
            cz = (tri[0][2] + tri[1][2] + tri[2][2]) / 3.0
            c = (cx, cy, cz)
            if (lo[u] + 0.2 < c[u] < hi[u] - 0.2) and (lo[v] + 0.2 < c[v] < hi[v] - 0.2):
                candidates.append((idx, tri, n, c))
        if not candidates:
            continue
        vmap: dict[tuple[float, float, float], list[int]] = {}
        by_idx = {}
        for pos, (_idx, tri, n, c) in enumerate(candidates):
            by_idx[pos] = (tri, n, c)
            for pt in tri:
                key = (round(pt[0], 3), round(pt[1], 3), round(pt[2], 3))
                vmap.setdefault(key, []).append(pos)
        seen: set[int] = set()
        for pos in range(len(candidates)):
            if pos in seen:
                continue
            stack = [pos]
            comp = []
            seen.add(pos)
            while stack:
                cur = stack.pop()
                comp.append(cur)
                for pt in by_idx[cur][0]:
                    key = (round(pt[0], 3), round(pt[1], 3), round(pt[2], 3))
                    for nxt in vmap.get(key, ()):
                        if nxt not in seen:
                            seen.add(nxt)
                            stack.append(nxt)
            norms = [by_idx[i][1] for i in comp]
            if not (any(n[u] > 0.3 for n in norms) and any(n[u] < -0.3 for n in norms)
                    and any(n[v] > 0.3 for n in norms) and any(n[v] < -0.3 for n in norms)):
                continue
            pts = [pt for i in comp for pt in by_idx[i][0]]
            cu = (min(p[u] for p in pts) + max(p[u] for p in pts)) / 2.0
            cv = (min(p[v] for p in pts) + max(p[v] for p in pts)) / 2.0
            ca = (min(p[axis] for p in pts) + max(p[axis] for p in pts)) / 2.0
            inward = 0.0
            for i in comp:
                _tri, n, c = by_idx[i]
                inward += (cu - c[u]) * n[u] + (cv - c[v]) * n[v]
            if inward <= 0.0:
                continue
            probe = [0.0, 0.0, 0.0]
            probe[axis], probe[u], probe[v] = ca, cu, cv
            if solid._inside_state(tuple(probe)) != 0:
                continue
            found.append({
                "axis": "X" if axis == 0 else "Y",
                "width_mm": round(max(p[u] for p in pts) - min(p[u] for p in pts), 2),
                "height_mm": round(max(p[v] for p in pts) - min(p[v] for p in pts), 2),
            })
    return found


def check_print_orientation(part: PartReport) -> list[Finding]:
    """Warn on sideways holes and overhangs caused by a declared print orientation."""
    if part.role == "reference" or part.print_orientation is None or not part.path:
        return []
    if not _closed(part.info) or int(part.info.get("faces") or 0) > MAX_PAIR_TRIANGLES:
        return []
    from .orca_adapter import read_stl_triangles
    try:
        raw_tris = read_stl_triangles(Path(part.path))
    except (OSError, ValueError, RuntimeError) as exc:
        logger.debug("could not read %s for orientation check: %r", part.name, exc)
        return []
    if not raw_tris:
        return []

    rot = part.print_orientation
    rows = _rotation_rows(rot)

    def _shift_z0(tris):
        min_z = min(pt[2] for tri in tris for pt in tri)
        return [[(pt[0], pt[1], pt[2] - min_z) for pt in tri] for tri in tris]

    def _rot_pt(pt):
        return (
            rows[0][0] * pt[0] + rows[0][1] * pt[1] + rows[0][2] * pt[2],
            rows[1][0] * pt[0] + rows[1][1] * pt[1] + rows[1][2] * pt[2],
            rows[2][0] * pt[0] + rows[2][1] * pt[1] + rows[2][2] * pt[2],
        )

    orig_tris = _shift_z0(raw_tris)
    rotated_tris = _shift_z0([[_rot_pt(pt) for pt in tri] for tri in raw_tris])
    findings: list[Finding] = []

    holes = _sideways_holes(rotated_tris)
    if holes:
        desc = ", ".join(f"{h['axis']} axis {h['width_mm']:g}x{h['height_mm']:g} mm" for h in holes)
        findings.append(Finding(
            "warn", "orientation_side_hole",
            f"in the declared print orientation, {len(holes)} hole(s) lie on their side ({desc}) "
            "and may droop or need support",
            part.name,
            {"holes": holes, "orientation_deg": list(rot)}))

    after_faces, after_area = _overhang_stats(rotated_tris)
    if any(abs(a) > 1e-6 for a in rot):
        _before_faces, before_area = _overhang_stats(orig_tris)
        if after_area >= 4.0 and after_area > before_area + 4.0:
            added = after_area - before_area
            findings.append(Finding(
                "warn", "orientation_support_needed",
                f"the declared print orientation creates {added:.1f} mm² of new downward overhang "
                f"({after_faces} face(s)) that may need support",
                part.name,
                {"overhang_faces": after_faces, "overhang_area_mm2": round(after_area, 2),
                 "added_area_mm2": round(added, 2), "orientation_deg": list(rot)}))
    elif after_area >= 4.0:
        findings.append(Finding(
            "warn", "orientation_support_needed",
            f"the declared print orientation leaves {after_area:.1f} mm² of downward overhang "
            f"({after_faces} face(s)) that may need support",
            part.name,
            {"overhang_faces": after_faces, "overhang_area_mm2": round(after_area, 2),
             "orientation_deg": list(rot)}))
    return findings


def review(stl_paths: Iterable[Path | str], *, bed_mm: Iterable[float], rack_units: int | None = None,
           min_margin_mm: float = DEFAULT_MIN_MARGIN_MM, min_structural: int = 2,
           declarations: dict | None = None, project: dict | None = None,
           cfg: dict | None = None, hardware_state: dict | None = None,
           hardware_state_error: str | None = None, exclusions=None,
           plate_plan: dict | None = None, print_together=None) -> list[Finding]:
    """Every check over a project's exported STLs, fails first.

    ``declarations`` maps a file name (or an exact path) to that part's
    manifest declaration (``role`` / ``assembly_transform``); ``project``
    is a whole project_v1 manifest, matched to the files by
    :func:`declarations_from_project`. An explicit ``declarations`` entry
    wins over the manifest for the same part. A manifest of another schema
    or with a repeated component id, and a declaration for a file that is
    not reviewed, raise: they would otherwise be judged as undeclared. The
    findings do not depend on the order of ``stl_paths``.
    """
    bed = tuple(bed_mm)
    paths = [Path(p) for p in stl_paths]
    components: list[dict | None] = [None] * len(paths)
    findings: list[Finding] = []
    if project is not None:
        _validate_project(project)
        components, missing = _match_components(project, paths)
        findings += [Finding("warn", "component_not_reviewed",
                             "the project lists this part, but no exported file was reviewed "
                             "for it", name) for name in sorted(missing)]
    declared = [_declaration(component) for component in components]
    for key, declaration in (declarations or {}).items():
        match = [i for i, p in enumerate(paths) if str(p) == str(key) or p.name == str(key)]
        if not match:
            raise ValueError(f"a declaration names {key}, which is not one of the reviewed files")
        if len({str(paths[i]) for i in match}) > 1:
            raise ValueError(f"a declaration names {key}, which is the name of several files; "
                             "use the path")
        for i in match:
            declared[i] = declaration
    parts: list[PartReport] = []
    unreadable: list[str] = []
    for p, component, declaration in zip(paths, components, declared):
        # A bad declaration is the caller's error and raises, as before. A
        # file that is missing or is not an STL is a finding about that
        # part, so the rest of the project is still measured.
        _validate_declaration(declaration, p.name)
        try:
            size = p.stat().st_size
            if size > MAX_PART_BYTES:
                unreadable.append(p.name)
                findings.append(Finding(
                    "fail", "part_too_large",
                    f"the exported STL is over the {MAX_PART_BYTES // 2 ** 20} MiB one review "
                    "reads, so nothing about this part was checked", p.name, {"bytes": size}))
                continue
            part = describe_part(p, declaration=declaration)
            part.optional = bool(component) and component.get("required") is False
            parts.append(part)
        except Exception as exc:
            unreadable.append(p.name)
            findings.append(Finding(
                "fail", "unreadable_stl",
                "the exported STL is missing or could not be read as a mesh, so nothing "
                "about this part was checked", p.name,
                {"exists": p.is_file(), "error": type(exc).__name__}))
    parts.sort(key=lambda part: (part.name, part.path))
    for part in parts:
        findings += check_part(part)
        if part.role != "reference":
            findings += check_bed_fit(part, bed, min_margin_mm)
        if part.declared_role == "rack_ear":
            # Declared ears are checked because they were declared, at any height.
            if rack_units:
                findings += check_rack_ear(part, rack_units)
            else:
                findings.append(Finding(
                    "warn", "rack_ear_unchecked",
                    "declared a rack ear, but no rack size was supplied, so its panel "
                    "clearance was not checked", part.name,
                    {"declared_role": "rack_ear"}))
        elif (part.role_source == "inferred" and rack_units and part.role == "structural"
              and _rack_height(part) >= rack_units * RACK_UNIT_MM * 0.5):
            # Undeclared parts that span most of the rack height are
            # still presumed ears/brackets, as before declarations existed.
            findings += check_rack_ear(part, rack_units)
        if part.role == "reference":
            findings.append(Finding("info", "reference_not_printable",
                                    "reference geometry: never offered for printing", part.name))
    pairs, unpaired = _mirror_pairs(parts)
    for left, right in pairs:
        findings += check_mirrored_pair(left, right)
    for part in unpaired:
        findings.append(Finding("warn", "mirror_unchecked",
                                "named left or right, but which part it mirrors is not clear from "
                                "the names, so it was not compared", part.name))
    if not unreadable:
        # A part that could not be read has no role to count: its own
        # failure already blocks, and a count without it would be a guess.
        findings += check_project_shape(parts, min_structural)
    placed = [p for p in parts if p.transform is not None]
    unplaced = [p for p in parts if p.transform is None]
    for part in placed:
        lo, hi = part.placed_bounds
        findings.append(Finding("info", "assembly_placement",
                                "placed in the assembly by its declared transform", part.name,
                                {"placed_bounds_mm": [[round(float(v), 4) for v in lo],
                                                      [round(float(v), 4) for v in hi]],
                                 "transform": part.transform}))
    if placed and unplaced:
        findings.append(Finding("warn", "assembly_placement_partial",
                                "only some parts declare an assembly placement; transforms "
                                "and collisions were checked only among the placed parts",
                                None, {"placed": [p.name for p in placed],
                                       "unplaced": [p.name for p in unplaced]}))
    work = _Work(MAX_PAIR_WORK)
    for part in parts:
        if part.snaps:
            findings += check_declared_snaps(part, work)
    for i, a in enumerate(placed):
        for b in placed[i + 1:]:
            findings += check_assembly_collision(a, b, work)
    already_limited = any(
        f.code == "assembly_collision_unchecked"
        and ("passed the limit" in f.message or "more than" in f.message)
        for f in findings
    )
    findings += check_covered_openings(placed, work, already_limited=already_limited)
    materials_note = None
    if parts:
        material_findings, materials_note = check_materials_and_purge(
            parts, bed_mm=bed, cfg=cfg, hardware_state=hardware_state,
            hardware_state_error=hardware_state_error)
        findings += material_findings
        findings += check_exclusion_clearance(
            parts, bed_mm=bed, cfg=cfg, exclusions=exclusions, plate_plan=plate_plan)
        findings += check_plate_packing(
            parts, bed_mm=bed, cfg=cfg, exclusions=exclusions, plate_plan=plate_plan,
            print_together=print_together if print_together is not None
            else (project or {}).get("print_together"))
        for part in parts:
            findings += check_print_orientation(part)
    findings += [Finding("info", "not_checked",
                         (materials_note if aspect == "materials" and materials_note is not None
                          else text), None, {"aspect": aspect})
                 for aspect, text in NOT_CHECKED.items()]
    order = {"fail": 0, "warn": 1, "info": 2}
    return sorted(findings, key=lambda f: (order[f.level], f.part or "", f.code))


# ------------------------------------------------ declared snaps & covered openings (#2336)

def snap_strain_limit(material: str | None) -> tuple[float, str, str]:
    """(limit_decimal, source_text, material_label) for a declared snap's material."""
    if not material:
        limit, source = _SNAP_DEFAULT_LIMIT
        return limit, source, "undeclared material"
    from .printer_state import material_family
    family = material_family(str(material))
    if family.endswith(("-CF", "-GF", "-CARBONFIBER", "-GLASSFIBER")):
        limit, source = _SNAP_REINFORCED_LIMIT
        return limit, source, family
    aliases = {"NYLON": "PA", "POLYAMIDE": "PA", "FLEXIBLE": "TPU"}
    base = aliases.get(family, family)
    if base in SNAP_STRAIN_LIMITS:
        limit, source = SNAP_STRAIN_LIMITS[base]
        return limit, source, base
    limit, _default_src = _SNAP_DEFAULT_LIMIT
    return limit, (f"conservative PLA baseline (1.5%, Covestro/BASF snap-fit formula; "
                   f"no specific limit for {material})"), str(material)


def _triangle_centroid(tri):
    return tuple((tri[0][i] + tri[1][i] + tri[2][i]) / 3.0 for i in range(3))


# What snap_geometry_problem returns when no wall of the part could be measured. That is
# not a match: the design model is asked again, and the review says the snap is unchecked.
SNAP_UNMEASURED = ("no wall thickness could be measured on the part, so the declared snap "
                   "could not be checked against it")


def snap_geometry_problem(stl_path: Path | str, snap: dict, *,
                          work: _Work | None = None) -> str:
    """Return why a declared snap does not match the part's geometry, or ''.

    ``SNAP_UNMEASURED`` is returned when the part gave nothing to compare with.
    """
    from .orca_adapter import read_stl_triangles
    from .projects import validate_snap_declaration

    snap = validate_snap_declaration(snap)
    length_mm = snap["length_mm"]
    thickness_mm = snap["thickness_mm"]
    triangles = read_stl_triangles(Path(stl_path))
    if not triangles:
        return "the part has no triangles to check the declared snap against"
    lo = tuple(min(p[i] for tri in triangles for p in tri) for i in range(3))
    hi = tuple(max(p[i] for tri in triangles for p in tri) for i in range(3))
    dims = tuple(hi[i] - lo[i] for i in range(3))
    diag = math.sqrt(sum(d * d for d in dims))
    if length_mm > diag + 0.5:
        return (f"declared snap length {length_mm:g} mm is larger than the part "
                f"({dims[0]:g} x {dims[1]:g} x {dims[2]:g} mm)")
    if thickness_mm > max(dims) + 0.5:
        return (f"declared snap thickness {thickness_mm:g} mm is larger than the part "
                f"({dims[0]:g} x {dims[1]:g} x {dims[2]:g} mm)")

    budget = work if work is not None else _Work(MAX_PAIR_WORK)
    solid = _Solid(triangles, budget)
    # Sample representative faces across distinct (normal, plane) groups, capped at 200.
    groups: dict[tuple, list[int]] = {}
    for idx, tri in enumerate(solid.triangles):
        n = _unit_normal(tri)
        if n is None:
            continue
        c = _triangle_centroid(tri)
        key = (round(n[0], 2), round(n[1], 2), round(n[2], 2), round(_dot(n, c), 2))
        groups.setdefault(key, []).append(idx)
    sample_indices = []
    group_for_idx: dict[int, tuple] = {}
    for key in sorted(groups):
        idx = groups[key][0]
        sample_indices.append(idx)
        group_for_idx[idx] = key
        if len(sample_indices) >= 200:
            break

    tol = max(0.5, 0.25 * thickness_mm)
    measured: list[tuple[float, tuple[float, float, float], tuple]] = []
    for idx in sample_indices:
        tri = solid.triangles[idx]
        n = _unit_normal(tri)
        if n is None:
            continue
        c = _triangle_centroid(tri)
        origin = tuple(c[i] - 0.02 * n[i] for i in range(3))
        inward = (-n[0], -n[1], -n[2])
        hit = solid.ray_hit_distance(origin, inward)
        if hit is None:
            continue
        local_t = hit + 0.02
        if local_t >= 0.05:
            measured.append((local_t, n, group_for_idx[idx]))
    if not measured:
        return SNAP_UNMEASURED
    matching = [(t, n, key) for t, n, key in measured if abs(t - thickness_mm) <= tol]
    if not matching:
        vals = [t for t, _n, _key in measured]
        return (f"declared snap thickness {thickness_mm:g} mm does not match any measured wall "
                f"thickness on the part (measured {round(min(vals), 2):g} to "
                f"{round(max(vals), 2):g} mm)")

    # Check that a matching-thickness section actually spans roughly the declared length.
    if thickness_mm < min(dims) - 0.5:
        best_span = 0.0
        for axis_i in range(3):
            for _t, n, _key in matching:
                if abs(n[axis_i]) > 0.7:
                    continue
                pts = [p[axis_i] for _t2, n2, key2 in matching
                       if abs(abs(_dot(n, n2)) - 1.0) < 0.05
                       for tidx in groups[key2] for p in solid.triangles[tidx]]
                if pts:
                    best_span = max(best_span, max(pts) - min(pts))
        if best_span > 0.0 and best_span < 0.7 * length_mm - 0.5:
            return (f"declared snap length {length_mm:g} mm does not match the part's "
                    f"{thickness_mm:g} mm section (measured span {round(best_span, 2):g} mm)")
    return ""


def check_declared_snaps(part: PartReport, work: _Work | None = None) -> list[Finding]:
    """Check declared straight cantilever snaps on one part."""
    findings: list[Finding] = []
    if not part.snaps:
        return findings
    work = work or _Work(MAX_PAIR_WORK)
    for idx, snap in enumerate(part.snaps, 1):
        label = snap.get("name") or f"snap {idx}"
        try:
            problem = snap_geometry_problem(part.path, snap, work=work)
        except _WorkLimit:
            findings.append(Finding(
                "warn", "snap_unchecked",
                f"{label}: checking the declared snap size passed the review's work limit",
                part.name, {"snap": snap}))
            continue
        except Exception as exc:
            findings.append(Finding(
                "warn", "snap_unchecked",
                f"{label}: could not verify the declared snap size ({type(exc).__name__})",
                part.name, {"snap": snap}))
            continue
        if problem == SNAP_UNMEASURED:
            findings.append(Finding("warn", "snap_unchecked", f"{label}: {problem}",
                                    part.name, {"snap": snap}))
            continue
        if problem:
            findings.append(Finding("fail", "snap_geometry_mismatch", f"{label}: {problem}",
                                    part.name, {"snap": snap}))
            continue
        length_mm = float(snap["length_mm"])
        thickness_mm = float(snap["thickness_mm"])
        deflection_mm = float(snap["deflection_mm"])
        strain = 1.5 * thickness_mm * deflection_mm / (length_mm * length_mm)
        limit, source, material_label = snap_strain_limit(snap.get("material"))
        strain_pct = round(strain * 100.0, 2)
        limit_pct = round(limit * 100.0, 2)
        evidence = {
            "name": label,
            "length_mm": length_mm,
            "thickness_mm": thickness_mm,
            "deflection_mm": deflection_mm,
            "material": material_label,
            "formula": SNAP_STRAIN_FORMULA,
            "estimated_strain_pct": strain_pct,
            "limit_strain_pct": limit_pct,
            "limit_source": source,
            "layer_direction_included": False,
        }
        if strain > limit:
            findings.append(Finding(
                "warn", "snap_strain_high",
                f"{label}: estimated bending strain is {strain_pct:g}% "
                f"(length {length_mm:g} mm, root thickness {thickness_mm:g} mm, "
                f"deflection {deflection_mm:g} mm), above the {limit_pct:g}% limit for "
                f"{material_label} ({source}). Layer direction, root fillets and repeated "
                "flexing are not included.",
                part.name, evidence))
        else:
            findings.append(Finding(
                "info", "snap_strain_estimated",
                f"{label}: estimated bending strain is {strain_pct:g}% "
                f"(length {length_mm:g} mm, root thickness {thickness_mm:g} mm, "
                f"deflection {deflection_mm:g} mm) against the {limit_pct:g}% limit for "
                f"{material_label} ({source}); this does not prove the snap will hold, "
                "and layer direction, root fillets and repeated flexing are not included.",
                part.name, evidence))
    return findings


_CARDINAL_FACES = (
    (0, 1, (1, 2)),   # +X: (y, z), e_y x e_z = +X
    (0, -1, (2, 1)),  # -X: (z, y), e_z x e_y = -X
    (1, 1, (2, 0)),   # +Y: (z, x), e_z x e_x = +Y
    (1, -1, (0, 2)),  # -Y: (x, z), e_x x e_z = -Y
    (2, 1, (0, 1)),   # +Z: (x, y), e_x x e_y = +Z
    (2, -1, (1, 0)),  # -Z: (y, x), e_y x e_x = -Z
)


def _point_in_poly_2d(u: float, v: float, poly: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > v) != (y2 > v):
            x_int = x1 + (v - y1) * (x2 - x1) / (y2 - y1)
            if u < x_int:
                inside = not inside
    return inside


def _point_to_segment_2d(u: float, v: float, a: tuple[float, float],
                         b: tuple[float, float]) -> float:
    vx, vy = b[0] - a[0], b[1] - a[1]
    denom = vx * vx + vy * vy
    t = 0.0 if denom == 0.0 else max(0.0, min(1.0, ((u - a[0]) * vx + (v - a[1]) * vy) / denom))
    return math.hypot(u - (a[0] + t * vx), v - (a[1] + t * vy))


def _trace_boundary_loops(edges: set[tuple[tuple[float, float], tuple[float, float]]]):
    """Trace directed 2D boundary edges into closed polygon loops."""
    outgoing: dict[tuple[float, float], list[tuple[float, float]]] = {}
    for a, b in edges:
        outgoing.setdefault(a, []).append(b)
    unused = set(edges)
    loops = []
    while unused:
        start, nxt = min(unused)
        loop = [start]
        unused.remove((start, nxt))
        prev, curr = start, nxt
        while curr != start:
            loop.append(curr)
            candidates = [p for p in outgoing.get(curr, ()) if (curr, p) in unused]
            if not candidates:
                break
            if len(candidates) == 1:
                chosen = candidates[0]
            else:
                dx0, dy0 = curr[0] - prev[0], curr[1] - prev[1]
                base = math.atan2(dy0, dx0)
                chosen = min(
                    candidates,
                    key=lambda p: (math.atan2(p[1] - curr[1], p[0] - curr[0]) - base) % (2 * math.pi),
                )
            unused.remove((curr, chosen))
            prev, curr = curr, chosen
        if curr == start and len(loop) >= 3:
            loops.append(loop)
    return loops


def _signed_area_2d(loop: list[tuple[float, float]]) -> float:
    total = 0.0
    n = len(loop)
    for i in range(n):
        x1, y1 = loop[i]
        x2, y2 = loop[(i + 1) % n]
        total += x1 * y2 - x2 * y1
    return total * 0.5


def _place_uvc(axis: int, u_ax: int, v_ax: int, u: float, v: float, c: float):
    pt = [0.0, 0.0, 0.0]
    pt[axis] = c
    pt[u_ax] = u
    pt[v_ax] = v
    return (pt[0], pt[1], pt[2])


def _find_cardinal_openings(solid: _Solid, work: _Work) -> list[dict]:
    """Find cardinal-axis recesses and through holes on one placed solid."""
    planes: dict[tuple[int, int, float], list[tuple[tuple[float, float], ...]]] = {}
    uv_for = {(axis, sign): (u_ax, v_ax) for axis, sign, (u_ax, v_ax) in _CARDINAL_FACES}
    work.spend(len(solid.triangles))
    for tri in solid.triangles:
        n = _unit_normal(tri)
        if n is None:
            continue
        for axis, sign, (u_ax, v_ax) in _CARDINAL_FACES:
            if n[axis] * sign >= 0.999:
                coord = round((tri[0][axis] + tri[1][axis] + tri[2][axis]) / 3.0, 3)
                pts2 = tuple((round(p[u_ax], 4), round(p[v_ax], 4)) for p in tri)
                planes.setdefault((axis, sign, coord), []).append(pts2)
                break

    openings = []
    for (axis, sign, coord), tris in sorted(planes.items()):
        u_ax, v_ax = uv_for[(axis, sign)]
        edges: set[tuple[tuple[float, float], tuple[float, float]]] = set()
        for p0, p1, p2 in tris:
            for a, b in ((p0, p1), (p1, p2), (p2, p0)):
                if a == b:
                    continue
                if (b, a) in edges:
                    edges.remove((b, a))
                else:
                    edges.add((a, b))
        for loop in _trace_boundary_loops(edges):
            area = _signed_area_2d(loop)
            if area >= -MIN_OPENING_AREA_MM2:
                continue
            us = [p[0] for p in loop]
            vs = [p[1] for p in loop]
            u0, u1, v0, v1 = min(us), max(us), min(vs), max(vs)
            margin = min(0.15, 0.08 * min(u1 - u0, v1 - v0))
            samples = []
            for tu in (0.15, 0.325, 0.5, 0.675, 0.85):
                for tv in (0.15, 0.325, 0.5, 0.675, 0.85):
                    su = u0 + tu * (u1 - u0)
                    sv = v0 + tv * (v1 - v0)
                    if not _point_in_poly_2d(su, sv, loop):
                        continue
                    if min(_point_to_segment_2d(su, sv, loop[i], loop[(i + 1) % len(loop)])
                           for i in range(len(loop))) < margin:
                        continue
                    samples.append((su, sv))
            if not samples:
                continue
            cu, cv = sum(p[0] for p in samples) / len(samples), sum(p[1] for p in samples) / len(samples)
            mid_u, mid_v = min(samples, key=lambda p: (p[0] - cu) ** 2 + (p[1] - cv) ** 2)
            # Reject raised bosses: both just behind and just in front of the mouth must be empty.
            p_behind = _place_uvc(axis, u_ax, v_ax, mid_u, mid_v, coord - 0.15 * sign)
            p_front = _place_uvc(axis, u_ax, v_ax, mid_u, mid_v, coord + 0.15 * sign)
            if solid._inside_state(p_behind) != 0 or solid._inside_state(p_front) != 0:
                continue
            inward = [0.0, 0.0, 0.0]
            inward[axis] = -float(sign)
            hit = solid.ray_hit_distance(
                _place_uvc(axis, u_ax, v_ax, mid_u, mid_v, coord - 0.05 * sign), tuple(inward))
            if hit is not None and hit > 0.1:
                kind = "recess"
                c_end = coord - sign * (hit + 0.05)
                c_lo, c_hi = min(coord, c_end), max(coord, c_end)
            else:
                kind = "through hole"
                c_lo, c_hi = solid.bounds[0][axis], solid.bounds[1][axis]
            lo3 = [0.0, 0.0, 0.0]
            hi3 = [0.0, 0.0, 0.0]
            lo3[axis], hi3[axis] = round(c_lo, 3), round(c_hi, 3)
            lo3[u_ax], hi3[u_ax] = round(u0, 3), round(u1, 3)
            lo3[v_ax], hi3[v_ax] = round(v0, 3), round(v1, 3)
            open_dir = ("+" if sign > 0 else "-") + "xyz"[axis]
            openings.append({
                "axis": axis, "sign": sign, "u_ax": u_ax, "v_ax": v_ax,
                "coord": coord, "u_range": (u0, u1), "v_range": (v0, v1),
                "lo": lo3, "hi": hi3, "kind": kind, "open_dir": open_dir,
                "samples": samples,
            })
    return openings


def _parts_could_face(a: PartReport, b: PartReport) -> bool:
    """True when ``b`` overlaps ``a`` in at least two axes (so it could cover a mouth of ``a``)."""
    alo, ahi = a.placed_bounds
    blo, bhi = b.placed_bounds
    overlaps = sum(min(ahi[i], bhi[i]) - max(alo[i], blo[i]) > 0.0 for i in range(3))
    return overlaps >= 2


def check_covered_openings(placed: list[PartReport], work: _Work, *,
                           already_limited: bool = False) -> list[Finding]:
    """Warn about undeclared recesses or through holes completely covered by a neighbor."""
    eligible = [
        p for p in placed
        if _closed(p.info) and _resolved(p)
        and all(abs(v) < MAX_COORDINATE_MM for b in p.placed_bounds for v in b)
    ]
    if len(eligible) < 2:
        return []
    if work.left < 0 or any(int(p.info["faces"]) > MAX_PAIR_TRIANGLES for p in eligible):
        if already_limited:
            return []
        return [Finding(
            "warn", "openings_search_stopped_early",
            "the search for covered openings stopped early at the review's work limit, "
            "so remaining openings were not checked", None)]

    solids: dict[str, _Solid] = {}
    findings: list[Finding] = []
    try:
        for a in eligible:
            neighbors = [b for b in eligible if b is not a and _parts_could_face(a, b)]
            if not neighbors:
                continue
            solid_a = solids.get(a.name)
            if solid_a is None:
                solid_a = _placed_solid(a, work)
                solids[a.name] = solid_a
            openings = _find_cardinal_openings(solid_a, work)
            part_stem = Path(a.name).stem.replace("_", " ").replace("-", " ")
            for idx, op in enumerate(openings, 1):
                axis, sign = op["axis"], op["sign"]
                u_ax, v_ax, coord = op["u_ax"], op["v_ax"], op["coord"]
                u0, u1 = op["u_range"]
                v0, v1 = op["v_range"]
                candidates = []
                for b in neighbors:
                    blo, bhi = b.placed_bounds
                    if sign > 0 and bhi[axis] < coord - CONTACT_EPS_MM:
                        continue
                    if sign < 0 and blo[axis] > coord + CONTACT_EPS_MM:
                        continue
                    if bhi[u_ax] <= u0 or blo[u_ax] >= u1 or bhi[v_ax] <= v0 or blo[v_ax] >= v1:
                        continue
                    candidates.append(b)
                if not candidates:
                    continue
                cand_solids = []
                for b in candidates:
                    solid_b = solids.get(b.name)
                    if solid_b is None:
                        solid_b = _placed_solid(b, work)
                        solids[b.name] = solid_b
                    cand_solids.append((b.name, solid_b))
                outward = [0.0, 0.0, 0.0]
                outward[axis] = float(sign)
                outward_t = tuple(outward)
                hit_neighbors: set[str] = set()
                covered = True
                for su, sv in op["samples"]:
                    origin = _place_uvc(axis, u_ax, v_ax, su, sv, coord - 0.01 * sign)
                    nearest_t = None
                    nearest_name = None
                    for b_name, solid_b in cand_solids:
                        hit = solid_b.ray_hit_distance(origin, outward_t)
                        if hit is not None and (nearest_t is None or hit < nearest_t):
                            nearest_t = hit
                            nearest_name = b_name
                    if nearest_name is None:
                        covered = False
                        break
                    hit_neighbors.add(nearest_name)
                if covered and hit_neighbors:
                    lo, hi = op["lo"], op["hi"]
                    place = (f"[{lo[0]:g}, {lo[1]:g}, {lo[2]:g}] to "
                             f"[{hi[0]:g}, {hi[1]:g}, {hi[2]:g}]")
                    keep_clear = (f"// Keep clear {part_stem} {op['kind']} {idx}: {place}; "
                                  f"open={op['open_dir']}")
                    by = ", ".join(sorted(hit_neighbors))
                    findings.append(Finding(
                        "warn", "opening_possibly_covered",
                        f"{op['kind']} at {place} (opening to {op['open_dir'].upper()}) is "
                        f"possibly covered by {by}; if it must stay open, add '{keep_clear}'",
                        a.name,
                        {"kind": op["kind"], "bounds_mm": [lo, hi],
                         "open": op["open_dir"], "covered_by": sorted(hit_neighbors),
                         "keep_clear_suggestion": keep_clear}))
    except _WorkLimit:
        if not already_limited:
            findings.append(Finding(
                "warn", "openings_search_stopped_early",
                "the search for covered openings stopped early at the review's work limit, "
                "so remaining openings were not checked", None))
    return findings


def summary_text(findings: list[Finding]) -> str:
    """Plain text for chat: failures and warnings with their evidence, then a count."""
    lines = []
    for f in findings:
        if f.level == "info":
            continue
        where = f" [{f.part}]" if f.part else ""
        lines.append(f"{f.level.upper()}{where}: {f.message}")
    for f in findings:
        if f.code == "prime_tower_needed":
            where = f" [{f.part}]" if f.part else ""
            lines.append(f"NOTE{where}: {f.message}")
        elif f.code == "plate_packing" and int(f.evidence.get("plates") or 1) > 1:
            lines.append(f"NOTE: {f.message}")
    fails = sum(f.level == "fail" for f in findings)
    warns = sum(f.level == "warn" for f in findings)
    codes = {f.code for f in findings}
    if "assembly_placement_partial" in codes:
        tail = ("Assembly transforms and collisions were checked only for the placed "
                "parts; the rest have no declared placement. Not checked: fastener fit, "
                "load, heat, slicer toolpaths.")
    elif codes & {"assembly_collision", "assembly_no_collision", "assembly_collision_unchecked"}:
        tail = "Not checked: fastener fit, load, heat, slicer toolpaths."
    else:
        tail = ("Not checked: assembly transforms and collisions (no part declares an "
                "assembly placement), fastener fit, load, heat, slicer toolpaths.")
    lines.append(f"{fails} failure(s), {warns} warning(s). {tail}")
    aspects = [f.message for f in findings if f.code == "not_checked"]
    if aspects:
        lines.append("Also not checked, so still unproven: " + "; ".join(aspects) + ".")
    return "\n".join(lines)


__all__ = ["Finding", "NOT_CHECKED", "PartReport", "RACK_UNIT_MM", "SNAP_STRAIN_LIMITS",
           "SNAP_UNMEASURED", "apply_transform", "check_assembly_collision", "check_bed_fit",
           "check_covered_openings", "check_declared_snaps", "check_exclusion_clearance",
           "check_materials_and_purge", "check_mirrored_pair", "check_part",
           "check_plate_packing", "check_print_orientation", "check_project_shape",
           "check_rack_ear", "declarations_from_project", "describe_part",
           "panel_clearance_mm", "part_role", "review", "snap_geometry_problem",
           "snap_strain_limit", "summary_text"]
