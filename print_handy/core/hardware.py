"""Per-printer hardware resolution and provenance (#2232).

One order everywhere a printer's nozzle is read:
1. Hardware record (the printer's persisted state record: what is fitted)
2. Entry config (a value the operator set in the printer's roster entry or settings view)
3. Model default (from the printer model registry)

The build plate and the bed geometry have no record of their own in most installs, so they read the
entry config first. No silent hard-coded guess is returned when no layer supplies a value, and every
resolver returns the source label alongside the value so slice logs and preparation messages can
name a fallback. The slice and every check of its G-code resolve the nozzle type through
``fitted_nozzle_type``, so they cannot disagree about the nozzle-type temperature offset.
"""
from __future__ import annotations

import logging
import math

from . import build_plate, nozzle

logger = logging.getLogger(__name__)

SOURCE_ENTRY_CONFIG = "entry config"
SOURCE_HARDWARE_RECORD = "hardware record"
SOURCE_MODEL_DEFAULT = "model default"
SOURCE_UNSET = "unset"


def model_for(view, model=None):
    """Return the PrinterModel for ``view``, or ``model`` when already given."""
    if model is not None:
        return model
    model_key = ((view or {}).get("printer") or {}).get("model")
    if not isinstance(model_key, str) or not model_key:
        return None
    from .. import printers
    return printers.MODELS.get(model_key)


def model_printer_defaults(model) -> dict:
    """The model's own ``[printer]`` defaults, or {} for no model or a stand-in that declares none."""
    defaults = getattr(model, "defaults", None)
    if not callable(defaults):
        return {}
    printer = (defaults() or {}).get("printer")
    return printer if isinstance(printer, dict) else {}


def model_default_nozzle_type(model) -> str | None:
    """The model's declared default nozzle type, else brass if supported, else its first type."""
    if model is None:
        return None
    declared = model_printer_defaults(model).get("nozzle_type")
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


def _named_type(value) -> str | None:
    """A nozzle type string that names a type ("stock" only says the factory nozzle is fitted)."""
    if isinstance(value, str) and value.strip() and value.strip().lower() != "stock":
        return value.strip()
    return None


def resolve_nozzle_type(view, state=None, *, model=None, tool_index: int | None = None) -> tuple[str, str]:
    """Resolve ``(canonical_nozzle_type, source)``: hardware record, then entry config, then model default.

    The hardware record is what is fitted: a type it names wins (catduck's call on #2232, so a nozzle
    change recorded through the bot is never overridden by an older setting). A record that names no
    type, or says ``"stock"`` (the factory nozzle, type unconfirmed), takes this printer's configured
    ``nozzle_type`` (its per-toolhead entry first when ``tool_index`` is given), then the model's own
    default. A loaded settings view says whether the operator set the key; otherwise its value is the
    model default the loader merged in and is reported as such.

    Raises ``nozzle.NozzleError`` when no layer supplies a nozzle type (never guesses hardened steel).
    """
    m = model_for(view, model)
    printer = (view or {}).get("printer") or {}
    recorded = _named_type(((state or {}).get("nozzle") or {}).get("type")) if isinstance(state, dict) else None
    if recorded:
        return nozzle.normalize_nozzle_type(recorded, model=m, config=view), SOURCE_HARDWARE_RECORD
    if tool_index is not None:
        toolheads = printer.get("toolheads")
        if isinstance(toolheads, list) and 0 <= tool_index < len(toolheads):
            entry = toolheads[tool_index]
            if isinstance(entry, dict) and _named_type(entry.get("nozzle_type")):
                return nozzle.normalize_nozzle_type(entry["nozzle_type"], model=m, config=view), SOURCE_ENTRY_CONFIG
    configured = _named_type(printer.get("nozzle_type"))
    if configured:
        explicit = _explicit_keys(view)
        source = SOURCE_ENTRY_CONFIG if explicit is None or "nozzle_type" in explicit else SOURCE_MODEL_DEFAULT
        return nozzle.normalize_nozzle_type(configured, model=m, config=view), source
    default_type = model_default_nozzle_type(m)
    if default_type:
        return nozzle.normalize_nozzle_type(default_type, model=m, config=view), SOURCE_MODEL_DEFAULT
    raise nozzle.NozzleError(
        "nozzle type is not configured, not recorded in the hardware record, and the printer model is unknown"
    )


