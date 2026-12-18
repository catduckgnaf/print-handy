"""Shared per-job printer geometry contract and split-plan binding.

Every stage of a full-size split (fit probing, split planning, intake offer,
plate export, slicing, and offline verification) resolves target dimensions,
margins, and bed exclusions from the bound printer's own configuration, never
from the default printer or physical filament state.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import zipfile
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)


def axis_limits_mm(state, printer=None):
    """Resolve mechanical limits from the record or this printer's settings only."""
    state = state if isinstance(state, dict) else {}
    recorded = state.get("axis_limits_mm")
    if isinstance(recorded, dict) and all(axis in recorded for axis in "xyz"):
        limits = {}
        try:
            for axis in "xyz":
                bounds = recorded[axis]
                if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
                    raise ValueError
                low, high = bounds
                if isinstance(low, bool) or isinstance(high, bool):
                    raise ValueError
                low, high = float(low), float(high)
                if not (math.isfinite(low) and math.isfinite(high) and low < high):
                    raise ValueError
                limits[axis] = [low, high]
        except (TypeError, ValueError):
            raise ValueError("invalid axis_limits_mm (each axis must have finite numeric lower and upper bounds)") from None
        return limits
    printer = printer if isinstance(printer, dict) else {}
    bed = state.get("bed_mm") or printer.get("bed_mm")
    height = state.get("max_print_height_mm") or printer.get("max_print_height_mm")
    if isinstance(bed, (list, tuple)) and len(bed) >= 2 and height is not None:
        try:
            bed_x, bed_y, max_height = (float(bed[0]), float(bed[1]), float(height))
        except (TypeError, ValueError):
            raise ValueError("invalid printer geometry (bed_mm, max_print_height_mm must be finite and positive)") from None
        if not all(math.isfinite(value) and value > 0 for value in (bed_x, bed_y, max_height)):
            raise ValueError("invalid printer geometry (bed_mm, max_print_height_mm must be finite and positive)")
        return {"x": [0, bed_x], "y": [0, bed_y], "z": [0, max_height]}
    raise ValueError("missing axis_limits_mm and printer geometry (bed_mm, max_print_height_mm)")


def _num(section, key):
    if not isinstance(section, dict):
        return None
    raw = section.get(key)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value


def _travel(section):
    """An axis' length: position_max less position_min."""
    top = _num(section, "position_max")
    if top is None:
        return None
    try:
        bottom = float(section.get("position_min", 0))
    except (TypeError, ValueError):
        bottom = 0.0
    return top - bottom if top > bottom else None


def from_configfile(payload) -> dict:
    """Read available nozzle, bed and Z values from a Moonraker config query."""
    result = (payload or {}).get("result") if isinstance(payload, dict) else None
    status = (result or {}).get("status") if isinstance(result, dict) else None
    configfile = (status or {}).get("configfile") if isinstance(status, dict) else None
    config = (configfile or {}).get("config") if isinstance(configfile, dict) else None
    if not isinstance(config, dict):
        config = (result or {}).get("config") if isinstance(result, dict) else None
    if not isinstance(config, dict):
        return {"error": "the printer config did not include nozzle, bed, or Z"}
    found = {}
    nozzle = _num(config.get("extruder"), "nozzle_diameter")
    if nozzle is not None:
        found["nozzle_mm"] = nozzle
    bed_x = _travel(config.get("stepper_x"))
    bed_y = _travel(config.get("stepper_y"))
    mesh = config.get("bed_mesh") if isinstance(config.get("bed_mesh"), dict) else None
    if not (bed_x and bed_y) and mesh and isinstance(mesh.get("mesh_max"), str) \
            and isinstance(mesh.get("mesh_min"), str):
        try:
            max_x, max_y = (float(part) for part in mesh["mesh_max"].split(","))
            min_x, min_y = (float(part) for part in mesh["mesh_min"].split(","))
            if max_x > min_x and max_y > min_y:
                bed_x, bed_y = max_x - min_x, max_y - min_y
        except ValueError:
            logger.debug("Best-effort recovery from ValueError", exc_info=True)
    if bed_x and bed_y:
        found["bed_mm"] = [bed_x, bed_y]
    height = _num(config.get("stepper_z"), "position_max")
    if height is not None:
        found["max_z_mm"] = height
    if not found:
        return {"error": "the printer config did not include nozzle, bed, or Z"}
    return found


