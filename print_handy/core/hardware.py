"""Per-printer hardware resolution and provenance (#2232).

Single precedence order everywhere a printer's hardware is read:
1. Entry config (explicit value in the printer's roster entry or settings view)
2. Hardware record (the printer's persisted state record)
3. Model default (from the printer model registry)

No silent hard-coded guess is returned when none of the three supplies a value,
and every resolver returns the source label alongside the resolved value so
slice logs and preparation messages can name fallbacks explicitly.
"""
from __future__ import annotations

import math

from . import build_plate, nozzle

SOURCE_ENTRY_CONFIG = "entry config"
SOURCE_HARDWARE_RECORD = "hardware record"
SOURCE_MODEL_DEFAULT = "model default"
SOURCE_UNSET = "unset"


def model_for(view, model=None):
    """Return the PrinterModel for ``view``, or ``model`` when already given."""
    if model is not None:
        return model
    model_key = ((view or {}).get("printer") or {}).get("model")
    if not model_key:
        return None
    try:
        from .. import printers
        return printers.MODELS.get(model_key)
    except Exception:
        return None


def model_default_nozzle_type(model) -> str | None:
    """The model's declared default nozzle type, else brass if supported, else its first type."""
    if model is None:
        return None
    declared = (model.defaults().get("printer") or {}).get("nozzle_type")
    if isinstance(declared, str) and declared.strip() and declared.strip().lower() != "stock":
        return declared.strip()
    types = tuple(getattr(model, "supported_nozzle_types", ()) or ())
    if not types:
        return None
    return "brass" if "brass" in types else types[0]


def _explicit_keys(view):
    from .. import settings
    return settings.explicit_hardware_keys(view)


def _positive_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) and fval > 0 else None


def resolve_nozzle_type(view, state=None, *, model=None, tool_index: int | None = None) -> tuple[str, str]:
    """Resolve ``(canonical_nozzle_type, source)`` with entry config > hardware record > model default.

    Raises ``nozzle.NozzleError`` when no layer supplies a nozzle type (never guesses hardened steel).
    """
    m = model_for(view, model)
    printer = (view or {}).get("printer") or {}
    if tool_index is not None:
        toolheads = printer.get("toolheads")
        if isinstance(toolheads, list) and 0 <= tool_index < len(toolheads):
            entry = toolheads[tool_index]
            if isinstance(entry, dict) and isinstance(entry.get("nozzle_type"), str) and entry["nozzle_type"].strip():
                return nozzle.normalize_nozzle_type(entry["nozzle_type"], model=m, config=view), SOURCE_ENTRY_CONFIG
    explicit = _explicit_keys(view)
    cfg_type = printer.get("nozzle_type")
    cfg_present = isinstance(cfg_type, str) and cfg_type.strip() and cfg_type.strip().lower() != "stock"
    is_explicit_entry = (
        (explicit is not None and "nozzle_type" in explicit and cfg_present)
        or (explicit is None and cfg_present)
    )
    if is_explicit_entry:
        return nozzle.normalize_nozzle_type(cfg_type, model=m, config=view), SOURCE_ENTRY_CONFIG
    recorded = ((state or {}).get("nozzle") or {}).get("type") if isinstance(state, dict) else None
    if isinstance(recorded, str) and recorded.strip() and recorded.strip().lower() != "stock":
        return nozzle.normalize_nozzle_type(recorded, model=m, config=view), SOURCE_HARDWARE_RECORD
    default_type = model_default_nozzle_type(m)
    if default_type:
        return nozzle.normalize_nozzle_type(default_type, model=m, config=view), SOURCE_MODEL_DEFAULT
    raise nozzle.NozzleError(
        "nozzle type is not configured, not recorded in the hardware record, and the printer model is unknown"
    )


def resolve_nozzle_diameter(view, state=None, *, model=None, tool_index: int | None = None,
                            allow_model_default: bool = False) -> tuple[float | None, str | None]:
    """Resolve ``(diameter_mm, source)`` with entry config > hardware record > model default.

    When ``allow_model_default`` is False (the slice guard for missing nozzles), returns ``(None, None)``
    if neither entry config nor the hardware record names a valid diameter.
    """
    m = model_for(view, model)
    printer = (view or {}).get("printer") or {}
    if tool_index is not None:
        toolheads = printer.get("toolheads")
        if isinstance(toolheads, list) and 0 <= tool_index < len(toolheads):
            entry = toolheads[tool_index]
            if isinstance(entry, dict):
                val = _positive_number(entry.get("nozzle_diameter_mm"))
                if val is not None:
                    return val, SOURCE_ENTRY_CONFIG
    explicit = _explicit_keys(view)
    cfg_dia = _positive_number(printer.get("nozzle_diameter_mm"))
    if explicit is not None and "nozzle_diameter_mm" in explicit and cfg_dia is not None:
        return cfg_dia, SOURCE_ENTRY_CONFIG
    from .printer_state import recorded_nozzle_diameter
    recorded = recorded_nozzle_diameter(state) if isinstance(state, dict) else None
    if recorded is not None:
        return float(recorded), SOURCE_HARDWARE_RECORD
    if not allow_model_default:
        return None, None
    model_dia = _positive_number(((m.defaults().get("printer") or {}).get("nozzle_diameter_mm")) if m else None)
    if model_dia is not None:
        return model_dia, SOURCE_MODEL_DEFAULT
    if cfg_dia is not None:
        return cfg_dia, SOURCE_MODEL_DEFAULT
    return None, None


