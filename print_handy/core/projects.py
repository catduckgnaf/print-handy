"""Source-neutral multi-part project identity and safe, readable plate references.

A project describes source components separately from printable *plates*: several
parts may share one G-code, and one source part may require several plates.
Do not use the human-readable 82A code as an internal primary key. Keep the
existing integer print_number registry intact for older records and commands.

A component may also *declare* assembly data (#1017 item 3): its ``role``
in the assembled project and its ``assembly_transform`` placement. The
manifest is the only declaration surface — ``assembly_check`` consumes
these declarations instead of inferring roles from file names or skipping
transform and collision checks for want of placement data.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

SCHEMA = "project_v1"
SOURCE_CHECKPOINT_SCHEMA = "source_checkpoint_v1"


def discover_source_checkpoints(*, platform: str, requester_id: str, channel_id: str,
                                printer_id: str, archive: Path | None = None) -> list[dict]:
    """Read scoped candidate metadata without hashing every archived source."""
    from ..jobs import common as jobs_common
    directory = Path(archive or jobs_common.ARCHIVE)
    expected = {"platform": platform, "requester_id": requester_id,
                "channel_id": channel_id, "printer_id": printer_id}
    if any(not isinstance(value, str) or not value.strip() for value in expected.values()):
        return []
    matches = []
    for path in directory.glob("*/JOB.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
            checkpoint = job.get("source_checkpoint")
            if (not isinstance(checkpoint, dict)
                    or checkpoint.get("schema") != SOURCE_CHECKPOINT_SCHEMA
                    or checkpoint.get("status") != "available"
                    or checkpoint.get("request_scope") != expected
                    or not path.resolve().is_relative_to(directory.resolve())):
                continue
            source = Path(checkpoint.get("source_path") or "").resolve()
            archived = Path(job.get("downloaded_file") or "").resolve()
            digest = checkpoint.get("source_sha256")
            if (source != archived or not source.is_file()
                    or not source.is_relative_to(path.parent.resolve())
                    or not re.fullmatch(r"[a-f0-9]{64}", str(digest or ""))
                    or job.get("source_sha256") not in (None, digest)):
                continue
            matches.append({"job_json": str(path), "job": job, "checkpoint": checkpoint})
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return sorted(matches, key=lambda row: (str(row["checkpoint"].get("title") or ""), row["job_json"]))


def load_source_checkpoint(job_json: str | Path, *, platform: str, requester_id: str,
                           channel_id: str, printer_id: str, archive: Path | None = None,
                           expected_source: str | None = None,
                           expected_sha256: str | None = None) -> dict | None:
    """Reload one chosen candidate and validate its scope, paths and source digest."""
    from ..gcode import artifact as gcode_artifact
    from ..jobs import common as jobs_common
    directory = Path(archive or jobs_common.ARCHIVE).resolve()
    path = Path(job_json)
    try:
        if not path.resolve().is_relative_to(directory):
            return None
        job = json.loads(path.read_text(encoding="utf-8"))
        checkpoint = job.get("source_checkpoint")
        expected_scope = {"platform": platform, "requester_id": requester_id,
                          "channel_id": channel_id, "printer_id": printer_id}
        source = Path(checkpoint.get("source_path") or "").resolve()
        digest = checkpoint.get("source_sha256")
        if (checkpoint.get("schema") != SOURCE_CHECKPOINT_SCHEMA
                or checkpoint.get("status") != "available"
                or checkpoint.get("request_scope") != expected_scope
                or source != Path(job.get("downloaded_file") or "").resolve()
                or not source.is_file() or not source.is_relative_to(path.parent.resolve())
                or not re.fullmatch(r"[a-f0-9]{64}", str(digest or ""))
                or job.get("source_sha256") not in (None, digest)
                or (expected_source is not None
                    and source != Path(expected_source).expanduser().resolve())
                or (expected_sha256 is not None and digest != expected_sha256)
                or gcode_artifact.file_sha256(source) != digest):
            return None
        return {"job_json": str(path), "job": job, "checkpoint": checkpoint}
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def find_source_checkpoints(*, platform: str, requester_id: str, channel_id: str,
                            printer_id: str, archive: Path | None = None) -> list[dict]:
    """Compatibility helper returning only source-verified checkpoints."""
    found = []
    for row in discover_source_checkpoints(platform=platform, requester_id=requester_id,
                                           channel_id=channel_id, printer_id=printer_id,
                                           archive=archive):
        verified = load_source_checkpoint(row["job_json"], platform=platform,
            requester_id=requester_id, channel_id=channel_id, printer_id=printer_id,
            archive=archive, expected_source=row["checkpoint"].get("source_path"),
            expected_sha256=row["checkpoint"].get("source_sha256"))
        if verified:
            found.append(verified)
    return found


def source_checkpoint(job: dict, manifest: dict, scope: dict | None) -> dict:
    """Build a durable, pre-slice source checkpoint; never carry launch approval.

    This snapshot binds the inventoried authored source identity and routing
    scope so a later runtime can decide whether resumption is safe. It is not
    a multipart completion tracker and contains no slice/start approvals.
    """
    if not isinstance(job, dict) or not isinstance(manifest, dict):
        raise ValueError("job and source manifest are required")
    source_sha = manifest.get("source_sha256")
    if not isinstance(source_sha, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", source_sha):
        raise ValueError("a SHA256-bound source manifest is required")
    source_path = job.get("downloaded_file")
    if not isinstance(source_path, str) or not source_path.strip():
        raise ValueError("a durable source path is required")
    safe_scope = {}
    if isinstance(scope, dict):
        safe_scope = {key: str(scope.get(key) or "").strip()
                      for key in ("platform", "requester_id", "channel_id", "printer_id")}
    # Unscoped checkpoints remain explicitly non-discoverable; do not infer
    # provenance from legacy or ambient runtime state.
    # Some historical/audit manifests expose a plate count here rather than
    # the authored plate records. Preserve authored identity only when the
    # shape is actually a sequence of plate mappings.
    plates = manifest.get("plates")
    if not isinstance(plates, (list, tuple)):
        plates = []
    usage = manifest.get("plate_usage")
    if isinstance(usage, dict) and usage:
        labels = {str(plate.get("id")): plate.get("name") for plate in plates if isinstance(plate, dict)}
        plates = [{"id": str(plate_id), "name": labels.get(str(plate_id)) or f"Plate {plate_id}"}
                  for plate_id in usage]
    return {
        "schema": SOURCE_CHECKPOINT_SCHEMA,
        "source_sha256": source_sha.lower(),
        "source_path": source_path,
        "title": str(job.get("title") or ""),
        "status": "available",
        "request_scope": safe_scope if all(safe_scope.values()) else None,
        "authored_plates": [
            {key: plate[key] for key in ("id", "name", "object_ids") if key in plate}
            for plate in plates if isinstance(plate, dict)
        ],
        "authored_parts": [
            {key: part[key] for key in ("key", "name", "source_extruder", "object_id") if key in part}
            for part in manifest.get("parts", []) if isinstance(part, dict)
        ],
        "color_manifest": manifest,
        "checkpoint": "source_inventoried",
        "launch_approval": None,
    }
def checkpoint_part_plate(checkpoint: dict, ordinal: str) -> str | None:
    """Resolve an authored part ordinal only when that plate contains it alone."""
    parts = checkpoint.get("authored_parts") or []
    if not re.fullmatch(r"[1-9][0-9]{0,5}", ordinal):
        return None
    index = int(ordinal) - 1
    if index >= len(parts):
        return None
    part_key = parts[index].get("key")
    if not part_key:
        return None
    usage = (checkpoint.get("color_manifest") or {}).get("plate_usage") or {}
    matches = [str(plate_id) for plate_id, details in usage.items()
               if part_key in (details.get("part_keys") or [])]
    if len(matches) != 1:
        return None
    plate = next(details for plate_id, details in usage.items() if str(plate_id) == matches[0])
    return matches[0] if set(plate.get("part_keys") or []) == {part_key} else None


_SAFE_ID = re.compile(r"[^a-zA-Z0-9_-]+")

# Roles a source may declare for a component (#1017 item 3). The first three
# are the coarse roles assembly_check used to infer from file names alone;
# "rack_ear" declares the part a rack ear (it counts as structural, and the
# declaration — not a height guess — is what earns it the panel-clearance
# check). Anything else is rejected, never silently dropped.
COMPONENT_ROLES = ("structural", "coupon", "reference", "rack_ear")


def validate_component_role(value) -> str:
    """A declared component role, or ValueError naming the bad value."""
    if not isinstance(value, str) or value not in COMPONENT_ROLES:
        raise ValueError(f"a component role must be one of {', '.join(COMPONENT_ROLES)}; "
                         f"got {value!r}")
    return value


def _vec3(value, field):
    if (not isinstance(value, (list, tuple)) or len(value) != 3
            or any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(v) for v in value)):
        raise ValueError(f"assembly_transform {field} must be three finite numbers; "
                         f"got {value!r}")
    return [float(v) for v in value]


def validate_assembly_transform(value) -> dict:
    """A declared assembly placement, normalized, or ValueError.

    The placement is the part's local frame in the assembled project:
    ``rotate_deg`` (degrees about X, then Y, then Z) and ``translate_mm``.
    Only those two keys exist — a scale or a raw matrix is a different
    claim and is rejected rather than half-applied. A missing axis set
    normalizes to zeros, so a stored transform is always complete.
    """
    if not isinstance(value, dict):
        raise ValueError(f"an assembly_transform must be an object with translate_mm "
                         f"and/or rotate_deg; got {value!r}")
    unknown = sorted(set(value) - {"translate_mm", "rotate_deg"})
    if unknown:
        raise ValueError(f"assembly_transform keys must be translate_mm and/or rotate_deg; "
                         f"got {', '.join(unknown)}")
    return {
        "translate_mm": _vec3(value.get("translate_mm", (0, 0, 0)), "translate_mm"),
        "rotate_deg": _vec3(value.get("rotate_deg", (0, 0, 0)), "rotate_deg"),
    }


MAX_SNAPS_PER_PART = 12


def _pos_mm(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive number; got {value!r}")
    num = float(value)
    if not math.isfinite(num) or num <= 0 or num > 10000:
        raise ValueError(f"{name} must be a finite number between 0 and 10000 mm; got {value!r}")
    return round(num, 4)


def validate_snap_declaration(snap: dict) -> dict:
    """Validate one declared straight cantilever snap-fit arm."""
    if not isinstance(snap, dict):
        raise ValueError(f"a snap declaration must be an object; got {snap!r}")
    allowed = {"length_mm", "thickness_mm", "deflection_mm", "material", "name"}
    unknown = sorted(set(snap) - allowed)
    if unknown:
        raise ValueError(f"snap declaration has unknown keys: {', '.join(unknown)}")
    for key in ("length_mm", "thickness_mm", "deflection_mm"):
        if key not in snap:
            raise ValueError(f"snap declaration requires {key}")
    length_mm = _pos_mm(snap["length_mm"], "length_mm")
    thickness_mm = _pos_mm(snap["thickness_mm"], "thickness_mm")
    deflection_mm = _pos_mm(snap["deflection_mm"], "deflection_mm")
    if thickness_mm >= length_mm:
        raise ValueError(f"snap thickness_mm ({thickness_mm:g}) must be smaller than "
                         f"length_mm ({length_mm:g})")
    out = {"length_mm": length_mm, "thickness_mm": thickness_mm, "deflection_mm": deflection_mm}
    if snap.get("material") is not None:
        mat = str(snap["material"]).strip()
        if not mat or len(mat) > 40 or "\n" in mat or "\r" in mat:
            raise ValueError(f"snap material must be a short single-line name; got {snap['material']!r}")
        out["material"] = mat
    if snap.get("name") is not None:
        name = " ".join(str(snap["name"]).split())
        if not name or len(name) > 60:
            raise ValueError(f"snap name must be a short single-line label; got {snap['name']!r}")
        out["name"] = name
    return out


def validate_snaps(snaps) -> list[dict]:
    """Validate a part's list of declared snaps."""
    if not isinstance(snaps, (list, tuple)):
        raise ValueError(f"snaps must be a list; got {type(snaps).__name__}")
    if len(snaps) > MAX_SNAPS_PER_PART:
        raise ValueError(f"at most {MAX_SNAPS_PER_PART} snaps may be declared per part")
    return [validate_snap_declaration(item) for item in snaps]