def view_for_state(state=None, *, adapter=None, view=None, printer_id=None):
    """The settings view of the printer a state belongs to.

    In order: the given view, the adapter's own config, the roster entry the caller or the state names,
    and last the default printer's view. No id means the default printer everywhere a record is loaded
    (``printer_state.load()``), so a state with no identity is the default printer's.
    """
    if isinstance(view, dict):
        return view
    config = getattr(adapter, "config", None)
    if isinstance(config, dict):
        return config
    from .. import settings
    wanted = printer_id or (state.get("printer_id") if isinstance(state, dict) else None)
    if wanted:
        try:
            return settings.view_for(wanted)
        except (KeyError, settings.SettingsError):
            logger.debug("no roster entry %r for the hardware view; using the default printer's", wanted)
    return settings.current()


def fitted_nozzle_type(state=None, *, adapter=None, view=None, printer_id=None) -> str:
    """The canonical nozzle type a job on this printer is sliced and verified against.

    One answer for the slice and for every check of its G-code: a verifier that resolved the type
    another way would compute another nozzle-type temperature offset and refuse a correct file.
    Raises ``nozzle.NozzleError`` when nothing names a type.
    """
    resolved_view = view_for_state(state, adapter=adapter, view=view, printer_id=printer_id)
    resolved, _source = resolve_nozzle_type(resolved_view, state, model=getattr(adapter, "model", None))
    return resolved


def _tool_count(view, model) -> int:
    """This printer's toolhead count: its setting, else the model's own, else one."""
    for source in ((view or {}).get("printer") or {}, model_printer_defaults(model)):
        count = source.get("tool_count")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 1:
            return count
    return 1


def toolhead_diameters(view, *, model=None) -> list[float] | None:
    """Each head's configured nozzle diameter, or ``None`` unless ``toolheads`` names one for every head.

    The one configured size a slice accepts without a recorded diameter: an operator who wrote a
    size against each toolhead has said what is fitted on each. A list that leaves any head out
    is not that statement, and a slice never fills the gap with a guess.
    """
    m = model_for(view, model)
    toolheads = ((view or {}).get("printer") or {}).get("toolheads")
    count = _tool_count(view, m)
    if count < 2 or not isinstance(toolheads, list) or len(toolheads) != count:
        return None
    sizes = [_positive_number(entry.get("nozzle_diameter_mm")) if isinstance(entry, dict) else None
             for entry in toolheads]
    return None if any(size is None for size in sizes) else [float(size) for size in sizes]


def resolve_nozzle_diameter(view, state=None, *, model=None, tool_index: int | None = None,
                            allow_model_default: bool = False) -> tuple[float | None, str | None]:
    """Resolve ``(diameter_mm, source)``: the hardware record's, and what stands in for it.

    A slice takes the recorded diameter, as it always has: the printer-wide configured or stock
    size is a statement about what should be fitted, not what is. With no recorded diameter a
    slice has one other answer, the ``toolheads`` entry when it names a size for every head (see
    :func:`toolhead_diameters`); otherwise the answer is ``(None, None)`` and the slice refuses
    with the repair command. The printer's configured diameter still reaches the record, because
    a new record is seeded from this printer's settings. ``allow_model_default`` (the dashboard)
    also answers with what the settings say when the record names none: the per-toolhead entry,
    the diameter the operator set, then the model's own.
    """
    m = model_for(view, model)
    printer = (view or {}).get("printer") or {}
    from .printer_state import recorded_nozzle_diameter
    recorded = recorded_nozzle_diameter(state) if isinstance(state, dict) else None
    if recorded is not None:
        return float(recorded), SOURCE_HARDWARE_RECORD
    if not allow_model_default:
        per_head = toolhead_diameters(view, model=m)
        if per_head is None:
            return None, None
        index = tool_index if tool_index is not None and 0 <= tool_index < len(per_head) else 0
        return per_head[index], SOURCE_ENTRY_CONFIG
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
    model_dia = _positive_number(model_printer_defaults(m).get("nozzle_diameter_mm"))
    if model_dia is not None:
        return model_dia, SOURCE_MODEL_DEFAULT
    if cfg_dia is not None:
        return cfg_dia, SOURCE_MODEL_DEFAULT
    return None, None


class JobToolNozzleError(nozzle.NozzleError):
    """The toolheads a job uses do not resolve to one nozzle size.

    ``sizes`` maps each named tool index (0-based) to its nozzle diameter, or to ``None`` for a
    tool this printer has no head for.
    """

    def __init__(self, message: str, sizes: dict[int, float | None]):
        super().__init__(message)
        self.sizes = dict(sizes)


