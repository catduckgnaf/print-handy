"""Initialize and repair one printer's hardware record without losing its slots (#2117, phase 1).

A record that holds only ``filament_slots`` is valid inventory but not proof that the printer can
slice. This module classifies a record, says which mandatory facts are missing (with the command
that supplies each), and repairs it from facts the operator supplies or the printer itself reports.
It never invents a fact: a nozzle diameter or type is never taken from a model default, another
printer or the configured size. The diameter may come from this printer's own Moonraker readback
(``extruder``..``extruderN`` ``nozzle_diameter``, labelled source ``printer``); the nozzle type
(material) only from the operator. Geometry (bed, height) comes from the same printer's own
settings view and is labelled so.

The repair is previewable (:func:`plan`), atomic and reversible (:func:`apply` writes a backup and
a journal first, then one atomic replace; :func:`rollback` restores the backup), and safe to repeat
(a second apply with the same facts changes nothing). Everything runs under the record's
interprocess lock, the same one spool sync and the listener use, so a slot update cannot be lost.

Provenance lives beside the facts in ``fact_provenance``: ``{"nozzle.diameter_mm": {"source":
"operator", "recorded_at": "...", "value": 0.4}}``. A supplied value that disagrees with a recorded
one is a conflict and is not applied unless the operator says ``replace``.

Operator command (no JSON editing)::

    python3 -m print_handy.core.printer_state repair --printer ID --nozzle 0.4 --nozzle-type brass
    ... repair --printer ID --from-printer --nozzle-type hardened_steel --apply
    ... repair --printer ID --nozzle 0.4 --nozzle-type brass --apply
    ... repair --printer ID --rollback
"""
from __future__ import annotations

import copy
import datetime
import json
import math
import os
from pathlib import Path

from ..printers import calibration_requirements
from . import printer_state
from .nozzle import NozzleError, normalize_nozzle_type, parse_nozzle_diameter

# Record states, from most to least healthy.
READY = "ready"              # every mandatory slice fact is recorded
INCOMPLETE = "incomplete"    # readable, some mandatory facts missing (a slots-only record is this)
ABSENT = "absent"            # no record file
CORRUPT = "corrupt"          # the file exists but is not a JSON object
INTERRUPTED = "interrupted"  # a repair journal is left behind by a run that did not finish

SOURCE_OPERATOR = "operator"
SOURCE_SETTINGS = "settings"
SOURCE_PRINTER = "printer"   # read live from this printer's own Moonraker

# Mandatory facts for slicing. Nozzle facts are never defaulted; geometry comes from this
# printer's own settings view when the operator does not state it.
MANDATORY = ("nozzle.diameter_mm", "nozzle.type", "bed_mm", "max_print_height_mm")
START_RECORD_FACTS = ("moonraker_url", "axis_limits_mm")

_RECOVERY = {
    "nozzle.diameter_mm": "--from-printer  (read it from the printer), or --nozzle <mm>  "
                          "(the diameter of the nozzle installed now, e.g. 0.4)",
    "nozzle.type": "--nozzle-type <type>  (e.g. brass, hardened_steel; 'stock' does not say which)",
    "bed_mm": "--bed <x> <y>  (printable bed size in mm)",
    "max_print_height_mm": "--height <mm>  (maximum print height)",
    "moonraker_url": "settings view  (this printer's Moonraker URL)",
    "axis_limits_mm": "--from-printer  (read this printer's Klipper position_min/position_max)",
}


class RepairError(RuntimeError):
    """A repair that refuses before writing. Nothing changed when this is raised."""


def _now():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _paths(printer_id):
    record = printer_state.state_path(printer_id)
    return (record, record.with_name(record.name + ".repair-journal"),
            record.with_name(record.name + ".pre-repair"))


def _meta_path(record_path):
    return record_path.with_name(record_path.name + ".pre-repair.meta")