def plate_suffix(index: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA. Never wrap or reuse suffixes."""
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError("plate index must be a nonnegative integer")
    output = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        output = chr(65 + rem) + output
    return output


def project_ref(number: int | None, suffix: str | None) -> str | None:
    """Stable display alias; unknown project numbers have no invented alias."""
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        return None
    if not isinstance(suffix, str) or not re.fullmatch(r"[A-Z]+", suffix):
        return None
    return f"{number}{suffix}"


def project_id_for_intake(intake_id: str) -> str:
    """Deterministic identity for a user's one accepted intake event."""
    token = _SAFE_ID.sub("-", str(intake_id or "")).strip("-")
    if not token or len(token) > 100:
        raise ValueError("a valid intake id is required for a project")
    return f"project-{token}"


def from_files(intake_id: str, source_kind: str, sources: list[dict],
               title: str | None = None) -> dict:
    """One durable manifest, with each selected source kept as one component.

    A component is *not* a plate; the slicer may combine several into one
    plate or spread them across many. A filename alone is not a stable id.
    Stable identities here are scoped to the immutable intake and position.
    """
    if not sources:
        raise ValueError("a project requires at least one selected source file")
    if not isinstance(source_kind, str) or not source_kind:
        raise ValueError("a project source kind is required")
    pid = project_id_for_intake(intake_id)
    components = []
    for idx, row in enumerate(sources, 1):
        name = str(row.get("name") or Path(str(row.get("downloaded_file") or "")).name)
        if not name:
            raise ValueError("every project source needs a name")
        component = {
            "component_id": f"source{idx}",
            "name": name,
            "required": True,
            "quantity_required": 1,
            "source_file": str(row.get("downloaded_file") or row.get("path") or ""),
        }
        # A part that came out of a ZIP keeps its path inside the archive
        # (#1204 item 3), so "arms/left.stl" and "spare/left.stl" stay told apart.
        if row.get("archive_path"):
            component["archive_path"] = str(row["archive_path"])
        # Declared assembly data (#1017 item 3): a source that knows a
        # part's role or its placement in the assembly declares it here,
        # validated — an invalid declaration fails the manifest build
        # instead of being silently dropped. Undeclared stays absent.
        if row.get("role") is not None:
            component["role"] = validate_component_role(row["role"])
        if row.get("assembly_transform") is not None:
            component["assembly_transform"] = validate_assembly_transform(
                row["assembly_transform"])
        if row.get("snaps"):
            component["snaps"] = validate_snaps(row["snaps"])
        if isinstance(row.get("print"), dict) and row["print"]:
            component["print"] = dict(row["print"])
        if row.get("print_orientation") is not None:
            component["print_orientation"] = (
                list(row["print_orientation"])
                if isinstance(row["print_orientation"], (list, tuple))
                else row["print_orientation"])
        for key in ("material", "materials", "color", "colors"):
            if row.get(key) is not None:
                component[key] = list(row[key]) if isinstance(row[key], (list, tuple)) else row[key]
        components.append(component)
    return {
        "schema": SCHEMA,
        "project_id": pid,
        "title": str(title or "Multi-part project"),
        "source_kind": source_kind,
        "components": components,
    }


DESIGN_SOURCE_KIND = "ai_design"


def from_design(intake_id: str, sources: list[dict], design: dict,
                title: str | None = None) -> dict:
    """Entry point for a multi-part AI design's handoff (#1204 item 4).

    The same manifest :func:`from_files` builds for uploads and links, so a
    design's parts get the same components, plates and next-plate flow. The
    design adds only where they came from: its session and turn, each
    component's declared part name, and the role and assembly placement the
    design declared for it, if any. Provenance, never an approval.
    """
    if not isinstance(design, dict) or not design.get("session_id"):
        raise ValueError("a design project needs the design session it came from")
    rows = {str(row.get("file")): row for row in design.get("parts") or []
            if isinstance(row, dict) and row.get("file")}

    def with_declarations(source):
        # The design's declared role and placement for this file (#1082
        # Part 2, section F) become the component's, through the same
        # validation an upload's declaration gets. A source row that
        # already declares one keeps its own.
        name = str(source.get("name") or Path(str(source.get("downloaded_file") or "")).name)
        declared = {key: rows[name][key]
                    for key in ("role", "assembly_transform", "snaps", "print",
                                "print_orientation",
                                "material", "materials", "color", "colors")
                    if name in rows and rows[name].get(key) is not None
                    and source.get(key) is None}
        return dict(source, **declared) if declared else source

    project = from_files(intake_id, DESIGN_SOURCE_KIND,
                         [with_declarations(source) for source in sources],
                         title=title or design.get("title"))
    declared = {name: str(row.get("part")) for name, row in rows.items() if row.get("part")}
    for component in project["components"]:
        if component["name"] in declared:
            component["design_part"] = declared[component["name"]]
    project["design"] = {"session_id": str(design["session_id"]), "turn": design.get("turn")}
    if design.get("print_together"):
        project["print_together"] = [list(grp) for grp in design["print_together"]]
    return project


def plate_info(index: int, part_keys=None) -> dict:
    """Execution-plan fields kept independent of a not-yet-allocated number."""
    return {
        "project_plate_id": f"plate{index + 1}",
        "project_plate_suffix": plate_suffix(index),
        "component_keys": [str(k) for k in (part_keys or ())],
    }


def scope_choices(is_project: bool, has_remaining: bool = False) -> tuple[str, ...]:
    """Choice semantics for reprint UX, never an authorization to start."""
    if not is_project:
        return ("This print only", "Cancel")
    out = ["This plate only", "Entire project", "Choose a plate"]
    if has_remaining:
        out.append("Remaining unprinted plates")
    out.append("Cancel")
    return tuple(out)
