#!/usr/bin/env python3
"""Durable Print Handy print records.

Every print gets one self-contained JSON record in the records folder
(``<records vault>/Prints/print-NNNN.json``, named by its permanent print
number when one was assigned at launch). The watcher supplies confirmed
Moonraker data and, when available, a JSON context sidecar through
PRINT_HANDY_CONTEXT_PATH. The sidecar is the only source for user
confirmation, source selection, author-directed supports, and Discord session
identity. Missing values stay absent from the record; nothing is invented.
No slicing, support generation, printer control, or gateway operation happens
here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..core.print_stats import _num, print_file_name
from . import _config
from . import state_file

logger = logging.getLogger(__name__)

VAULT_ROOT = _config.records_vault()
PRINTS_DIR = VAULT_ROOT / "Prints"
PLANS_DIR = VAULT_ROOT / "Plans"
DEFAULT_CHAT_ID = _config.discord_chat_id()
CLEANUP_DELAY_SECONDS = 5 * 60
NATIVE_PRINT_OPTIONS = (
    "Bed clear: upload and start print",
    "Not clear: do not upload or start",
    "Keep sliced only",
)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_utc(value: Any) -> str | None:
    """Normalize an epoch timestamp, datetime, or ISO string to an ISO-8601 UTC Z string.

    Returns None for empty, invalid, or boolean values. Naive datetimes/strings
    are assumed to be UTC.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, datetime):
        if value.tzinfo is None:
            dt = value.replace(tzinfo=timezone.utc)
        else:
            dt = value.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    s = str(value).strip()
    if not s:
        return None
    try:
        num = float(s)
    except ValueError:
        # Not a number: an ISO timestamp, which is the normal case and is
        # parsed below. Logging it wrote a traceback for every record.
        num = None
    if num is not None and num > 0:
        return datetime.fromtimestamp(num, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OSError):
        return None


TERMINAL_STATUS = {"complete": ("completed", True), "cancelled": ("cancelled", False), "error": ("failed", False), "printing": ("printing", None)}


def _hm(seconds: Any) -> str | None:
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return None
    return f"{total // 3600}h {total % 3600 // 60}m"


def _grams(mm: Any, context: Mapping[str, Any]) -> float | None:
    try:
        d, rho = float(context["filament_diameter_mm"]), float(context["filament_density"])
        return round(float(mm) * 3.141592653589793 * (d / 2) ** 2 * rho / 1000, 1)
    except (KeyError, TypeError, ValueError):
        return None


def _cost_settings():
    """The settings the completion freeze prices with (a seam for tests)."""
    from .. import settings as _settings
    return _settings.current()


def _spool_record(spool_id):
    """One Spoolman spool, for pricing a slot line; None when unreachable."""
    try:
        from ..core import spoolman_client
        return spoolman_client.get_spool(int(spool_id))
    except Exception as exc:  # pricing falls back down the precedence, never fails the record
        logger.warning("cost freeze: Spoolman spool %s unavailable: %s", spool_id, exc)
        return None


_COST_OUTCOME = {"completed": "completed", "failed": "failed", "cancelled": "cancelled"}


def _frozen_cost(context: Mapping[str, Any], spool: Mapping[str, Any],
                 stats: Mapping[str, Any], metadata: Mapping[str, Any],
                 status: str = "completed") -> dict[str, Any] | None:
    """The frozen per-job cost (#1625), resolved once at completion.

    Measured duration and measured filament use win over slicer
    estimates and are labeled as measured. A multi-slot job is priced
    per slot at each slot's own spool rate, from the same slot plan the
    spool accounting charges (#1632 review); a one-spool job uses the
    spool the job actually used. The printer is resolved through the
    roster, so the model's wattage preset and any [cost_printers]
    profile apply. A failed or cancelled print is frozen at what it
    used, with no failure allowance. Fail-soft: any gap returns None
    (logged), and costing never delays or blocks the completion record.
    """
    try:
        from ..core import cost as _cost
        from . import multislot_usage
        data = _cost_settings()
        workspace = _cost.WorkspaceCost.from_settings(data)
        profile, _ = _cost.printer_profile_for(
            data, printer_id=context.get("printer_id"), printer_name=context.get("printer"))
        used_mm = _first(stats, "filament_used") or _first(metadata, "filament_used")
        measured_g = _grams(used_mm, context)
        seconds = _first(stats, "print_duration", "total_duration") or _first(metadata, "print_duration")
        hours = float(seconds) / 3600.0 if seconds else 0.0
        plan = multislot_usage.slot_plan(dict(context)) if isinstance(context, Mapping) else None
        lines = []
        if plan:
            planned_total = sum(float(row.get("planned_g") or 0) for row in plan)
            # Measured filament scales the plan (a stopped print used part
            # of each slot's planned grams); no measure keeps the plan.
            scale = (measured_g / planned_total) if measured_g and planned_total else 1.0
            for row in plan:
                record = _spool_record(row["spool_id"]) if row.get("spool_id") is not None else None
                filament = (record or {}).get("filament") or {}
                lines.append(_cost.MaterialLine(
                    name=str(filament.get("name") or f"Slot {row.get('slot')}"),
                    material=str(filament.get("material") or context.get("filament_material") or ""),
                    grams=float(row.get("planned_g") or 0) * scale,
                    spool=record, spool_id=row.get("spool_id")))
            source = "measured history (split by the slot plan)" if measured_g else "slicer G-code"
        else:
            grams, source = measured_g, "measured history"
            if grams is None:
                grams = context.get("estimated_filament_g")
                source = "slicer G-code"
            grams = float(grams) if grams is not None else 0.0
            lines.append(_cost.MaterialLine(
                name=str(context.get("filament_material") or "Filament"),
                material=str(context.get("filament_material") or ""),
                grams=grams, color=str(context.get("filament_color") or ""),
                spool=dict(spool) if isinstance(spool, Mapping) and spool else None))
        if not any(line.grams for line in lines) and not hours:
            return None
        job = _cost.JobCostInput(lines=lines, print_hours=hours, grams_source=source,
                                 outcome=_COST_OUTCOME.get(str(status), "completed"))
        return _cost.freeze(_cost.compute(job, profile, workspace))
    except Exception as exc:  # fail-soft by design, but never silent (#1632 review)
        logger.warning("cost freeze skipped for a job record: %s", exc, exc_info=True)
        return None


def _safe_slug(value: str, fallback: str = "print") -> str:
    value = re.sub(r"[^A-Za-z0-9._]+", "-", str(value or "").strip()).strip(".-")
    return value[:100] or fallback


def _atomic_write(path: Path, content: str) -> None:
    state_file.write_text_atomic(path, content)


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = mapping.get(key)
        if value is not None and value != "":
            return value
    return None


def _iso_from_epoch(value: Any) -> str | None:
    """ISO-Z string for a Moonraker epoch timestamp, or None."""
    return normalize_utc(value)