def _facts(model):
    """Nozzle set, bed, and max Z from a registry model."""
    nested = {}
    settings = getattr(model, "settings", None)
    if isinstance(settings, dict) and isinstance(settings.get("printer"), dict):
        nested = settings["printer"]
    bed = getattr(model, "bed_mm", None)
    if not bed:
        bed = nested.get("bed_mm")
    height = getattr(model, "max_print_height_mm", None)
    if height is None:
        height = nested.get("max_print_height_mm")
    nozzles = getattr(model, "supported_nozzle_sizes", ()) or ()
    return nozzles, bed, height


def warning_for(model, geometry) -> str:
    """Return a mismatch warning without changing the selected model."""
    if not geometry or geometry.get("error"):
        return ""
    nozzles, model_bed, model_z = _facts(model)
    bits = []
    nozzle = geometry.get("nozzle_mm")
    if nozzle is not None and nozzles and not any(abs(float(nozzle) - float(size)) < 0.02 for size in nozzles):
        bits.append(f"nozzle {float(nozzle):g} mm is not in this profile")
    bed = geometry.get("bed_mm")
    if bed and model_bed and (float(bed[0]) + 1 < float(model_bed[0]) or float(bed[1]) + 1 < float(model_bed[1])):
        bits.append("the bed is smaller than this profile")
    height = geometry.get("max_z_mm")
    if height is not None and model_z and float(height) + 1 < float(model_z):
        bits.append("max Z is lower than this profile")
    if not bits:
        return ""
    return ("; ".join(bits) + ". Apply still uses the model you picked. "
            "The generic Klipper profile can hold these numbers instead; go back and pick it if you want that. "
            "The numbers are what the printer reported, not a tuned profile.")


def bed_xy(bed: Any) -> tuple[float, float]:
    """Normalize a scalar, 2-tuple, or 3-tuple bed dimension to ``(bed_x, bed_y)``."""
    if isinstance(bed, (list, tuple)):
        if len(bed) < 2:
            raise ValueError(f'bed_mm must have at least 2 dimensions, got {bed!r}')
        bx, by = float(bed[0]), float(bed[1])
    else:
        bx = by = float(bed)
    if not (math.isfinite(bx) and math.isfinite(by) and bx > 0 and by > 0):
        raise ValueError(f'bed_mm dimensions must be finite and positive, got {bed!r}')
    return bx, by


def _exclusions_for_adapter(adapter: Any) -> list[list[float]]:
    from .. import printers
    from . import split_fit

    key = getattr(adapter, 'key', None)
    if not key:
        return []
    facts = getattr(adapter, 'facts', None)
    if isinstance(facts, dict) and key not in printers.MODELS:
        polygon = list(getattr(facts.get('bed_exclude_area'), 'value', None) or ())
        return [list(rect) for rect in split_fit._exclusion_rectangles(polygon)] if polygon else []
    return [list(rect) for rect in split_fit._declared_exclusions({'printer_model': key})]


def resolve_printer_geometry(printer_id: str | None = None, adapter: Any = None) -> dict[str, Any]:
    """Resolve the authoritative per-job geometry for ``printer_id`` / ``adapter``.

    Raises ``RuntimeError`` when the printer's build volume, clearances, or
    exclusion model cannot be resolved or are invalid.
    """
    from .. import printers, settings

    if adapter is None:
        if printer_id:
            try:
                view = settings.view_for(printer_id)
                adapter = printers.get(view['printer']['model'], view)
            except Exception as exc:
                raise RuntimeError(f'printer {printer_id!r} has no valid configured build volume: {exc}') from exc
        else:
            printer_id = settings.default_printer_id()
            adapter = printers.current()
    try:
        volume = adapter.build_volume()
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise RuntimeError(f'printer {printer_id!r} has no valid configured build volume: {exc}') from exc
    bed_x, bed_y = volume.bed_mm
    if not all(math.isfinite(v) and v > 0 for v in (bed_x, bed_y, volume.max_height_mm)):
        raise RuntimeError(f'printer {printer_id!r} has invalid configured X/Y build volume or height')
    edge_mm = float(volume.single_copy_edge_mm)
    if not math.isfinite(edge_mm) or edge_mm < 0:
        raise RuntimeError(f'printer {printer_id!r} has invalid single-copy edge clearance')
    config = getattr(adapter, 'config', None)
    if isinstance(config, dict) and isinstance(config.get('layout'), dict) and 'merge_edge_margin_mm' in config['layout']:
        raw_merge_edge = config['layout']['merge_edge_margin_mm']
    else:
        raw_merge_edge = settings.current().get('layout', {}).get('merge_edge_margin_mm', edge_mm)
    try:
        merge_edge_mm = float(raw_merge_edge)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f'printer {printer_id!r} has invalid merge edge clearance') from exc
    if not math.isfinite(merge_edge_mm) or merge_edge_mm < 0:
        raise RuntimeError(f'printer {printer_id!r} has invalid merge edge clearance')
    exclusions = _exclusions_for_adapter(adapter)
    return {
        'printer_id': printer_id,
        'model': getattr(adapter, 'key', None),
        'bed_mm': [float(bed_x), float(bed_y), float(volume.max_height_mm)],
        'single_copy_edge_mm': edge_mm,
        'merge_edge_margin_mm': merge_edge_mm,
        'exclusions_mm': [[float(v) for v in rect] for rect in exclusions],
    }