def job_tool_indexes(decisions) -> list[int]:
    """The 0-based toolheads a job's color decisions name, sorted: position n is tool n - 1.

    No decisions name no toolhead. A pick that names no whole positive position, or decisions of
    another shape, raise ``ValueError``: leaving one out would answer for fewer toolheads than the
    job prints with.
    """
    if not decisions:
        return []
    mode = decisions.get("mode") if isinstance(decisions, dict) else None
    choices = decisions.get("choices") if mode == "per_part" else None
    if mode == "single_color":
        rows = [decisions.get("selection")]
    elif isinstance(choices, dict) and choices:
        rows = list(choices.values())
    else:
        raise ValueError("color decisions name no toolhead: choose single_color or per_part selections")
    slots = set()
    for row in rows:
        slot = row.get("slot") if isinstance(row, dict) else None
        if type(slot) is not int or slot < 1:
            raise ValueError(f"filament slot must be an integer from 1: a color pick names toolhead {slot!r}")
        slots.add(slot)
    return sorted(slot - 1 for slot in slots)


def resolve_job_nozzle_diameter(view, state=None, *, model=None,
                                tools=None) -> tuple[float | None, str | None]:
    """Resolve ``(diameter_mm, source)`` for the toolheads one job prints with.

    ``tools`` are the job's 0-based tool indexes. The hardware record names one nozzle for the
    whole printer, so a recorded diameter answers for every tool. Without one, each named tool
    answers from its own ``toolheads`` entry (see :func:`toolhead_diameters`), never from the
    first head's: a job on toolhead 3 is sliced for toolhead 3's nozzle. One job has one layer
    height and line width, so tools of different sizes, or a tool the printer has no head for,
    raise :class:`JobToolNozzleError` instead of taking one of the sizes.

    A job that names no tool (a printer with one nozzle, or a slice with no tool channel, which
    prints with the first head) resolves exactly like :func:`resolve_nozzle_diameter`.
    """
    diameter, source = resolve_nozzle_diameter(view, state, model=model, allow_model_default=False)
    named = sorted({int(tool) for tool in (tools or ())})
    if diameter is None or source == SOURCE_HARDWARE_RECORD or not named:
        return diameter, source
    per_head = toolhead_diameters(view, model=model_for(view, model))
    if per_head is None:
        return diameter, source
    sizes = {tool: (per_head[tool] if 0 <= tool < len(per_head) else None) for tool in named}
    unknown = [tool for tool, size in sizes.items() if size is None]
    if unknown:
        raise JobToolNozzleError(
            "no toolhead " + ", ".join(str(tool + 1) for tool in unknown)
            + f" on this printer ({len(per_head)} toolheads configured)", sizes)
    if max(sizes.values()) - min(sizes.values()) > 1e-3:
        raise JobToolNozzleError(
            "the job's toolheads carry different nozzle sizes: "
            + ", ".join(f"toolhead {tool + 1} {size:g} mm" for tool, size in sizes.items()), sizes)
    return sizes[named[0]], SOURCE_ENTRY_CONFIG


def resolve_toolheads(view, state=None, *, model=None, fallback_diameter: float | None = None,
                      fallback_type: str | None = None, tool_count: int | None = None) -> list[dict]:
    """Resolve per-toolhead nozzle type and diameter (with sources) for all ``tool_count`` heads.

    Each head resolves like the printer does (record, entry config, model default), reading its own
    ``toolheads`` entry before the printer-wide setting. The record names one nozzle for the whole
    printer, so a recorded type or diameter applies to every head and a per-toolhead entry answers
    only where the record names none. ``fallback_*`` are the slice's own resolved nozzle: with a
    ``fallback_diameter`` a head takes its own size only from the record or from a ``toolheads``
    entry that names every head, and the fallback otherwise; a head nothing names a type for
    takes ``fallback_type``.
    """
    m = model_for(view, model)
    count = tool_count if tool_count is not None else _tool_count(view, m)
    resolved = []
    for index in range(int(count)):
        try:
            nt, nt_src = resolve_nozzle_type(view, state, model=m, tool_index=index)
        except nozzle.NozzleError:
            nt, nt_src = fallback_type, None
        nd, nd_src = resolve_nozzle_diameter(view, state, model=m, tool_index=index,
                                             allow_model_default=fallback_diameter is None)
        if nd is None and fallback_diameter is not None:
            nd, nd_src = float(fallback_diameter), None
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
        except build_plate.BuildPlateError as exc:
            logger.warning("ignoring the hardware record's build plate: %s", exc)
            recorded = None
        if recorded:
            return recorded, SOURCE_HARDWARE_RECORD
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

    model_printer = model_printer_defaults(m)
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