def context_maps(payload: Mapping[str, Any], printer_id: str | None = None) -> list[dict[str, Any]]:
    """The sidecar's job maps to search, in order (#2036).

    A job that names its printer is kept under ``printers.<id>``, so two
    printers starting one remote name do not overwrite each other; the
    ``jobs`` map holds jobs that name none and every entry written before.
    The printer defaults to this process's (a listener's own): its map, then
    ``jobs``. A process serving no printer reads ``jobs``, then each printer's.
    """
    from .. import instance
    pid = printer_id or instance.printer_id()
    printers = payload.get("printers")
    printers = printers if isinstance(printers, dict) else {}
    maps = ([printers.get(str(pid))] if pid else []) + [payload.get("jobs")]
    if not pid:
        maps += list(printers.values())
    return [jobs for jobs in maps if isinstance(jobs, dict)]


def load_context(job_key: str, path: Path | None = None, printer_id: str | None = None) -> dict[str, Any]:
    """Load the optional Print Handy confirmation context without guessing.

    Supported sidecar shapes are either one job object, or
    ``{"jobs": {"gcode/path": {...}}}``. A nonmatching or malformed file is
    treated as absent so a bad sidecar cannot stop completion announcements.

    The listener keys a job by the printer-reported path (``3mf_print/X.gcode``
    for a ZMod 3MF delivery, #1758) while the launch sidecar keys it by the
    uploaded name (``X.gcode.3mf``), so an exact miss falls back to a
    print-file-name match (:func:`print_file_name`), used only when exactly
    one job in the sidecar shares it.
    A miss with a ``jobs`` dict never returns the whole file as a context:
    that shape is a map, not one job. Which printer's entry is read follows
    :func:`context_maps`.
    """
    configured = path or _config.state_file("PRINT_HANDY_CONTEXT_PATH", "print_handy_context.json")
    try:
        payload = json.loads(configured.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    for jobs in context_maps(payload, printer_id):
        if isinstance(jobs.get(job_key), dict):
            return dict(jobs[job_key])
        wanted = print_file_name(str(job_key or ""))
        matches = [job for key, job in jobs.items()
                   if isinstance(job, dict) and print_file_name(str(key)) == wanted and wanted]
        if len(matches) == 1:
            return dict(matches[0])
    if isinstance(payload.get("jobs"), dict) or isinstance(payload.get("printers"), dict):
        return {}
    if payload.get("job_key") in (None, job_key):
        return payload
    return {}


def latest_completed_record(job_key: str) -> dict[str, Any]:
    """The newest finished record for a job key, or {} when none is written.

    Completion facts (duration above all) live in the completed record,
    not the start context; readers that need them after the fact — the
    vertical short's overlay (P2-112) — look here. In-progress records
    never answer: their duration is not the print's yet.
    """
    best: dict[str, Any] = {}
    best_at = ""
    try:
        paths = list(PRINTS_DIR.glob("*.json"))
    except OSError:
        return {}
    for path in paths:
        record = _read_json_record(path)
        if not record or record.get("job_key") != job_key:
            continue
        if record.get("status") in (None, "printing"):
            continue
        at = str(record.get("completed_at") or "")
        if not best or at >= best_at:
            best, best_at = record, at
    return best


def latest_record_for_file(filename: str) -> dict[str, Any]:
    """The newest record (finished or in progress) for a gcode file name, or {} (#906).

    Backends without a Moonraker job key (Bambu, Elegoo) name their delivered timelapse from
    this. Matches the record's gcode_file or job_key by exact value or base name.
    """
    if not filename:
        return {}
    exact_wanted = str(filename)
    base_wanted = Path(exact_wanted).name
    best: dict[str, Any] = {}
    best_key = (-1, "")
    try:
        paths = list(PRINTS_DIR.glob("*.json"))
    except OSError:
        return {}
    for path in paths:
        record = _read_json_record(path)
        if not record:
            continue
        names = {str(record.get("gcode_file") or ""), str(record.get("job_key") or "")}
        names.discard("")
        # Tier 1: the exact value. Tier 0: base name only, used when no exact match exists.
        if exact_wanted in names:
            tier = 1
        elif base_wanted in {Path(n).name for n in names}:
            tier = 0
        else:
            continue
        at = str(record.get("started_at") or record.get("completed_at") or "")
        if (tier, at) >= best_key:
            best, best_key = record, (tier, at)
    return best


def _valid_print_number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _registry_print_number(context: Mapping[str, Any]) -> int | None:
    """The number the launch registry minted for THIS print, or None.

    Read-only: numbers are minted at launch (print_control.mint_launch_number);
    a record never assigns one. The job is located through the slicer settings'
    local G-code path, whose parent chain holds the job's JOB.json, and the
    launch by the record's start time. A job printed several times has several
    numbers: a record never takes the job's first one unless that launch is
    this print (a reprint must not be recorded as the original again).
    """
    settings = context.get("slicer_settings")
    local = settings.get("local_gcode") if isinstance(settings, Mapping) else None
    if not local:
        return None
    job_path = next((parent / "JOB.json" for parent in Path(str(local)).parents
                     if (parent / "JOB.json").is_file()), None)
    if job_path is None:
        return None
    at = _timestamp(context.get("started_at") or context.get("completed_at"))
    try:
        from . import print_control
        if at is None:
            # No start time to match a launch: only an unambiguous job (one
            # print) has a number that is certainly this print's.
            registry = print_control._load_number_registry()
            key = str(job_path.resolve())
            own = [e["number"] for e in registry["launches"] if e.get("job") == key]
            if len(own) != 1:
                return None
            return _valid_print_number(own[0])
        return _valid_print_number(print_control.number_for_launch(job_path, at))
    except (OSError, ValueError, AttributeError, ImportError):
        return None


def _timestamp(value: Any) -> float | None:
    text = normalize_utc(value) if value else None
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _spool_fields(spool: Any) -> dict[str, Any]:
    if not isinstance(spool, dict):
        return {}
    filament = spool.get("filament") if isinstance(spool.get("filament"), dict) else {}
    vendor = filament.get("vendor") if isinstance(filament.get("vendor"), dict) else {}
    return {
        "spoolman_spool_id": _first(spool, "id", "spool_id"),
        "filament_vendor": _first(spool, "vendor", "vendor_name") or _first(vendor, "name"),
        "filament_material": _first(spool, "material", "material_name") or _first(filament, "material", "name"),
        "filament_color": _first(spool, "color", "color_name") or _first(filament, "color"),
    }


def _resolved_title(filename):
    """Model title for a hashed Moonraker filename, so records never use the hash as a name."""
    try:
        from . import discord_print_summary
        job, _plate = discord_print_summary.find_job(filename)
        return discord_print_summary.safe_label(job["title"]) if job and job.get("title") else None
    except Exception:
        return None


def printer_identity(printer_id: Any = None) -> dict[str, Any]:
    """``printer_id`` and ``printer`` (its display name) for a print's record, or {} on one printer.

    With several printers every record names its own: the cost, the per-printer statistics, the
    "last job" on a printer's card and a stop reason are all matched on it. No id means the
    printer this process serves (a listener's own). A one-printer install names none, as before.
    """
    from .. import instance, printers, settings
    pid = str(printer_id or instance.printer_id() or "")
    try:
        if not pid or len(settings.printers()) < 2:
            return {}
        entry = settings.by_id(pid)
        return {"printer_id": pid, "printer": printers.get(entry["model"], settings.view_for(pid)).display_name}
    except settings.SettingsError as exc:
        # Removed from the roster since the start: the record keeps the id it ran on.
        logger.warning("print record: no roster entry for its printer: %s", exc)
        return {"printer_id": pid} if pid else {}


def build_record_data(
    filename: str,
    stats: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    active_spool: Mapping[str, Any] | None = None,
    completed_at: str | None = None,
) -> dict[str, Any]:
    """Build a record from confirmed data only."""
    stats = stats or {}
    metadata = metadata or {}
    context = dict(context or {})
    spool = active_spool or context.get("active_spool") or {}
    # P2-155: a launch-time accounting failure rides the context from the job
    # record (record_start copies JOB.json's marker). It marks the record
    # pending even when Spoolman answers at completion — that answer names
    # the spool Moonraker kept charging, not the spool the job launched for.
    launch_pending = context.get("spoolman_usage_pending")
    launch_pending = launch_pending if isinstance(launch_pending, dict) and launch_pending else None
    usage_pending = bool(spool.get("spoolman_unavailable")) or launch_pending is not None
    intended_id = launch_pending.get("spool_id") if launch_pending else None
    if isinstance(intended_id, int) and not isinstance(intended_id, bool) and intended_id > 0:
        recorded = context.get("active_spool")
        if isinstance(recorded, dict) and recorded:
            spool = recorded  # attribute the print to its intended spool
    spool_fields = _spool_fields(spool)
    slicer_settings = _first(metadata, "slicer_settings", "slicer_settings_json") or context.get("slicer_settings")
    if not isinstance(slicer_settings, (dict, list, str, int, float, bool)):
        slicer_settings = None
    tree_supports = context.get("author_directed_tree_supports")
    if tree_supports is None:
        tree_supports = context.get("tree_supports")
    selected_option = context.get("selected_option")
    if selected_option not in NATIVE_PRINT_OPTIONS:
        selected_option = None
    native = str(_first(stats, "state") or "complete").lower()
    status, success = TERMINAL_STATUS.get(native, (native, None))
    # Measure only from print_stats/history. Total elapsed time includes startup,
    # and file metadata is a slicer estimate, not evidence of deposition.
    stopped_before_print = (status in ('failed', 'canceled', 'cancelled')
                            and _num(stats.get('print_duration')) == 0
                            and _num(stats.get('filament_used')) == 0)
    used_mm = 0 if stopped_before_print else (_first(stats, "filament_used") or _first(metadata, "filament_used"))
    duration = (0 if stopped_before_print else
                _first(stats, "print_duration", "total_duration") or _first(metadata, "print_duration"))
    # P2-150: the record's identity (record_id, filename) hangs on
    # started_at. When the context does not carry one, Moonraker's
    # history start time — an epoch riding stats — names the same
    # physical print on every call; the per-call completion clock must
    # not mint a second record for a retried completion.
    raw_started = context.get("started_at") or _first(stats, "start_time", "print_start_time")
    started_at = normalize_utc(raw_started) or (str(raw_started) if raw_started else None)
    norm_completed = normalize_utc(completed_at) if completed_at else None
    from ..core import projects
    number = _valid_print_number(context.get("print_number")) or _registry_print_number(context)
    project_id = context.get("project_id")
    suffix = context.get("project_plate_suffix")
    # The plate label uses the project's number (claimed by its first plate,
    # see claim_project_number), never this launch's own: plate B of
    # project 82 is print #83 but still "82B".
    project_number = (_valid_print_number(context.get("project_number")) or number) if project_id else None
    return {
        "print_number": number,
        "project_id": project_id,
        "project_number": project_number,
        "project_run_id": context.get("project_run_id") if project_id else None,
        "project_plate_id": context.get("project_plate_id") if project_id else None,
        "project_plate_suffix": suffix if project_id else None,
        "project_plate_ref": projects.project_ref(project_number, suffix) if project_id else None,
        "project_source_kind": context.get("project_source_kind") if project_id else None,
        "project_component_ids": context.get("project_component_ids") if project_id else None,
        "project_part_keys": context.get("project_part_keys") if project_id else None,
        "status": status,
        "success": success,
        "title": context.get("title") or _resolved_title(filename),
        "started_at": started_at,
        "completed_at": None if status == "printing" else (norm_completed or completed_at or utc_now()),
        "hardware": context.get("hardware"),
        "estimated_time": context.get("estimated_time"),
        "estimated_filament_g": context.get("estimated_filament_g"),
        "filament_used_g": _grams(used_mm, context),
        "record_path": context.get("record_path"),
        "source_url": context.get("source_url"),
        "source_platform": context.get("source_platform"),
        "selected_option": selected_option,
        "selection_confirmation": context.get("selection_confirmation") if selected_option else None,
        "printer": context.get("printer") or "Klipper 3D Printer",
        "printer_id": context.get("printer_id"),
        "printer_profile": _first(context, "printer_profile") or _first(metadata, "printer_profile", "printer_model"),
        "gcode_file": filename,
        "filament_vendor": spool_fields.get("filament_vendor"),
        "filament_material": spool_fields.get("filament_material"),
        "filament_color": spool_fields.get("filament_color"),
        "spoolman_spool_id": spool_fields.get("spoolman_spool_id"),
        # #387: Spoolman did not answer at completion, so this job's usage
        # could not be confirmed against Spoolman. Recorded as pending for
        # later reconciliation; the completion itself never waits on it.
        # P2-155: a launch-time accounting failure is pending the same way,
        # even when the completion-time lookup succeeds.
        "spoolman_usage_pending": True if usage_pending else None,
        "stopped_before_print": True if stopped_before_print else None,
        "filament_used_mm": used_mm,
        "print_duration_seconds": duration,
        "slicer_settings": slicer_settings,
        "author_directed_tree_supports": tree_supports,
        "physical_outcome": context.get("physical_outcome"),
        "follow_up": context.get("follow_up"),
        "multipart_plan_id": context.get("multipart_plan_id"),
        "part_id": context.get("part_id") or filename,
        "required_parts": context.get("required_parts"),
        "discord_session_id": context.get("discord_session_id"),
        "discord_chat_id": str(context.get("discord_chat_id") or DEFAULT_CHAT_ID),
        "started_by": context.get("started_by"),
        "moonraker_state": native,
        "job_key": context.get("job_key"),
        # #913: the camera watch schedule chosen at start (normal or
        # early_layer) and why a print counted as risky.
        "watch_mode": context.get("watch_mode"),
        "watch_risk": context.get("watch_risk"),
        # #1625: the cost resolved once at completion and frozen here.
        # Later price edits never rewrite it; Data and Pasta Wrapped
        # aggregate this dict only. None when nothing could be priced.
        "cost": (_frozen_cost(context, spool, stats, metadata, status=status)
                 if status != "printing" else None),
        **_stop_fields(filename, started_at, printer=context.get("printer_id") or context.get("printer")),
    }


def _stop_fields(filename: str, started_at: Any = None, printer: str | None = None) -> dict[str, Any]:
    """stop_reason and stop_capture (the sidecar path) captured when this print stopped.

    A capture older than this print's start belongs to an earlier print of the same file.
    """
    try:
        from . import stop_capture
        captured = stop_capture.load(filename, printer_id=printer)
    except Exception:
        return {}
    if not captured:
        return {}
    if started_at and str(captured.get("first_captured_at") or "") < str(started_at):
        return {}
    return {"stop_reason": captured.get("stop_reason") or None,
            "stop_capture": str(stop_capture.sidecar_path(filename, printer_id=printer))}


def _newest_record_path_for_file(filename: str, printer: str | None = None) -> Path | None:
    """Path of the newest record for a gcode file (same matching as latest_record_for_file)."""
    exact, base = str(filename or ""), Path(str(filename or "")).name
    best, best_key = None, (-1, "")
    try:
        paths = list(PRINTS_DIR.glob("*.json"))
    except OSError:
        return None
    for path in paths:
        record = _read_json_record(path)
        if not record:
            continue
        if printer:
            rec_printer = str(record.get("printer") or "")
            rec_id = str(record.get("printer_id") or "")
            if str(printer) not in (rec_printer, rec_id):
                continue
        names = {str(record.get("gcode_file") or ""), str(record.get("job_key") or "")} - {""}
        tier = 1 if exact in names else 0 if base in {Path(n).name for n in names} else -1
        if tier < 0:
            continue
        at = str(record.get("started_at") or record.get("completed_at") or "")
        if (tier, at) >= best_key:
            best, best_key = path, (tier, at)
    return best


def attach_stop_reason(filename: str, reason: str, capture_path: str, captured_at: str = "",
                       printer_id: str | None = None) -> str:
    """Add the captured stop reason to the newest record for `filename`; return its path or ''.

    An existing reason is kept: the first stop is the one that explains the print. A record
    that completed before the stop is an earlier print and is left alone; the stopped print's
    own record, written later, picks the reason up from the sidecar.
    """
    path = _newest_record_path_for_file(filename, printer=printer_id)
    record = _read_json_record(path) if path else None
    if record is None or path is None:
        return ""
    done = str(record.get("completed_at") or "")
    if captured_at and done and done < captured_at:
        return ""
    changed = False
    if reason and not record.get("stop_reason"):
        record["stop_reason"] = reason
        changed = True
    if capture_path and not record.get("stop_capture"):
        record["stop_capture"] = capture_path
        changed = True
    if changed:
        _atomic_write(path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    return str(path)


# The fields a print record carries, in file order: the lookup schema. One
# self-contained JSON object per print answers what print N was, when it ran,
# on which printer, how it ended, what filament it used and how long it took,
# with jq or grep alone — no index or external app required.
_RECORD_FIELDS = (
    "print_number", "title", "status", "success", "started_at", "completed_at",
    "printer", "printer_id", "printer_profile", "gcode_file", "job_key", "source_platform",
    "source_url", "selected_option", "selection_confirmation", "hardware",
    "estimated_time", "estimated_filament_g", "filament_vendor",
    "filament_material", "filament_color", "spoolman_spool_id",
    "spoolman_usage_pending",
    "filament_used_mm", "filament_used_g", "print_duration_seconds",
    "slicer_settings", "author_directed_tree_supports", "physical_outcome",
    "follow_up", "multipart_plan_id", "part_id",
    "project_id", "project_number", "project_run_id",
    "project_plate_id", "project_plate_suffix", "project_plate_ref",
    "project_source_kind", "project_component_ids", "project_part_keys",
    "print_attempt_id", "moonraker_state", "stopped_before_print",
    "discord_chat_id", "started_by", "watch_mode", "watch_risk", "stop_reason", "stop_capture", "cost",
    "print_number_was",
)


def _record_id(data: Mapping[str, Any]) -> str:
    """Stable identity for one physical print: job + file + start instant."""
    key = f"{data.get('job_key') or ''}:{data.get('gcode_file') or ''}:{data.get('started_at') or data.get('completed_at') or ''}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]


def _record_json(data: Mapping[str, Any], cleanup_status: str = "pending") -> dict[str, Any]:
    record = {key: data.get(key) for key in _RECORD_FIELDS}
    record["record_id"] = _record_id(data)
    if data.get("project_id") and not data.get("stopped_before_print"):
        # One physical attempt is a distinct receipt, even for a reprinted
        # 82A. The human-facing plate alias remains 82A across attempts.
        record["print_attempt_id"] = record["record_id"]
    record["cleanup_status"] = cleanup_status
    # Absent data stays absent (never invented). print_number is the one
    # anchored key: always present, null when no number was ever assigned.
    return {key: value for key, value in record.items() if value is not None or key == "print_number"}


def _record_path_for(data: Mapping[str, Any], digest: str) -> Path:
    number = _valid_print_number(data.get("print_number"))
    if number is not None:
        # One file per print number, project plates included: since #988 every
        # launch has its own number, so plates never collide, and readers that
        # find a record by number (the #1013 repair, roast lookups) keep
        # working. The plate label (82A) is the project_plate_ref field.
        return PRINTS_DIR / f"print-{number:04d}.json"
    stamp = str(data.get("started_at") or data.get("completed_at") or utc_now())
    slug = _safe_slug(Path(str(data.get("gcode_file") or "print")).stem)
    # The id is the file and its start: with several printers, two can share both.
    owner = f"-{data['printer_id']}" if data.get("printer_id") else ""
    return PRINTS_DIR / f"{stamp.replace(':', '').replace('-', '')[:15]}-{slug}{owner}-{digest}.json"


def _read_json_record(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _avoid_collision(path: Path, digest: str) -> Path:
    """A name already held by a different print (batch copies of one job share
    its number) gains that print's digest suffix; the same print keeps its name."""
    if not path.exists():
        return path
    existing = _read_json_record(path)
    if existing is not None and existing.get("record_id") == digest:
        return path
    return path.with_name(f"{path.stem}-{digest}.json")


def _write_json_record(path: Path, data: Mapping[str, Any], cleanup_status: str = "pending") -> None:
    _atomic_write(path, json.dumps(_record_json(data, cleanup_status), ensure_ascii=False, indent=2) + "\n")


def _plan_parts(required_parts: Any) -> list[dict[str, Any]]:
    if not isinstance(required_parts, list):
        return []
    result = []
    for item in required_parts:
        if isinstance(item, str) and item.strip():
            result.append({"id": item, "label": item, "status": "planned", "quantity": 1, "completed_quantity": 0})
        elif isinstance(item, dict):
            part_id = _first(item, "id", "part_id", "filename", "name")
            if part_id:
                quantity = item.get("quantity", item.get("required_quantity", 1))
                if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
                    quantity = 1
                completed_quantity = item.get("completed_quantity", 0)
                if isinstance(completed_quantity, bool) or not isinstance(completed_quantity, int):
                    completed_quantity = 0
                completed_quantity = min(max(completed_quantity, 0), quantity)
                part = {"id": str(part_id), "label": item.get("label") or str(part_id),
                        "status": item.get("status") or "planned", "quantity": quantity,
                        "completed_quantity": completed_quantity}
                for key in ("plate_id", "plate", "run_id", "run", "optional", "required",
                            "alternative_group", "selected", "estimated_part_seconds",
                            "plate_estimate_seconds", "estimated_filament_g", "gcode_file", "job_json", "gcode_path"):
                    if key in item:
                        part[key] = item[key]
                if part["status"] == "completed":
                    part["completed_quantity"] = quantity
                result.append(part)
    return result


def remaining_plate_choices(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Remaining required parts the plan can start exactly (recorded JOB.json and G-code path), in plan order.

    A plate a recorded distribution assigned to another printer (#2037) is not
    a next-plate choice: it starts only through its distribution, on its own
    printer.
    """
    from .print_next import distribution_elsewhere, has_exact_start_target, remaining_parts

    return [part for part, _done in remaining_parts(plan)
            if has_exact_start_target(part) and distribution_elsewhere(plan, part) is None]


def format_multipart_summary(plan: Mapping[str, Any], completed_part_id: str | None = None,
                             picker: bool = False) -> str | None:
    """Render required-part progress by physical plate and run, without guessing estimates.

    ``picker=True`` means the caller posts an interactive plate picker, so no command text is shown.
    """
    raw_parts = plan.get("parts") if isinstance(plan, Mapping) else None
    parts = _plan_parts(raw_parts)
    if not parts:
        return None

    def placement(part: Mapping[str, Any]) -> str:
        run = _first(part, "run", "run_id")
        plate = _first(part, "plate", "plate_id")
        labels = []
        if run is not None:
            labels.append(f"Run {run}")
        if plate is not None:
            labels.append(f"Plate {plate}")
        return ", ".join(labels) if labels else "Run not recorded, plate not recorded"

    required = []
    variants = []
    for part in parts:
        alt_group = part.get("alternative_group")
        chosen = part.get("selected") is True
        optional = part.get("optional") is True or part.get("required") is False
        if optional or (alt_group and not chosen):
            variants.append(part)
        else:
            required.append(part)

    completed_lines = []
    groups: dict[str, list[dict[str, Any]]] = {}
    for part in required:
        quantity = part["quantity"]
        completed = part["completed_quantity"]
        if part.get("status") == "completed":
            completed = quantity
        completed = min(max(completed, 0), quantity)
        if completed:
            completed_lines.append(f"{part['label']} x{completed}")
        if completed < quantity:
            groups.setdefault(placement(part), []).append({**part, "completed_quantity": completed})

    lines = ["**Print continuation:**"]
    if completed_lines:
        lines.append("- Completed required parts: " + "; ".join(completed_lines))
    else:
        lines.append("- Completed required parts: none recorded")

    remaining = [(group, rows) for group, rows in groups.items()]
    if not remaining:
        lines.append("- Remaining required parts: none. Job complete.")
    else:
        next_part = next((part for _, rows in remaining for part in rows), None)
        current_names = set()
        if completed_part_id:
            current_path = Path(str(completed_part_id))
            current_names = {str(completed_part_id), current_path.name, current_path.stem}
            current_names |= {name.replace("_", " ") for name in tuple(current_names)}
        current_part = next((part for part in required
                             if str(part.get("id")) in current_names
                             or str(part.get("label")) in current_names
                             or Path(str(part.get("gcode_file") or "")).name in current_names
                             or Path(str(part.get("last_gcode_file") or "")).name in current_names), None)
        current_plate = placement(current_part) if current_part else None
        if current_part or completed_part_id:
            finished_labels = [part["label"] for part in required
                               if str(part.get("id")) in current_names
                               or str(part.get("label")) in current_names
                               or Path(str(part.get("gcode_file") or "")).name in current_names
                               or Path(str(part.get("last_gcode_file") or "")).name in current_names]
            if finished_labels:
                lines.append("- Current print finished: " + ", ".join(finished_labels))
            if remaining:
                lines.append(f"- Current plate/run finished: {current_plate or 'plate/run not recorded'}")
                lines.append("- Remove the finished pieces and clear the bed before the next plate.")
        if next_part:
            lines.append(f"- Next required part: {next_part['label']} ({placement(next_part)})")
        lines.append("- All remaining required parts:")
        known_total = 0
        unknown_groups = []
        for group, rows in remaining:
            lines.append(f"  - {group}:")
            per_part_estimates = [part.get("estimated_part_seconds") for part in rows]
            if all(isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
                   for value in per_part_estimates):
                estimate = sum(value * (part["quantity"] - part["completed_quantity"])
                               for part, value in zip(rows, per_part_estimates))
                estimate_label = f"part estimates ~{_hm(estimate)}"
                known_total += estimate
            else:
                shared = [float(value) for part in rows
                          if isinstance((value := part.get("plate_estimate_seconds")), (int, float))
                          and not isinstance(value, bool) and value >= 0]
                if len(shared) == len(rows) and shared:
                    estimate = max(shared)
                    estimate_label = f"shared plate estimate ~{_hm(estimate)}; these pieces share the plate"
                    known_total += estimate
                elif len(shared) == 1:
                    estimate = shared[0]
                    estimate_label = f"shared plate estimate ~{_hm(estimate)}; these pieces share the plate"
                    known_total += estimate
                elif shared:
                    estimate_label = "shared plate estimate inconsistent; duration unknown"
                    unknown_groups.append(group)
                else:
                    estimate_label = "duration unknown"
                    unknown_groups.append(group)
            lines.append(f"    - {estimate_label}")
            for part in rows:
                remaining_count = part["quantity"] - part["completed_quantity"]
                part_estimate = part.get("estimated_part_seconds")
                if part_estimate is None:
                    estimate_detail = ""
                elif isinstance(part_estimate, (int, float)) and not isinstance(part_estimate, bool) and part_estimate >= 0:
                    estimate_detail = f"; per-part estimate ~{_hm(part_estimate)}"
                else:
                    estimate_detail = "; per-part estimate unknown"
                lines.append(f"    - {part['label']}: {remaining_count} remaining{estimate_detail}")
        if unknown_groups:
            lines.append("- Combined remaining duration incomplete; unknown estimate for " + "; ".join(unknown_groups))
        else:
            lines.append(f"- Combined remaining duration: ~{_hm(known_total)}")
        # Remaining filament next to the remaining duration (#438), but only
        # when copies are in play: a one-of-each plan keeps today's wording.
        # Per-part grams are per copy, so they scale by the copies still to go,
        # exactly like the per-part duration above.
        remaining_rows = [part for _group, rows in remaining for part in rows]
        if any(part["quantity"] > 1 for part in remaining_rows):
            known_g, any_known, all_known = 0.0, False, True
            for part in remaining_rows:
                est = part.get("estimated_filament_g")
                if isinstance(est, (int, float)) and not isinstance(est, bool) and est >= 0:
                    known_g += float(est) * (part["quantity"] - part["completed_quantity"])
                    any_known = True
                else:
                    all_known = False
            if all_known:
                lines.append(f"- Combined remaining filament: ~{known_g:g} g")
            elif any_known:
                lines.append(f"- Combined remaining filament: at least ~{known_g:g} g (unknown for some remaining parts)")
            else:
                lines.append("- Combined remaining filament: unknown")
        next_artifact = str(next_part.get("gcode_file") or "") if next_part else ""
        exact_target = bool(next_part and next_part.get("job_json") and next_part.get("gcode_path"))
        plan_id = plan.get("plan_id") if isinstance(plan, Mapping) else None
        if exact_target and plan_id and picker:
            lines.append("- Start option: choose the next plate from the picker below, then tap Confirm bed is clear & print. "
                         "One tap starts that exact plate once. No automatic advance.")
        elif exact_target and plan_id:
            lines.append(f"- Start option: type `/print-next {plan_id}` for a Start next plate · bed is clear button. "
                         "One tap starts this exact plate once. No automatic advance.")
        elif next_artifact and Path(next_artifact).name == next_artifact:
            lines.append("- Start option: Start next plate · bed is clear; require a fresh confirmation for this exact artifact. No automatic advance.")

    if variants:
        lines.append("- Optional or alternative variants (not required): " + "; ".join(
            f"{part['label']} ({'optional' if part.get('optional') is True or part.get('required') is False else 'alternative set ' + str(part.get('alternative_group'))})"
            for part in variants))
    return "\n".join(lines)


def _bind_same_job_plates(parts: list[dict[str, Any]], data: Mapping[str, Any]) -> None:
    """Record exact start targets for parts that are plates of the job just printed.

    Only the JOB.json that owns the completed G-code is consulted, and a part is
    bound only when its basename matches exactly one plate in that job.
    """
    settings = data.get("slicer_settings")
    local = settings.get("local_gcode") if isinstance(settings, Mapping) else None
    if not local:
        return
    job_path = next((parent / "JOB.json" for parent in Path(str(local)).parents
                     if (parent / "JOB.json").is_file()), None)
    if job_path is None:
        return
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    plates = [str(row["gcode"]) for row in job.get("derived_plates") or []
              if isinstance(row, dict) and row.get("gcode")]
    if job.get("gcode") and str(job["gcode"]) not in plates:
        plates.append(str(job["gcode"]))
    for part in parts:
        name = str(part.get("gcode_file") or "")
        if part.get("job_json") or not name or Path(name).name != name:
            continue
        matches = [plate for plate in plates if Path(plate).name == name]
        if len(matches) == 1:
            part["job_json"] = str(job_path)
            part["gcode_path"] = matches[0]


def _credit_multipart_part(part: dict, data: Mapping[str, Any], completed_units: int) -> bool:
    """Credit a verified physical print once, even after duplicate listener delivery.

    The stable started_at instant is required for attempt identity; old plan
    migration fixtures without it retain their historical counter behavior.
    """
    attempt = _record_id(data) if data.get("started_at") else None
    credited = part.get("completed_attempt_ids") or []
    if attempt and attempt in credited:
        return False
    quantity = part.get("quantity", 1)
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        quantity = 1
    already = part.get("completed_quantity", 0)
    if isinstance(already, bool) or not isinstance(already, int):
        already = 0
    part["quantity"] = quantity
    part["completed_quantity"] = min(quantity, max(0, already) + completed_units)
    part["status"] = "completed" if part["completed_quantity"] >= quantity else "planned"
    part["completed_at"] = data.get("completed_at")
    part["last_gcode_file"] = data.get("gcode_file")
    if attempt:
        part.setdefault("completed_attempt_ids", []).append(attempt)
    return True


def claim_project_number(json_path: Any, number: Any) -> int | None:
    """A project's display number, claimed once and stored in ``json_path``.

    Since #988 every launch mints its own print number, so the plates of one
    project have different numbers (#82, #83, ...). The readable plate labels
    (82A, 82B) need ONE number: the first plate to start claims it with its
    own print number, and every later plate, reprint or re-slice of the same
    project reads it back. ``json_path`` is the job's JOB.json (the project
    id is per job). The claim is serialized with a lock file, so two printers
    starting plates of one project at once cannot both claim it.

    A file that already holds a valid ``project_number`` keeps it. A missing
    or unreadable file claims nothing and returns ``number`` unchanged; no
    number to claim returns what is held (or None). Never invents a number.
    """
    number = _valid_print_number(number)
    if not json_path:
        return number
    path = Path(str(json_path))
    from . import print_control

    with print_control._RegistryLock(path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return number
        if not isinstance(data, dict):
            return number
        held = _valid_print_number(data.get("project_number"))
        if held is not None:
            return held
        if number is None:
            return None
        data["project_number"] = number
        _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return number


def is_reprint_run(run_id: Any) -> bool:
    """True for a minted reprint run id ('run-...'); False for 'original' or none."""
    return isinstance(run_id, str) and run_id.startswith("run-")


def update_multipart_plan(data: Mapping[str, Any]) -> tuple[str | None, bool]:
    plan_id = data.get("multipart_plan_id")
    required = _plan_parts(data.get("required_parts"))
    if not plan_id and not required:
        return None, True
    if not plan_id:
        plan_id = _safe_slug(data.get("gcode_file"), "print-plan")
    plan_id = _safe_slug(str(plan_id), "print-plan")
    json_path = PLANS_DIR / f"{plan_id}.json"
    # A cancelled/failed/unknown physical outcome is never a completed
    # component. Real print records carry success=True/False/None.
    if "success" in data and data.get("success") is not True:
        # Only a print known to have failed or been cancelled frees its plate for a new start: one that
        # ended in an unknown state (success None) may have finished, and stays with the operator.
        if data.get("success") is False and data.get("multipart_plan_id") and data.get("part_id"):
            _note_distribution_print_failed(json_path, str(data["part_id"]), data)
        return plan_id, plan_is_complete(plan_id)
    if is_reprint_run(data.get("project_run_id")):
        # A reprint run (#1008 acceptance item 5) is its own logical run: its
        # plates are counted from its own print records, never credited to
        # the original plan, so the original project stays historically
        # complete and its completed_quantity never moves.
        return plan_id, plan_is_complete(plan_id)
    # The same lock every distribution writer and the failure path take (#2037): a completion that
    # lands while --settle, --start, --prepare or --reassign is writing the plan is never lost.
    with state_file.locked(json_path):
        return _credit_multipart_plan(plan_id, json_path, data, required)


def _credit_multipart_plan(plan_id: str, json_path: Path, data: Mapping[str, Any],
                           required: list[dict[str, Any]]) -> tuple[str, bool]:
    """Credit one successful print to its plan; the caller holds the plan lock."""
    try:
        existing = json.loads(json_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        existing = {}
    parts = existing.get("parts") if isinstance(existing, dict) else None
    if not isinstance(parts, list) or required:
        by_id = {str(part.get("id")): part for part in (parts or []) if isinstance(part, dict) and part.get("id")}
        for part in required:
            existing_part = by_id.setdefault(str(part["id"]), part)
            # Exact start targets may arrive after the plan was first written.
            for key in ("job_json", "gcode_path", "gcode_file"):
                if part.get(key) and not existing_part.get(key):
                    existing_part[key] = part[key]
        parts = list(by_id.values())
    current_id = str(data.get("part_id") or data.get("gcode_file"))
    current_artifact = Path(str(data.get("gcode_file") or "")).stem
    completed_units = data.get("completed_quantity", data.get("part_quantity", 1))
    if isinstance(completed_units, bool) or not isinstance(completed_units, int) or completed_units < 1:
        completed_units = 1
    matched = False
    # A start record that names its plate is credited to that plate alone (#2037): plates of a
    # full-size split, and plates prepared for another printer, can share a G-code file name.
    exact = [part for part in parts if data.get("part_id") and str(part.get("id")) == str(data["part_id"])]
    if len(exact) == 1:
        _credit_plan_part(exact[0], data, completed_units)
        matched = True
    for part in ([] if matched else parts):
        matches_id = str(part.get("id")) == current_id or str(part.get("label")) == current_id
        artifact_names = {str(part.get(key) or "") for key in ("gcode_file", "last_gcode_file")}
        artifact_names |= {Path(name).name for name in tuple(artifact_names) if name}
        artifact_stems = {Path(name).stem for name in artifact_names if name}
        matches_artifact = bool(current_artifact) and (str(data.get("gcode_file")) in artifact_names or current_artifact in artifact_stems)
        if matches_id or matches_artifact:
            _credit_plan_part(part, data, completed_units)
            matched = True
    if not matched and parts:
        artifact_matches = [part for part in parts
                            if current_artifact and Path(str(part.get("id") or "")).stem == current_artifact]
        if len(artifact_matches) == 1:
            part = artifact_matches[0]
            _credit_plan_part(part, data, completed_units)
            matched = True
    if not matched and parts and len(parts) == 1:
        _credit_plan_part(parts[0], data, completed_units)
    _bind_same_job_plates(parts, data)
    from ..core import projects
    held = _valid_print_number(existing.get("project_number")) if isinstance(existing, dict) else None
    number = held or _valid_print_number(data.get("project_number"))
    for idx, part in enumerate(parts):
        suffix = part.setdefault('project_plate_suffix', projects.plate_suffix(idx))
        display = projects.project_ref(number, suffix)
        if display:
            part['display_ref'] = display
    payload = {
        # Fields only the slice writes (request_scope, split_reason) carry over;
        # bare /print-next finds the plan by its request_scope (#1700).
        **(existing if isinstance(existing, dict) else {}),
        "plan_id": plan_id,
        "title": existing.get("title") if isinstance(existing, dict) else None,
        "project_id": data.get("project_id") or (existing.get("project_id") if isinstance(existing, dict) else None),
        # First claim wins: a later plate's completion never renumbers the project.
        "project_number": (_valid_print_number(existing.get("project_number")) if isinstance(existing, dict) else None) or number,
        "project_run_id": data.get("project_run_id") or (existing.get("project_run_id") if isinstance(existing, dict) else None),
        "source_kind": data.get("project_source_kind") or (existing.get("source_kind") if isinstance(existing, dict) else None),
        "source_url": data.get("source_url"),
        "source_platform": data.get("source_platform"),
        "updated_at": data.get("completed_at"),
        "parts": parts,
    }
    # A recorded distribution proposal (#2037) outlives every plate's completion.
    if isinstance(existing, dict) and isinstance(existing.get("distribution"), dict):
        payload["distribution"] = existing["distribution"]
    _atomic_write(json_path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return plan_id, _all_parts_completed(payload)


def _all_parts_completed(plan: Mapping[str, Any]) -> bool:
    """Whether every part is completed and, for a distributed plan, is still the part and copies it owed."""
    parts = plan.get("parts")
    if not parts or not all(part.get("status") == "completed" for part in parts):
        return False
    block = plan.get("distribution")
    if not isinstance(block, dict) or "manifest" not in block:
        return True
    from . import plan_distribution

    return not plan_distribution.manifest_problems(plan, block)


def _credit_plan_part(part: dict, data: Mapping[str, Any], completed_units: int) -> None:
    if _credit_multipart_part(part, data, completed_units):
        _note_distribution_copy_completed(part, data)


def _note_distribution_copy_completed(part: dict, data: Mapping[str, Any]) -> None:
    """A distributed plate with copies left after a credited copy (#2037): back to prepared, approval pending.

    The completed copy's start stays as ``last_start`` (outcome
    ``copy_completed``). The next copy needs its own --start and bed-clear
    confirmation, and takes its own start claim, which is keyed by copy.
    A plate whose last copy completed keeps its start record.
    """
    kept = part.get("distribution_assignment")
    if part.get("status") == "completed" or not isinstance(kept, dict) \
            or kept.get("state") not in ("starting", "started", "start_uncertain"):
        return
    copy = part.get("completed_quantity")
    part["distribution_assignment"] = {
        **{key: value for key, value in kept.items() if key not in ("start", "last_start")},
        "state": "prepared", "approval": "pending",
        "last_start": {**(kept.get("start") or {}), "outcome": "copy_completed", "copy": copy,
                       "completed_at": data.get("completed_at") or utc_now()}}


def _note_distribution_print_failed(json_path: Path, part_id: str, data: Mapping[str, Any]) -> None:
    """A failed or cancelled print of a distributed plate (#2037): mark it so a new start needs a new approval."""
    if not json_path.is_file():
        return
    from . import distribution_start, state_file

    with state_file.locked(json_path):
        try:
            plan = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(plan, dict) and distribution_start.note_print_failed(plan, part_id, data):
            _atomic_write(json_path, json.dumps(plan, ensure_ascii=False, indent=2) + "\n")


def plan_is_complete(plan_id: str) -> bool:
    path = PLANS_DIR / f"{_safe_slug(plan_id)}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and _all_parts_completed(payload)


def _record_printer_id(record: Mapping[str, Any]) -> str | None:
    """The printer a start record belongs to, or None when nothing proves it.

    A record from before records named their printer is placed by its archived job:
    the job's own printer, or the default one for a job that names none.
    """
    if record.get("printer_id"):
        return str(record["printer_id"])
    settings = record.get("slicer_settings")
    local = settings.get("local_gcode") if isinstance(settings, Mapping) else None
    job_path = next((parent / "JOB.json" for parent in Path(str(local)).parents
                     if (parent / "JOB.json").is_file()), None) if local else None
    job = _read_json_record(job_path) if job_path else None
    if job is None:
        return None
    from . import print_next
    return print_next.job_printer_id(job)


def _start_record_for_completion(data: Mapping[str, Any]) -> tuple[Path, dict[str, Any]] | None:
    """Find one proven record for a contextless completion, including a retry (#1758).

    A matching file alone is insufficient: start evidence is required, known
    numbers and printers must agree, and the print intervals must overlap.
    Multiple candidates are ambiguous even when one started more recently.
    Finalized records remain candidates so retrying the same completion finds
    its immutable record instead of creating a second timestamp-named file.
    """
    gcode = print_file_name(str(data.get("gcode_file") or ""))
    started = _timestamp(data.get("started_at"))
    if not gcode or started is None:
        return None
    job = print_file_name(str(data.get("job_key") or ""))
    number = _valid_print_number(data.get("print_number"))
    printer = str(data.get("printer") or "").strip()
    printer_id = str(data.get("printer_id") or "")
    unknown_printers = {"", "unknown", "Klipper 3D Printer"}
    completed = _timestamp(data.get("completed_at"))
    requested_path = data.get("record_path")
    matches: list[tuple[Path, dict[str, Any]]] = []
    try:
        paths = list(PRINTS_DIR.glob("*.json"))
    except OSError:
        return None
    for path in paths:
        if requested_path and path != Path(str(requested_path)):
            continue
        record = _read_json_record(path)
        if not record:
            continue
        if print_file_name(str(record.get("gcode_file") or "")) != gcode:
            continue
        other_job = print_file_name(str(record.get("job_key") or ""))
        if job and other_job and job != other_job:
            continue
        other_number = _valid_print_number(record.get("print_number"))
        if number is not None and other_number is not None and number != other_number:
            continue
        other_printer = str(record.get("printer") or "").strip()
        if printer not in unknown_printers and other_printer not in unknown_printers and printer != other_printer:
            continue
        if printer_id and _record_printer_id(record) != printer_id:
            continue
        other_started = _timestamp(record.get("started_at"))
        if other_started is None or abs(other_started - started) > 600.0:
            continue
        other_completed = _timestamp(record.get("completed_at"))
        ends = [value for value in (completed, other_completed) if value is not None]
        if ends and max(started, other_started) > min(ends):
            continue
        matches.append((path, record))
    return matches[0] if len(matches) == 1 else None


def write_completed_record(data: Mapping[str, Any]) -> dict[str, Any]:
    """Write one idempotent JSON record and its multipart plan, then return cleanup facts."""
    plan_id, eligible = update_multipart_plan(data)
    # #1758: a completion without a number or a record path adopts its
    # start record's identity before the target is computed, so it
    # finalizes the numbered start in place instead of landing under a
    # timestamp name beside it. The start's start instant is adopted
    # with it, so the completion names the same start instant; the
    # record id itself still differs (the completion's job key and file
    # name are the printer-reported path, the start's are the remote
    # name), which is why the finalize below writes at the start
    # record's path instead of the numbered target.
    data = dict(data)
    adopted_start: Path | None = None
    if _valid_print_number(data.get("print_number")) is None or not data.get("record_path"):
        found = _start_record_for_completion(data)
        if found is not None:
            adopted_start, start = found
            if _valid_print_number(data.get("print_number")) is None:
                number = _valid_print_number(start.get("print_number"))
                if number is not None:
                    data["print_number"] = number
            if start.get("started_at"):
                data["started_at"] = start["started_at"]
            if not data.get("record_path"):
                data["record_path"] = str(adopted_start)
    digest = _record_id(data)
    if adopted_start is not None:
        # The start record's file IS this print's record: finalize it in
        # place. The completion's own record id differs — its job key and
        # file name are the printer-reported path, the start's are the
        # remote name — so the numbered-target collision check below
        # would wrongly treat it as a different print and mint a second
        # file for the same print.
        target = adopted_start
        existing = _read_json_record(target) if target.exists() else None
    else:
        target = _record_path_for(data, digest)
        existing = _read_json_record(target) if target.exists() else None
        if existing is not None and existing.get("record_id") != digest:
            target = _avoid_collision(target, digest)
            existing = _read_json_record(target) if target.exists() else None
    # A start record (status printing) is finalized in place or renamed to the
    # numbered name; a final record for this same print is immutable.
    final_exists = existing is not None and existing.get("record_id") == digest and existing.get("status") != "printing"
    if not final_exists:
        _write_json_record(target, data)
        started = Path(str(data.get("record_path") or ""))
        if data.get("record_path") and started.parent == PRINTS_DIR and started != target:
            start_record = _read_json_record(started)
            if start_record is not None and start_record.get("record_id") == digest:
                try:
                    started.unlink()
                except OSError:
                    __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    return {
        "record_path": str(target),
        "plan_id": plan_id,
        "cleanup_eligible": eligible,
        "discord_session_id": data.get("discord_session_id"),
        "discord_chat_id": data.get("discord_chat_id") or DEFAULT_CHAT_ID,
    }


def write_start_record(context: Mapping[str, Any]) -> str:
    """Create the in-progress JSON record for a just-started print and return its path.

    A /print-again start of a project plate was armed with a new reprint run
    id (print_control.arm_reprint_run, #1008 acceptance item 5). The run id
    is consumed here, once, and written into ``context`` itself, so the
    completion sidecar the caller saves from the same context carries it to
    the completion record too. Any other start keeps its own run id.
    """
    if isinstance(context, dict) and context.get("project_id"):
        try:
            from . import print_control

            gcode = (context.get("slicer_settings") or {}).get("local_gcode")
            run_id = print_control.take_reprint_run(gcode)
        except Exception:
            run_id = None  # bookkeeping never blocks a start record
        if run_id:
            context["project_run_id"] = run_id
    data = build_record_data(str(context["job_key"]), stats={"state": "printing"}, context=context)
    digest = _record_id(data)
    path = _avoid_collision(_record_path_for(data, digest), digest)
    # No multipart plan update here: a start must never mark a part complete.
    _write_json_record(path, data)
    return str(path)


def update_cleanup_record(record_path: str, status: str, session_id: str | None = None, detail: str = "") -> None:
    """Record the session-cleanup outcome on the print's JSON record.

    A path that is not a JSON record (a legacy Markdown note from before
    this format) is left entirely untouched: historical notes are history.
    """
    path = Path(record_path)
    record = _read_json_record(path)
    if record is None:
        return
    record["cleanup_status"] = status
    if status == "archived":
        record["cleanup_at"] = utc_now()
    if session_id:
        record["cleanup_session"] = session_id
    if detail:
        record["cleanup_detail"] = detail
    _atomic_write(path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")


def native_option_labels() -> tuple[str, str, str]:
    """Canonical Discord picker labels; callers must render these as buttons."""
    return NATIVE_PRINT_OPTIONS