def _normalize_plan_transforms(plan: dict[str, Any]) -> dict[str, Any]:
    plates = [[str(k) for k in group] for group in (plan.get('plates') or [])]
    scale = float(plan.get('scale', 1.0))
    yaw = {str(k): float(v) for k, v in sorted((plan.get('yaw_by_object') or {}).items())}
    placement = {str(k): [float(x) for x in v] for k, v in sorted((plan.get('placement_by_object') or {}).items())}
    shifts = [
        ({str(k): [float(x) for x in v] for k, v in sorted(entry.items())} if isinstance(entry, dict) else None)
        for entry in (plan.get('shifts_by_plate') or [])
    ]
    if not any(shifts):
        shifts = []
    reorient = {str(k): v for k, v in sorted((plan.get('reorientation_by_object') or {}).items())}
    return {
        'plates': plates,
        'scale': scale,
        'yaw_by_object': yaw,
        'placement_by_object': placement,
        'shifts_by_plate': shifts,
        'reorientation_by_object': reorient,
    }


def split_plan_transform_digest(plan: dict[str, Any]) -> str:
    """Canonical SHA-256 over a split plan's plates, scale, and transformations."""
    payload = json.dumps(_normalize_plan_transforms(plan), sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def build_split_plan_binding(
    plan: dict[str, Any],
    geometry: dict[str, Any],
    source_sha256: str,
    part_keys: list[str] | set[str] | tuple[str, ...],
    decisions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind a split plan offer to its printer, configuration geometry, source, parts, and decisions."""
    from ..jobs.store import decisions_digest

    selected_slot = None
    if isinstance(decisions, dict) and decisions.get('mode') == 'single_color':
        sel = decisions.get('selection')
        if isinstance(sel, dict) and sel.get('slot') is not None:
            selected_slot = int(sel['slot'])
    return {
        'schema': 'split_plan_binding_v1',
        'printer_id': geometry.get('printer_id'),
        'printer_model': geometry.get('model'),
        'geometry': {
            'bed_mm': [float(v) for v in geometry['bed_mm'][:3]],
            'single_copy_edge_mm': float(geometry['single_copy_edge_mm']),
            'merge_edge_margin_mm': float(geometry.get('merge_edge_margin_mm', geometry['single_copy_edge_mm'])),
            'exclusions_mm': [[float(v) for v in rect] for rect in (geometry.get('exclusions_mm') or [])],
        },
        'source_sha256': str(source_sha256),
        'parts': sorted(str(k) for k in part_keys),
        'selected_slot': selected_slot,
        'color_decisions_sha256': decisions_digest(decisions) if isinstance(decisions, dict) else None,
        'plan_sha256': split_plan_transform_digest(plan),
    }


def verify_split_plan_binding(
    plan: dict[str, Any],
    *,
    printer_id: str | None,
    adapter: Any,
    geometry: dict[str, Any],
    source_sha256: str,
    expected_parts: set[str],
    slot: int,
    decision_sha: str | None,
    slice_approval: dict[str, Any] | None = None,
    job_printer_model: str | None = None,
) -> None:
    """Fail closed when a saved split plan or its approval disagrees with the current job."""
    from .slice_refusal import SliceRefusal

    def refuse(reason: str) -> SliceRefusal:
        return SliceRefusal(
            reason,
            plain='This saved split plan does not match the current printer, model, or settings; generate a fresh fit offer before slicing.',
            next_step='Resend or re-prepare the model so a new split plan can be verified and approved.',
        )

    if job_printer_model and getattr(adapter, 'key', None) and job_printer_model != adapter.key:
        raise refuse(f'split plan job printer_model {job_printer_model!r} does not match bound adapter {adapter.key!r}')
    if isinstance(slice_approval, dict):
        if slice_approval.get('printer_id') and printer_id and slice_approval.get('printer_id') != printer_id:
            raise refuse(f"split approval printer_id {slice_approval.get('printer_id')!r} does not match {printer_id!r}")
        if slice_approval.get('plates') is not None and slice_approval.get('plates') != plan.get('plates'):
            raise refuse('split approval plates do not match the saved full_size_split_plan')
        if slice_approval.get('scale') is not None and float(slice_approval['scale']) != float(plan.get('scale', 1.0)):
            raise refuse('split approval scale does not match the saved full_size_split_plan')

    if 'binding' not in plan:
        raise refuse('saved full_size_split_plan binding is missing; legacy plans require a fresh verified offer')
    binding = plan.get('binding')
    if not isinstance(binding, dict) or binding.get('schema') != 'split_plan_binding_v1':
        raise refuse('saved full_size_split_plan binding is missing or has an unknown schema')
    if binding.get('printer_id') != printer_id:
        raise refuse(f"saved full_size_split_plan is bound to printer {binding.get('printer_id')!r}, not {printer_id!r}")
    if binding.get('printer_model') != getattr(adapter, 'key', None):
        raise refuse(f"saved full_size_split_plan is bound to model {binding.get('printer_model')!r}, not {getattr(adapter, 'key', None)!r}")
    bound_geom = binding.get('geometry')
    expected_geom = {
        'bed_mm': [float(v) for v in geometry['bed_mm'][:3]],
        'single_copy_edge_mm': float(geometry['single_copy_edge_mm']),
        'merge_edge_margin_mm': float(geometry.get('merge_edge_margin_mm', geometry['single_copy_edge_mm'])),
        'exclusions_mm': [[float(v) for v in rect] for rect in (geometry.get('exclusions_mm') or [])],
    }
    if not isinstance(bound_geom, dict) or bound_geom != expected_geom:
        raise refuse('saved full_size_split_plan geometry binding does not match the target printer configuration')
    if binding.get('source_sha256') != source_sha256:
        raise refuse('saved full_size_split_plan source_sha256 does not match the source file')
    if binding.get('parts') != sorted(str(k) for k in expected_parts):
        raise refuse('saved full_size_split_plan part list does not match the source inventory')
    if binding.get('selected_slot') is not None and binding.get('selected_slot') != slot:
        raise refuse(f"saved full_size_split_plan is bound to tool/slot {binding.get('selected_slot')}, not {slot}")
    if binding.get('color_decisions_sha256') is not None and binding.get('color_decisions_sha256') != decision_sha:
        raise refuse('saved full_size_split_plan color decisions do not match the approved selection')
    try:
        actual_digest = split_plan_transform_digest(plan)
    except (TypeError, ValueError) as exc:
        raise refuse(f'saved full_size_split_plan transforms are malformed: {exc}') from exc
    if binding.get('plan_sha256') != actual_digest:
        raise refuse('saved full_size_split_plan transform digest mismatch; the plan was altered after binding')


def check_exclusions_for_hulls(hulls_by_oid: dict[str, list[tuple[float, float]]], exclusions: list[tuple[float, float, float, float]]) -> None:
    """Raise ``RuntimeError`` if any placed object hull overlaps a declared bed exclusion."""
    if not exclusions:
        return
    from . import plate_merge

    rects = [plate_merge._rect_polygon(tuple(float(v) for v in rect)) for rect in exclusions]
    for oid, hull in hulls_by_oid.items():
        if len(hull) < 3:
            xs = [p[0] for p in hull] or [0.0]
            ys = [p[1] for p in hull] or [0.0]
            hull_poly = plate_merge._rect_polygon((min(xs), min(ys), max(xs), max(ys)))
        else:
            hull_poly = hull
        for rect_poly in rects:
            if plate_merge._polygons_overlap(hull_poly, rect_poly):
                raise RuntimeError(f'placed object {oid} overlaps a declared bed exclusion')


def validate_split_plan_placements(
    source: str | Path,
    plan: dict[str, Any],
    geometry: dict[str, Any],
    manifest: dict[str, Any] | None = None,
) -> None:
    """Validate every plate's serialized transforms against the exact export rules.

    Round-trips ``plan`` through JSON so floating-point serialization is checked
    before an offer is presented or sliced.
    """
    from . import color_geometry, orca_adapter, source_colors

    serialized = json.loads(json.dumps(plan))
    if not isinstance(serialized, dict):
        raise RuntimeError('split plan must be a mapping')
    raw_volume = geometry.get('bed_mm')
    if not isinstance(raw_volume, (list, tuple)) or len(raw_volume) < 3:
        raise RuntimeError('printer geometry requires independent X/Y/Z bed dimensions')
    bed_x, bed_y, bed_z = (float(raw_volume[i]) for i in range(3))
    margin = float(geometry['single_copy_edge_mm'])
    exclusions = [tuple(float(v) for v in rect) for rect in (geometry.get('exclusions_mm') or [])]
    if manifest is None:
        manifest = source_colors.inventory(source)
    key_to_object = {part['key']: str(part['object_id']) for part in manifest.get('parts') or []}
    plates = serialized.get('plates') or []
    if not plates:
        raise RuntimeError('split plan has no plates')
    yaw_by_object = serialized.get('yaw_by_object') or {}
    placement_by_object = serialized.get('placement_by_object') or {}
    reorientation_by_object = serialized.get('reorientation_by_object') or {}
    shifts_by_plate = serialized.get('shifts_by_plate') or []
    plan_scale = float(serialized.get('scale', 1.0))

    flattened = color_geometry._flatten_core_assemblies(source)
    with zipfile.ZipFile(flattened) as archive:
        for index, keys in enumerate(plates, 1):
            selected = {key_to_object[k] for k in keys}
            turned = {oid for oid in selected if oid in yaw_by_object}
            placed = {oid for oid in selected if oid in placement_by_object}
            reoriented = {oid for oid in selected if oid in reorientation_by_object}
            shifts_entry = shifts_by_plate[index - 1] if index - 1 < len(shifts_by_plate) else None

            fit = None
            worlds: dict[str, list[float]] = {}
            placement = None
            if turned:
                if len(turned) == 1 and selected == turned:
                    deg = float(yaw_by_object[next(iter(turned))])
                    rad = math.radians(deg)
                    c, s = math.cos(rad), math.sin(rad)
                    fit = {'scale': plan_scale, 'rotation': [c, -s, 0.0, s, c, 0.0, 0.0, 0.0, 1.0]}
                else:
                    if shifts_entry is None:
                        raise RuntimeError(f'plate {index}: shared turn without recorded shifts')
                    for oid in sorted(turned):
                        rad = math.radians(float(yaw_by_object[oid]))
                        c, s = math.cos(rad), math.sin(rad)
                        worlds[oid] = [c, -s, 0.0, s, c, 0.0, 0.0, 0.0, 1.0]
            if placed:
                if len(placed) != 1 or selected != placed:
                    raise RuntimeError(f'plate {index}: placement recorded for non-solo plate')
                raw_pos = placement_by_object[next(iter(placed))]
                placement = [float(raw_pos[0]), float(raw_pos[1])]
                fit = {**(fit or {'scale': 1.0}), 'placement_mm': placement}
            if reoriented:
                if len(reoriented) == 1 and selected == reoriented:
                    if shifts_entry is not None:
                        raise RuntimeError(f'plate {index}: solo reorientation cannot also carry shifts')
                    rec = reorientation_by_object[next(iter(reoriented))]
                    fit = {'scale': 1.0, 'rotation': [float(v) for v in rec['rotation']],
                           **({'placement_mm': placement} if placement is not None else {})}
                else:
                    if shifts_entry is None:
                        raise RuntimeError(f'plate {index}: shared reorientation without recorded shifts')
                    for oid in sorted(reoriented):
                        worlds[oid] = [float(v) for v in reorientation_by_object[oid]['rotation']]
            if fit is None and plan_scale < 1.0:
                fit = {'scale': plan_scale}

            if shifts_entry is not None:
                if set(shifts_entry) != selected:
                    raise RuntimeError(f'plate {index}: shifts do not match plate objects')
                shift_map = {str(k): [float(v) for v in vals] for k, vals in shifts_entry.items()}
                hulls_by_oid = {}
                for oid in sorted(selected):
                    rotation = worlds.get(oid)
                    mat = color_geometry.fit_transform({'rotation': rotation}) if rotation is not None else None
                    own = color_geometry._world_bounds(archive, {oid}, mat)
                    box = [(min(b[a][0] for b in own), max(b[a][1] for b in own)) for a in range(3)]
                    moved = [(box[a][0] + shift_map[oid][a], box[a][1] + shift_map[oid][a]) for a in range(3)]
                    if (moved[0][0] < 0 or moved[0][1] > bed_x - margin
                            or moved[1][0] < 0 or moved[1][1] > bed_y - margin
                            or moved[2][0] < -1e-3):
                        raise RuntimeError(
                            f'plate {index} object {oid} merged placement ({moved[0][0]:.6f}..{moved[0][1]:.6f}, '
                            f'{moved[1][0]:.6f}..{moved[1][1]:.6f}) exceeds {bed_x:g}x{bed_y:g} mm bed with {margin:g} mm edge'
                        )
                    if moved[2][1] > bed_z:
                        raise RuntimeError(f'plate {index} object {oid} height {moved[2][1]:.6f} exceeds {bed_z:g} mm')
                    if exclusions:
                        pts = color_geometry._world_points(archive, {oid}, mat)
                        shifted_xy = [(p[0] + shift_map[oid][0], p[1] + shift_map[oid][1]) for p in pts]
                        hulls_by_oid[oid] = orca_adapter._hull(shifted_xy)
                check_exclusions_for_hulls(hulls_by_oid, exclusions)
            else:
                world = color_geometry.fit_transform(fit)
                boxes = color_geometry._world_bounds(archive, selected, world)
                minimum = [min(b[a][0] for b in boxes) for a in range(3)]
                maximum = [max(b[a][1] for b in boxes) for a in range(3)]
                if maximum[2] - minimum[2] > bed_z:
                    raise RuntimeError(f'plate {index} height {maximum[2] - minimum[2]:.6f} exceeds {bed_z:g} mm')
                if world is not None and any(b[2][0] - minimum[2] > 0.05 for b in boxes):
                    raise RuntimeError(f'plate {index} resized layout lifts a part off the bed')
                if placement is not None:
                    shift = [placement[0] - minimum[0], placement[1] - minimum[1], -minimum[2]]
                elif (all(minimum[a] >= margin and maximum[a] <= (bed_x, bed_y)[a] - margin for a in range(2))
                      and abs(minimum[2]) < 1e-3):
                    shift = [0.0, 0.0, 0.0]
                else:
                    shift = [bed_x / 2 - (minimum[0] + maximum[0]) / 2,
                             bed_y / 2 - (minimum[1] + maximum[1]) / 2, -minimum[2]]
                placed_xy = [(minimum[a] + shift[a], maximum[a] + shift[a]) for a in range(2)]
                if any(high > (bed_x, bed_y)[a] - margin or low < 0 for a, (low, high) in enumerate(placed_xy)):
                    raise RuntimeError(
                        f'plate {index} placement ({placed_xy[0][0]:.6f}..{placed_xy[0][1]:.6f}, '
                        f'{placed_xy[1][0]:.6f}..{placed_xy[1][1]:.6f}) exceeds {bed_x:g}x{bed_y:g} mm bed with {margin:g} mm edge'
                    )
                if placement is not None and any(abs(placed_xy[a][0] - placement[a]) > 1e-6 for a in range(2)):
                    raise RuntimeError(f'plate {index} did not start at recorded placement')
                if exclusions:
                    hulls_by_oid = {}
                    for oid in sorted(selected):
                        pts = color_geometry._world_points(archive, {oid}, world)
                        shifted_xy = [(p[0] + shift[0], p[1] + shift[1]) for p in pts]
                        hulls_by_oid[oid] = orca_adapter._hull(shifted_xy)
                    check_exclusions_for_hulls(hulls_by_oid, exclusions)