def resolve_toolheads(view, state=None, *, model=None, fallback_diameter: float | None = None,
                      fallback_type: str | None = None, tool_count: int | None = None) -> list[dict]:
    """Resolve per-toolhead nozzle type and diameter (with sources) for all ``tool_count`` heads."""
    m = model_for(view, model)
    printer = (view or {}).get("printer") or {}
    count = tool_count
    if count is None:
        count = printer.get("tool_count")
        if not isinstance(count, int) or count < 1:
            count = int(((m.defaults().get("printer") or {}).get("tool_count")) if m else 1) or 1
    base_dia, base_dia_src = (
        (float(fallback_diameter), SOURCE_HARDWARE_RECORD)
        if fallback_diameter is not None
        else resolve_nozzle_diameter(view, state, model=m, allow_model_default=True)
    )
    if fallback_type is not None:
        base_type, base_type_src = fallback_type, None
    else:
        try:
            base_type, base_type_src = resolve_nozzle_type(view, state, model=m)
        except nozzle.NozzleError:
            base_type, base_type_src = None, None
    toolheads = printer.get("toolheads")
    resolved = []
    for index in range(int(count)):
        entry = toolheads[index] if isinstance(toolheads, list) and index < len(toolheads) and isinstance(toolheads[index], dict) else {}
        if isinstance(entry.get("nozzle_type"), str) and entry["nozzle_type"].strip():
            nt = nozzle.normalize_nozzle_type(entry["nozzle_type"], model=m, config=view)
            nt_src = SOURCE_ENTRY_CONFIG
        else:
            nt, nt_src = base_type, base_type_src
        th_dia = _positive_number(entry.get("nozzle_diameter_mm"))
        if th_dia is not None:
            nd, nd_src = th_dia, SOURCE_ENTRY_CONFIG
        else:
            nd, nd_src = base_dia, base_dia_src
        resolved.append({
            "index": index,
            "nozzle_type": nt,
            "nozzle_type_source": nt_src,
            "nozzle_diameter_mm": nd,
            "nozzle_diameter_source": nd_src,
        })
    return resolved


def resolve_build_plate(view, state=None) -> tuple[str | None, str]:
    """Resolve ``(plate_key_or_none, source)``: entry config > hardware record > unset."""
    plate = build_plate.plate_from_config(view)
    if plate:
        return plate, SOURCE_ENTRY_CONFIG
    if isinstance(state, dict) and state.get("build_plate"):
        try:
            recorded = build_plate.normalize(state.get("build_plate"))
            if recorded:
                return recorded, SOURCE_HARDWARE_RECORD
        except build_plate.BuildPlateError:
            pass
    return None, SOURCE_UNSET


def resolve_bed_geometry(view, state=None, *, model=None) -> tuple[list[float] | None, float | None, str]:
    """Resolve ``(bed_mm, max_print_height_mm, source)``: entry config > hardware record > model default."""
    m = model_for(view, model)
    printer = (view or {}).get("printer") or {}
    explicit = _explicit_keys(view)

    def _valid_bed(raw):
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            x, y = _positive_number(raw[0]), _positive_number(raw[1])
            if x is not None and y is not None:
                return [x, y]
        return None

    cfg_bed = _valid_bed(printer.get("bed_mm"))
    cfg_h = _positive_number(printer.get("max_print_height_mm"))
    bed_explicit = (explicit is not None and "bed_mm" in explicit) or (explicit is None and cfg_bed is not None)
    h_explicit = (explicit is not None and "max_print_height_mm" in explicit) or (explicit is None and cfg_h is not None)

    rec_bed = _valid_bed((state or {}).get("bed_mm")) if isinstance(state, dict) else None
    rec_h = _positive_number((state or {}).get("max_print_height_mm")) if isinstance(state, dict) else None

    model_printer = (m.defaults().get("printer") or {}) if m else {}
    def_bed = _valid_bed(model_printer.get("bed_mm"))
    def_h = _positive_number(model_printer.get("max_print_height_mm"))

    if bed_explicit and cfg_bed is not None:
        bed, bed_src = cfg_bed, SOURCE_ENTRY_CONFIG
    elif rec_bed is not None:
        bed, bed_src = rec_bed, SOURCE_HARDWARE_RECORD
    else:
        bed, bed_src = (def_bed or cfg_bed), SOURCE_MODEL_DEFAULT

    if h_explicit and cfg_h is not None:
        height, h_src = cfg_h, SOURCE_ENTRY_CONFIG
    elif rec_h is not None:
        height, h_src = rec_h, SOURCE_HARDWARE_RECORD
    else:
        height, h_src = (def_h or cfg_h), SOURCE_MODEL_DEFAULT

    source = bed_src if bed_src == h_src else f"bed {bed_src}, height {h_src}"
    return bed, height, source