def _sha(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def _serialized(record):
    """The exact bytes printer_state.atomic_write_json writes for ``record``."""
    return (json.dumps(record, indent=2) + "\n").encode()


def _read(record_path):
    """(state, raw_bytes). state is ABSENT/CORRUPT marker string or a dict."""
    try:
        raw = Path(record_path).read_bytes()
    except FileNotFoundError:
        return ABSENT, None
    try:
        data = json.loads(raw)
    except ValueError:
        return CORRUPT, raw
    if not isinstance(data, dict):
        return CORRUPT, raw
    return data, raw


def _get(record, dotted):
    node = record
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _has(record, dotted):
    """Whether the dotted fact is present at all, valid or not (a present null counts)."""
    node = record
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def _put(record, dotted, value):
    parts = dotted.split(".")
    node = record
    overwritten_parents = []
    prefix = []
    for part in parts[:-1]:
        prefix.append(part)
        child = node.get(part)
        if not isinstance(child, dict):
            if part in node:
                overwritten_parents.append({"path": ".".join(prefix), "value": copy.deepcopy(child)})
            child = node[part] = {}
        node = child
    node[parts[-1]] = value
    return overwritten_parents


def _positive_finite(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value) and value > 0
    except (OverflowError, TypeError):
        return False


def fact_problem(record, key):
    """Why ``key`` is not a usable recorded fact, or None. Never raises."""
    value = _get(record, key)
    if value is None:
        return "not recorded"
    if key == "moonraker_url":
        return None if isinstance(value, str) and value.strip() else "not a configured Moonraker URL"
    if key == "axis_limits_mm":
        return None if _valid_axis_limits(value) else "not three finite increasing Klipper axis bounds"
    if key == "nozzle.diameter_mm":
        return None if printer_state.recorded_nozzle_diameter(record) is not None else (
            f"{value!r} is not a finite diameter above zero")
    if key == "nozzle.type":
        if not isinstance(value, str) or value.strip().lower() in ("", "stock"):
            return "unconfirmed: 'stock' says a factory nozzle is fitted, not which one"
        try:
            normalize_nozzle_type(value)
        except NozzleError as exc:
            return str(exc)
        return None
    if key == "bed_mm":
        ok = (isinstance(value, (list, tuple)) and len(value) >= 2
              and all(_positive_finite(v) for v in value[:2]))
        return None if ok else f"{value!r} is not two finite positive sizes"
    if key == "max_print_height_mm":
        return None if _positive_finite(value) else f"{value!r} is not a finite positive height"
    return None


def classify(record_path, *, adapter=None):
    """The state of the file at ``record_path``: ABSENT, CORRUPT, INCOMPLETE or READY."""
    state, _ = _read(record_path)
    if state in (ABSENT, CORRUPT):
        return state
    return INCOMPLETE if readiness(state, adapter=adapter)["blocking"] else READY


def readiness(record, *, adapter=None, expected=None):
    """Per-fact readiness of a record: what is known, from where, and what blocks slicing.

    ``expected`` maps a fact to the value the live printer or settings report, so a disagreement
    shows as expected versus observed instead of being silently resolved. Every requirement the adapter
    declares (printers/calibration_requirements.py) is evaluated against this record alone and listed
    under ``calibration_requirements``; none is ever copied from another printer or a model default,
    and none blocks slicing.
    """
    provenance = (record.get("fact_provenance") or {}) if isinstance(record, dict) else {}
    facts, blocking = {}, []
    keys: list[str] = list(MANDATORY)
    if adapter is not None and getattr(adapter, "connection", None) == "moonraker":
        keys.extend(START_RECORD_FACTS)
    for key in keys:
        problem = fact_problem(record, key)
        entry = {"value": _get(record, key), "status": "ok" if problem is None else "missing",
                 "source": (provenance.get(key) or {}).get("source", "unrecorded"),
                 "recorded_at": (provenance.get(key) or {}).get("recorded_at")}
        if problem is not None:
            entry["problem"] = problem
            entry["recovery"] = _RECOVERY[key]
            blocking.append(key)
        if expected and key in expected and problem is None and expected[key] != entry["value"]:
            entry.update(status="conflict", expected=expected[key], observed=entry["value"])
        facts[key] = entry
    requirements = [calibration_requirements.evaluate(req, record if isinstance(record, dict) else {})
                    for req in calibration_requirements.declared(adapter)] if adapter is not None else []
    # `calibration` stays the first requirement for callers that predate the per-adapter list.
    calibration = requirements[0] if requirements else None
    return {"facts": facts, "blocking": blocking, "slice_ready": not blocking,
            "calibration": calibration, "calibration_requirements": requirements}


def _normalize_bed(values):
    try:
        bed = [float(value) for value in values]
    except (TypeError, ValueError, OverflowError):
        raise RepairError("bed dimensions must be finite positive numbers") from None
    if len(bed) < 2 or not all(_positive_finite(value) for value in bed[:2]):
        raise RepairError("bed dimensions must be finite and above zero")
    return bed


def _normalize_height(value):
    try:
        height = float(value)
    except (TypeError, ValueError, OverflowError):
        raise RepairError("maximum print height must be a finite positive number") from None
    if not _positive_finite(height):
        raise RepairError("maximum print height must be finite and above zero")
    return height


def read_printer_nozzles(moonraker_url, *, timeout=6, opener=None):
    """Each tool's ``nozzle_diameter`` as this printer's Klipper reports it: ``{"extruder": 0.4, ...}``.

    Reads ``/printer/objects/list`` for the ``extruder``, ``extruder1`` ... objects, then queries them.
    Read-only. Raises :class:`RepairError` when the printer does not answer or reports no usable
    diameter; nothing is guessed in its place.
    """
    import re
    base = str(moonraker_url or "").rstrip("/")
    if not base:
        raise RepairError("this printer has no Moonraker address, so its nozzle cannot be read; "
                          "give --nozzle <mm> instead")
    if opener is None:
        from .. import moonraker as _moonraker

        def opener(url):
            with _moonraker.open_url(url, timeout=timeout, moonraker=True) as resp:
                return json.loads(resp.read().decode("utf-8"))
    try:
        listed = opener(base + "/printer/objects/list")["result"]["objects"]
        names = sorted((n for n in listed if re.fullmatch(r"extruder\d*", str(n))),
                       key=lambda n: int(n[8:] or 0))
        if not names:
            raise RepairError("the printer reports no extruder; give --nozzle <mm> instead")
        status = opener(base + "/printer/objects/query?" + "&".join(names))["result"]["status"]
    except RepairError:
        raise
    except Exception as exc:
        raise RepairError(f"the printer did not answer the nozzle read ({type(exc).__name__}); "
                          "check it is on, or give --nozzle <mm> instead") from None
    out = {}
    for name in names:
        value = (status.get(name) or {}).get("nozzle_diameter")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not _positive_finite(value):
            raise RepairError(f"the printer reports no usable nozzle diameter for {name} ({value!r}); "
                              "give --nozzle <mm> instead")
        out[name] = float(value)
    return out


def read_printer_axis_limits(moonraker_url, *, timeout=6, opener=None):
    """Read this printer's Klipper position bounds through its read-only configfile object."""
    import math
    base = str(moonraker_url or "").rstrip("/")
    if not base:
        raise RepairError("this printer has no Moonraker address, so its axis limits cannot be read")
    if opener is None:
        from .. import moonraker

        def _open(url):
            with moonraker.open_url(url, timeout=timeout, moonraker=True) as resp:
                return json.loads(resp.read().decode("utf-8"))
        opener = _open
    try:
        payload = opener(base + "/printer/objects/query?configfile")
        config = payload["result"]["status"]["configfile"]["config"]
    except Exception as exc:
        raise RepairError(f"could not read this printer's Klipper config ({type(exc).__name__})") from None
    limits = {}
    for axis, section in (("x", "stepper_x"), ("y", "stepper_y"), ("z", "stepper_z")):
        values = config.get(section) if isinstance(config, dict) else None
        if not isinstance(values, dict):
            raise RepairError(f"this printer's Klipper config has no [{section}] bounds")
        try:
            low = float(values.get("position_min", 0))
            high = float(values["position_max"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise RepairError(f"this printer's Klipper config has unreadable [{section}] bounds") from None
        if not math.isfinite(low) or not math.isfinite(high) or high <= low:
            raise RepairError(f"this printer's Klipper config has invalid [{section}] bounds")
        limits[axis] = [low, high]
    return limits


def _valid_axis_limits(value):
    import math
    if not isinstance(value, dict) or not {"x", "y", "z"} <= set(value):
        return False
    for axis in ("x", "y", "z"):
        pair = value.get(axis)
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return False
        try:
            low, high = map(float, pair)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(low) or not math.isfinite(high) or high <= low:
            return False
    return True


def _toolhead_name(extruder):
    """``extruder2`` as the head an operator reads: ``toolhead 3 (T2)``."""
    index = int(str(extruder)[len("extruder"):] or 0)
    return f"toolhead {index + 1} (T{index})"


def _tuned_sizes(adapter):
    """The nozzle sizes this printer's model supports and has a tuned slicing profile for."""
    from .nozzle import get_tuned_nozzle_profile
    supported = getattr(getattr(adapter, "model", None), "supported_nozzle_sizes", None) or ()
    return tuple(float(size) for size in supported if get_tuned_nozzle_profile(size) is not None)


def printer_nozzle_diameter(nozzles, supported=None):
    """The one diameter every tool reports, or :class:`RepairError` naming the disagreement.

    The record holds one diameter, so tools fitted with different sizes are refused here rather
    than recorded as one of them. ``supported`` is the sizes this printer has a tuned profile for
    (omit it when the model is not known): a tool reporting any other size is named with its
    size and the supported ones (P09, #2230), because no slice could use that head.
    """
    sizes = sorted(set(nozzles.values()))
    if len(sizes) != 1:
        detail = ", ".join(f"{name} {size:g} mm" for name, size in nozzles.items())
        message = f"the printer's tools report different nozzle sizes ({detail})"
        known = sorted(float(size) for size in supported or ())
        odd = [(name, size) for name, size in nozzles.items()
               if known and not any(abs(float(size) - want) < 1e-9 for want in known)]
        if odd:
            named = ", ".join(f"{_toolhead_name(name)} has {size:g} mm" for name, size in odd)
            message += (f"; {named}, and this printer has a tuned profile only for "
                        f"{', '.join(f'{size:g} mm' for size in known)}")
        raise RepairError(message + "; mixed sizes are not supported yet (#2118)")
    return sizes[0]


def _supplied_facts(supplied, view):
    """Normalize operator-supplied facts and add this printer's own geometry. Nozzle is never added."""
    out = {}
    supplied = dict(supplied or {})
    if supplied.get("nozzle_diameter_mm") is not None:
        value = parse_nozzle_diameter(supplied["nozzle_diameter_mm"])
        if not value > 0:
            raise RepairError(f"nozzle diameter must be above zero, got {value}")
        out["nozzle.diameter_mm"] = (value, SOURCE_OPERATOR)
    read = supplied.get("printer_nozzle_diameter_mm")
    if read is not None:
        if isinstance(read, bool) or not isinstance(read, (int, float)) or not _positive_finite(read):
            raise RepairError(f"the printer's nozzle readback is not a usable diameter: {read!r}")
        given = out.get("nozzle.diameter_mm")
        if given is not None and abs(given[0] - float(read)) > 1e-6:
            raise RepairError(f"--nozzle {given[0]:g} disagrees with the {float(read):g} mm the printer "
                              "reports; fix whichever is wrong, then repeat with one of them")
        out["nozzle.diameter_mm"] = (float(read), SOURCE_PRINTER)
    if supplied.get("nozzle_type") is not None:
        raw = str(supplied["nozzle_type"])
        if raw.strip().lower() == "stock":
            raise RepairError("nozzle type 'stock' does not name a nozzle; give the real type")
        try:
            normalize_nozzle_type(raw)
        except NozzleError as exc:
            raise RepairError(str(exc)) from None
        out["nozzle.type"] = (raw.strip(), SOURCE_OPERATOR)
    if supplied.get("bed_mm") is not None:
        out["bed_mm"] = (_normalize_bed(supplied["bed_mm"]), SOURCE_OPERATOR)
    if supplied.get("max_print_height_mm") is not None:
        out["max_print_height_mm"] = (_normalize_height(supplied["max_print_height_mm"]), SOURCE_OPERATOR)
    if supplied.get("axis_limits_mm") is not None:
        limits = supplied["axis_limits_mm"]
        if not _valid_axis_limits(limits):
            raise RepairError("axis limits must contain finite increasing x, y and z bounds")
        out["axis_limits_mm"] = ({axis: [float(v) for v in limits[axis]] for axis in ("x", "y", "z")},
                                  SOURCE_PRINTER)
    printer = (view or {}).get("printer") or {}
    services = (view or {}).get("services") or {}
    url = str(services.get("moonraker_url") or "").strip().rstrip("/")
    if url:
        out["moonraker_url"] = (url, SOURCE_SETTINGS)
    if "bed_mm" not in out and printer.get("bed_mm") is not None:
        out["bed_mm"] = (_normalize_bed(printer["bed_mm"]), SOURCE_SETTINGS)
    if "max_print_height_mm" not in out and printer.get("max_print_height_mm") is not None:
        out["max_print_height_mm"] = (_normalize_height(printer["max_print_height_mm"]), SOURCE_SETTINGS)
    return out


def plan(printer_id, supplied=None, *, view=None, adapter=None, replace=False,
         accept_unreadable=False):
    """Preview a repair. Reads only; never writes. The result says what apply() would do."""
    record_path, journal, _backup = _paths(printer_id)
    printer_state.refuse_stranded_record(record_path)
    result = {"printer_id": printer_id, "path": str(record_path), "changes": [], "conflicts": [],
              "preserved": [], "refusals": [], "candidate": None}
    state, raw = _read(record_path)
    result["state"] = state if state in (ABSENT, CORRUPT) else None
    if journal.exists():
        result["interrupted"] = True
        result["refusals"].append(
            "a previous repair did not finish: run `repair --rollback` to restore the saved record, "
            "or repeat the same repair to complete it")
    if state == CORRUPT and not accept_unreadable:
        result["refusals"].append(
            "the record is not readable JSON; the original bytes are kept as a backup before any "
            "replacement. Re-run with --accept-unreadable to build a new record from the supplied facts")
    base = {} if state in (ABSENT, CORRUPT) else copy.deepcopy(state)
    before_adoption = copy.deepcopy(base)
    from .filament_color import adopt_renamed_slots_key
    adopt_renamed_slots_key(base)
    migrated = base != before_adoption
    if migrated:
        result["changes"].append({"fact": "filament_slots", "action": "rename legacy slots key",
                                  "source": "migration"})
    base.setdefault("filament_slots", {})
    provenance = base.setdefault("fact_provenance", {})
    source_view = view or {}
    services = source_view.get("services") or {}
    if not services.get("moonraker_url"):
        # Some deployments keep the Moonraker URL on the printer roster entry instead of
        # the adapter settings view. Keep the normal settings provenance while accepting
        # either supported configuration location.
        from .. import settings
        try:
            roster_url = settings.by_id(printer_id).get("moonraker_url")
        except (KeyError, ValueError):
            roster_url = None
        if roster_url:
            source_view = dict(source_view)
            source_view["services"] = {**services, "moonraker_url": roster_url}
    candidate = copy.deepcopy(base)
    for key, (value, source) in _supplied_facts(supplied, source_view).items():
        current = _get(base, key)
        present = _has(base, key)            # presence is kept apart from validity for rollback
        recorded = fact_problem(base, key) is None
        if recorded and current == value:
            result["preserved"].append(key)
            continue
        if recorded and source == SOURCE_SETTINGS:
            # A settings-derived geometry never overrides a fact already recorded, so it cannot
            # conflict with one either: checked before the conflict branch (#2117).
            result["preserved"].append(key)
            continue
        if recorded and (provenance.get(key) or {}).get("source") != SOURCE_SETTINGS and not replace:
            result["conflicts"].append({"fact": key, "recorded": current, "supplied": value,
                                        "recorded_source": (provenance.get(key) or {}).get("source", "unrecorded"),
                                        "supplied_source": source,
                                        "recovery": "repeat with --replace to overwrite the recorded value"})
            continue
        previous_provenance = copy.deepcopy(provenance.get(key))
        overwritten_parents = _put(candidate, key, value)
        provenance[key] = {"source": source, "recorded_at": _now(), "value": value}
        candidate["fact_provenance"] = provenance
        result["changes"].append({"fact": key, "from": current if recorded else None, "to": value,
                                  "source": source, "previous": copy.deepcopy(current),
                                  "previous_present": present,
                                  "previous_provenance": previous_provenance,
                                  "overwritten_parents": overwritten_parents})
    candidate.setdefault("printer", (view or {}).get("printer", {}).get("name") or printer_id)
    candidate.setdefault("spool", {})
    result["candidate"] = candidate
    result["readiness"] = readiness(candidate, adapter=adapter)
    result["problems"] = [f"{k}: {result['readiness']['facts'][k]['problem']}"
                          for k in result["readiness"]["blocking"]]
    if state not in (ABSENT, CORRUPT):
        old_slots = base.get("filament_slots")
        if old_slots != candidate.get("filament_slots"):
            result["refusals"].append("internal check: the repair would change filament_slots")
        result["preserved_slots"] = sorted((old_slots or {}).keys())
    return result


def _interrupted_meta(record_path):
    try:
        value = json.loads(_meta_path(record_path).read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _interrupted_replace_landed(record_path, raw, state=None):
    """True when an interrupted repair's facts remain, even if later writes changed the bytes."""
    meta = _interrupted_meta(record_path)
    if not meta:
        return False
    if _sha(raw) == meta.get("applied_sha256"):
        return True
    changes = meta.get("changes", [])
    if not isinstance(state, dict):
        return False
    # A key migration is transaction metadata, not a repaired fact. Its target can
    # be recognized independently of ordinary fact changes (including a migration
    # only repair whose journal contains no fact-level ``to`` entries).
    migrations = [c for c in changes if c.get("action") == "rename legacy slots key"]
    facts = [c for c in changes if "to" in c and c not in migrations]
    from .filament_color import adopt_renamed_slots_key
    # Landed means the record already carries only the current key: adopting it changes nothing.
    renamed = "filament_slots" in state and adopt_renamed_slots_key(copy.deepcopy(state)) == state
    migration_landed = all(
        renamed and ("to" not in change or state.get("filament_slots") == change["to"])
        for change in migrations
    )
    return bool(changes) and migration_landed and all(
        _get(state, change["fact"]) == change["to"] for change in facts)


def _slot_stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def apply(printer_id, supplied=None, *, view=None, adapter=None, replace=False,
          accept_unreadable=False):
    """Run the previewed repair. Returns the plan plus ``applied`` (False when nothing needed to change).

    Under the record's lock: validate the candidate in memory (a refusal writes nothing), save the
    original bytes beside the record, write a journal, replace the record in one atomic step, then
    drop the journal. A crash or failure before the replace leaves the original untouched; one
    after it leaves the journal so the next run says so and ``rollback`` can restore the backup.
    """
    record_path, journal, backup = _paths(printer_id)
    with printer_state.hardware_lock(printer_id):
        result = plan(printer_id, supplied, view=view, adapter=adapter, replace=replace,
                      accept_unreadable=accept_unreadable)
        result["applied"] = False
        blocking = [r for r in result["refusals"] if not r.startswith("a previous repair")]
        if blocking:
            raise RepairError("; ".join(blocking) + ". Nothing changed")
        if result.get("interrupted") and not result["changes"]:
            # Complete the prior transaction only after recognizing that its replace landed.
            # A later slot write changes the record hash, so keep selective rollback enabled.
            state, raw = _read(record_path)
            prior_meta = _interrupted_meta(record_path)
            if (raw is not None and prior_meta and
                    _interrupted_replace_landed(record_path, raw, state)):
                prior_meta["selective_rollback"] = bool(
                    prior_meta.get("selective_rollback") or
                    _sha(raw) != prior_meta.get("applied_sha256"))
                printer_state.atomic_write_json(_meta_path(record_path), prior_meta)
            journal.unlink(missing_ok=True)
            result["completed_interrupted_repair"] = True
            return result
        if not result["changes"]:
            return result
        candidate = result["candidate"]
        state, raw = _read(record_path)
        had_file = raw is not None
        prior_meta = _interrupted_meta(record_path) if result.get("interrupted") else None
        resumed_landed = bool(had_file and result.get("interrupted") and
                              _interrupted_replace_landed(record_path, raw, state))
        if had_file and not resumed_landed:
            # Save what is on disk now. After an interrupted run whose replace never landed, the
            # record may hold writes (a slot assignment) made since; the older backup would erase
            # them on rollback.
            _write_bytes(backup, raw)
        printer_state.atomic_write_json(journal, {"stamp": _slot_stamp(), "had_record": had_file,
                                                  "backup": backup.name if had_file else None,
                                                  "state": "started"})
        # Keep transaction-level slot-key migration metadata even when it has no
        # fact-level ``to`` value; rollback needs it to restore the legacy key.
        changes = [c for c in result["changes"]
                   if "to" in c or c.get("action") == "rename legacy slots key"]
        if resumed_landed and prior_meta:
            # This is still the original repair transaction. Keep its original changes and backup;
            # the new candidate may include slot writes made after the first replace.
            # Key by fact and action so the prior slot-key migration entry (no ``to``) is kept
            # alongside the fact changes; the landed check needs it after later slot writes.
            by_fact = {(c["fact"], c.get("action")): c for c in prior_meta.get("changes", [])
                       if "to" in c or c.get("action") == "rename legacy slots key"}
            for change in changes:
                by_fact.setdefault((change["fact"], change.get("action")), change)
            changes = list(by_fact.values())
        prior_applied_sha = prior_meta.get("applied_sha256") if resumed_landed and prior_meta else None
        printer_state.atomic_write_json(_meta_path(record_path), {
            "had_record": had_file, "applied_sha256": _sha(_serialized(candidate)),
            "backup_sha256": (prior_meta.get("backup_sha256") if resumed_landed and prior_meta
                              else _sha(raw) if had_file else None),
            "selective_rollback": bool(resumed_landed and _sha(raw) != prior_applied_sha),
            "changes": changes})
        printer_state.atomic_write_json(record_path, candidate)
        journal.unlink(missing_ok=True)
        result["applied"] = True
        result["backup"] = str(backup) if had_file else None
        return result


def _write_bytes(target, data):
    import tempfile
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _delete(record, dotted, *, prune_empty=True):
    parts = dotted.split(".")
    chain = [record]
    for part in parts[:-1]:
        child = chain[-1].get(part)
        if not isinstance(child, dict):
            return
        chain.append(child)
    chain[-1].pop(parts[-1], None)
    if prune_empty:
        for depth in range(len(parts) - 1, 0, -1):   # drop a parent the revert emptied
            if not chain[depth]:
                chain[depth - 1].pop(parts[depth - 1], None)


def _revert_facts(record_path, meta):
    """Undo only the facts the repair wrote, and only where they still hold the repaired value."""
    state, _ = _read(record_path)
    if not isinstance(state, dict):
        raise RepairError("the record is no longer readable JSON, so only a full restore is possible. "
                          "Nothing changed")
    reverted, kept = [], []
    restore_parents = {}
    provenance = state.setdefault("fact_provenance", {})
    for change in reversed(meta.get("changes", [])):
        fact = change["fact"]
        if "to" not in change:
            # A legacy slot-key rename is not a repaired fact: the runtime adopts the old key on
            # every read, and putting the old key back here would either drop slot writes made
            # since or restore a stale slot map. A selective rollback keeps the current slots
            # under the current key; only a full restore of the saved bytes brings the old key back.
            continue
        if _get(state, fact) != change["to"]:
            kept.append(fact)                    # changed again since the repair: leave it
            continue
        parents = change.get("overwritten_parents", [])
        was_present = change.get("previous_present", change.get("previous") is not None)
        if not was_present:
            _delete(state, fact, prune_empty=not parents)
        else:
            _put(state, fact, change["previous"])
        for parent in parents:
            restore_parents[parent["path"]] = parent["value"]
        if change.get("previous_provenance") is None:
            provenance.pop(fact, None)
        else:
            provenance[fact] = change["previous_provenance"]
        reverted.append(fact)
    for path, value in restore_parents.items():
        _put(state, path, value)
    if not provenance:
        state.pop("fact_provenance", None)
    printer_state.atomic_write_json(record_path, state)
    return reverted, kept


def rollback(printer_id):
    """Undo the last repair. Returns what was restored.

    When the record is exactly what the repair wrote (or still the saved original), the saved
    original bytes are restored, or the record the repair created is removed. When the record
    changed since (for example a slot assignment), only the repaired facts are reverted so those
    later changes survive. Refuses when there is nothing to roll back. Runs under the record's lock.
    """
    record_path, journal, backup = _paths(printer_id)
    meta_path = _meta_path(record_path)
    with printer_state.hardware_lock(printer_id):
        meta = None
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
            except ValueError:
                meta = None
        info = None
        if journal.exists():
            try:
                info = json.loads(journal.read_text())
            except ValueError:
                info = {}
        if meta is None and info is None and not backup.exists():
            raise RepairError("there is nothing saved to roll back to. Nothing changed")
        had_record = (meta or info or {}).get("had_record", backup.exists())
        current = record_path.read_bytes() if record_path.exists() else None
        unchanged = (not (meta or {}).get("selective_rollback") and
                     (meta is None or current is None or
                      _sha(current) in (meta.get("applied_sha256"), meta.get("backup_sha256"))))
        kept = []
        if not unchanged:
            _reverted, kept = _revert_facts(record_path, meta)
            outcome = "reverted the repaired facts and kept later changes"
        elif had_record and backup.exists():
            _write_bytes(record_path, backup.read_bytes())
            outcome = "restored"
        elif not had_record:
            record_path.unlink(missing_ok=True)
            outcome = "removed the record the repair created"
        else:
            raise RepairError("the saved original is missing. Nothing changed")
        for leftover in (journal, backup, meta_path):
            leftover.unlink(missing_ok=True)
        result = {"printer_id": printer_id, "path": str(record_path), "outcome": outcome}
        if kept:
            result["not_reverted"] = kept
        return result


def record_nozzle_from_printer(printer_id, *, opener=None):
    """Read this printer's nozzle diameter from its Moonraker and record it (the one-tap refusal fix).

    Applies the same safe repair as the CLI: backup, journal, atomic write, provenance ``printer``,
    slot assignments kept. A recorded diameter that disagrees is a conflict and is not overwritten.
    Returns the plain line the operator reads; raises :class:`RepairError` when nothing was written.
    """
    from .. import printers, settings
    view = settings.view_for(printer_id)
    url = (view.get("services") or {}).get("moonraker_url") or settings.by_id(printer_id).get("moonraker_url")
    adapter = printers.get(settings.by_id(printer_id)["model"], view)
    diameter = printer_nozzle_diameter(read_printer_nozzles(url, opener=opener), _tuned_sizes(adapter))
    axis_limits = read_printer_axis_limits(url, opener=opener)
    supplied = {"printer_nozzle_diameter_mm": diameter, "axis_limits_mm": axis_limits}
    preview = plan(printer_id, supplied, view=view, adapter=adapter)
    result = preview
    if not preview["conflicts"]:
        # apply() plans again under the record's lock; a discovery that lost a race meets the
        # winner's value there, and its conflicts must be refused too, not reported as recorded.
        result = apply(printer_id, supplied, view=view, adapter=adapter)
    if result["conflicts"]:
        conflict = result["conflicts"][0]
        raise RepairError(f"the record already says {conflict['recorded']!r} for {conflict['fact']}, "
                          f"but the printer reports {diameter:g} mm; run `printer_state repair "
                          f"--printer {printer_id} --from-printer --replace --apply` if the printer is right")
    return f"Recorded the {diameter:g} mm nozzle the printer reports."


def calibration_text(calibration):
    """One evaluated calibration requirement in the words the repair preview, chat and Web UI share.

    Recorded evidence names its source; a requirement the printer owns (``not_tracked``) says who
    owns it rather than calling it unknown; anything else gives its status and the one recovery step.
    """
    if calibration["status"] == "ok":
        return f"{calibration['requirement']} recorded ({calibration['source']})"
    if calibration["status"] == "not_tracked":
        return f"{calibration['requirement']}; {calibration['source']}"
    return f"{calibration['requirement']} {calibration['status']}; {calibration['recovery']}"


def calibration_requirements_of(rep):
    """Every evaluated requirement a readiness report carries (older reports carry only the first)."""
    found = rep.get("calibration_requirements")
    if found is not None:
        return list(found)
    return [rep["calibration"]] if rep.get("calibration") else []


def format_plan(result):
    """The plan as the plain text the operator reads."""
    lines = [f"Printer {result['printer_id']}: record is {result['state'] or 'readable'} at {result['path']}"]
    for refusal in result["refusals"]:
        lines.append(f"  refused: {refusal}")
    for change in result["changes"]:
        lines.append(f"  set {change['fact']} = {change.get('to', 'migrated')} ({change['source']})")
    for conflict in result["conflicts"]:
        lines.append(f"  conflict: {conflict['fact']} is {conflict['recorded']!r} "
                     f"({conflict['recorded_source']}), supplied {conflict['supplied']!r}; "
                     f"{conflict['recovery']}")
    if result.get("preserved_slots"):
        lines.append(f"  slot assignments kept: {', '.join(result['preserved_slots'])}")
    for key in result["readiness"]["blocking"]:
        fact = result["readiness"]["facts"][key]
        lines.append(f"  still missing: {key} ({fact['problem']}); supply {fact['recovery']}")
    for calibration in result["readiness"].get("calibration_requirements") or []:
        lines.append(f"  calibration: {calibration_text(calibration)}")
    lines.append("  slice ready" if result["readiness"]["slice_ready"] else "  not slice ready")
    return "\n".join(lines)


def main(argv=None):
    import argparse
    import sys
    from .. import printers, settings
    ap = argparse.ArgumentParser(prog="printer_state repair",
                                 description="Preview or apply a safe hardware record repair. "
                                             "Without --apply nothing is written.")
    ap.add_argument("--printer", help="roster id (default: the default printer)")
    ap.add_argument("--nozzle", help="installed nozzle diameter in mm: 0.4, 0,4 or 0.40mm")
    ap.add_argument("--from-printer", action="store_true",
                    help="read the nozzle diameter from this printer's Moonraker (every tool must agree)")
    ap.add_argument("--nozzle-type")
    ap.add_argument("--bed", nargs=2, type=float, metavar=("X", "Y"))
    ap.add_argument("--height", type=float)
    ap.add_argument("--replace", action="store_true", help="overwrite a recorded value that conflicts")
    ap.add_argument("--accept-unreadable", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--rollback", action="store_true", help="restore the record saved before the last repair")
    a = ap.parse_args(argv)
    pid = a.printer or printer_state.default_printer_id()
    try:
        if a.rollback:
            print(json.dumps(rollback(pid)))
            return 0
        view = settings.view_for(pid)
        adapter = printers.get(settings.by_id(pid)["model"], view)
        kwargs = dict(view=view, adapter=adapter, replace=a.replace, accept_unreadable=a.accept_unreadable)
        supplied = {"nozzle_diameter_mm": a.nozzle, "nozzle_type": a.nozzle_type,
                    "bed_mm": a.bed, "max_print_height_mm": a.height}
        if a.from_printer:
            url = (view.get("services") or {}).get("moonraker_url") or settings.by_id(pid).get("moonraker_url")
            nozzles = read_printer_nozzles(url)
            print("Printer reports: " + ", ".join(f"{k} {v:g} mm" for k, v in nozzles.items()))
            supplied["printer_nozzle_diameter_mm"] = printer_nozzle_diameter(nozzles, _tuned_sizes(adapter))
            supplied["axis_limits_mm"] = read_printer_axis_limits(url)
        result = apply(pid, supplied, **kwargs) if a.apply else plan(pid, supplied, **kwargs)
        print(format_plan(result))
        if not a.apply:
            print("Preview only. Repeat with --apply to write.")
        return 0 if result["readiness"]["slice_ready"] and not result["conflicts"] else 2
    except (RepairError, NozzleError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 2
