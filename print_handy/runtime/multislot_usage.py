"""Charge a finished multi-slot print's filament to each slot's spool.

A multi-slot launch clears Moonraker's active spool (print_now's
``_clear_active_spool``) because Moonraker can only charge ONE spool, and
one spool cannot carry a multi-color job's usage. Nothing charged the
spools afterwards, so every multi-color print left Spoolman untouched.

This module apportions the usage once the print is over. The inputs are
what the launch recorded in the print context (print_now.record_start):

* ``tool_to_physical_slot``: the tool -> IFS slot map the file printed with;
* ``slicer_settings.mapped_materials``: each tool's slot record AT LAUNCH,
  so ``spoolman_id`` there is the spool bound to that slot when the print
  started. A spool swapped into the slot later is never charged for it;
* ``slicer_settings.filament_used_g_list``: the G-code's per-tool grams
  (``; filament used [g] = a, b``), indexed by tool number;
* ``planned_filament_mm``: the G-code's total planned filament length.

A completed print charges the slicer's per-tool grams. A cancelled or
stopped print charges them scaled by the filament actually used over the
planned total (``print_stats.filament_used`` vs ``planned_filament_mm``).

Each print is charged at most once: a ledger in the state directory keys
every charge by the print's identity (job key plus print number, or its
start time) and records each slot's charge before and after the Spoolman
call, so a listener restart or a duplicate end event never charges twice.
A slot whose charge failed because Spoolman did not answer stays pending
and is retried when Spoolman is reachable again (``retry_pending``).

A single-slot print is charged by Moonraker's own Spoolman tracker while it
runs, and this module only checks that charge when the print ends (#1374).
Moonraker's ``set_active_spool`` resets its extrusion high-water mark to the
last toolhead E position it saw, which is 0 after a Moonraker restart until
the extruder next moves. The first extrusion after such a spool change then
charges every millimetre Klipper has extruded since it last started to the
new spool (a 0.6 g print charged 987 g). The launch records the spool's used
weight just before the start (``launch_baseline``); at the end
``guard_single_slot`` compares Spoolman's growth with what the print
actually extruded and, when Moonraker charged far more, writes the used
weight back to baseline plus the print's own grams. Same ledger, so a
duplicate end event never corrects twice. The check leaves a spool alone
when someone else already settled its weight: the runout answer marked it
depleted (archived, 0 g left), the operator set its weight during the print
(``note_weight_set``), or it is no longer Moonraker's active spool.

A Spoolman charge whose request went out but whose reply never came back
(a read timeout) may have landed: it is recorded as unconfirmed and never
retried, so one charge can never land twice.

A single-slot print on a printer whose Moonraker has no Spoolman link
(Forge-X ships the component without a ``[spoolman]`` section, #1570) is
charged by nothing on the printer. When Print Handy is the accounting
authority, the launch records the spool of the slot or toolhead the job
prints with (#2282) in ``spool_charge_at_end``
and this module charges it once at the end, as a one-row plan
(``single_spool_plan``) through the same ledger and the same stopped-print
scaling as a multi-slot print.

Every charge first checks the print context is this print's: its start
falls inside the Moonraker history entry's window (``context_in_window``),
so a context left by an earlier launch of the same file is never charged.

The same ledger is the one record of which physical prints were charged,
shared with the Web UI's External intake confirmation (#1525). Every entry
the live path writes names the print's identities (``print_ids``: the job
key with its print number and with its start time, and Moonraker's history
``job_id`` when known). A one-spool print whose printer charged it live
through Moonraker's own Spoolman link, with no launch baseline to check,
is recorded too (``record_printer_charged``), so it is never charged again
by hand. A Mark as printed confirmation claims its print id in this ledger
(``claim_external_print``) before it charges anything, and is refused when
the print id names a print this ledger already accounts for; the live
charge in turn skips a print an external confirmation already claimed.

Spoolman is bookkeeping: nothing here raises into the print lifecycle.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..core import spoolman_client
from . import _config

logger = logging.getLogger(__name__)

LEDGER_ENV = "PRINT_HANDY_MULTISLOT_USAGE_STATE"
LEDGER_NAME = "multislot_usage_charges.json"
LEDGER_KEEP = 200

SUSPENDED_REASON = "filament usage is paused for an open spool question"

# One accounting authority per printer (#1536): when the printer itself is
# the authority (its Moonraker is linked to the Spoolman and charges usage
# live), Print Handy must not charge the same print again at the end.
PRINTER_AUTHORITY_REASON = ("the printer is the spool accounting authority for this print, "
                            "so Print Handy did not charge it again")

# A one-spool print Moonraker charged live (its own Spoolman link) with no
# launch baseline for the runaway check: recorded so it is never charged again.
PRINTER_LIVE_REASON = ("the printer's Moonraker charged this print's spool live, "
                       "so Print Handy did not charge it again")

# An External intake Mark as printed confirmation (#1525) already declared
# this physical print, so the live end of the print charges nothing more.
EXTERNAL_KIND = "external_confirm"
EXTERNAL_REASON = ("an External intake confirmation already recorded this print, "
                   "so Print Handy did not charge it again")


class AlreadyAccounted(Exception):
    """A print id names a print the accounting ledger already charged or checked."""


def effective_authority(context: dict[str, Any] | None) -> str | None:
    """The accounting authority that governs a print context, or None.

    The launch records the resolved authority on the context
    ("spool_accounting_authority") after a live Moonraker link detection;
    that record wins. Without one, only an explicit settings value
    ([spool] accounting = print_handy / printer) applies: "auto" with no
    recorded detection keeps the legacy behavior (Print Handy charges),
    because resolving auto needs the printer, which is not asked here.
    """
    context = context or {}
    recorded = str(context.get("spool_accounting_authority") or "").strip().lower()
    if recorded in ("print_handy", "printer"):
        return recorded
    try:
        from print_handy import settings

        configured = str((settings.current().get("spool") or {}).get("accounting") or "").strip().lower()
    except Exception as exc:
        logger.warning("could not read the configured spool accounting authority: %s", exc)
        return None
    return configured if configured in ("print_handy", "printer") else None

WEIGHT_SET_ENV = "PRINT_HANDY_SPOOL_WEIGHT_SET_STATE"
WEIGHT_SET_NAME = "spool_weight_set.json"
WEIGHT_SET_KEEP = 100

_lock = threading.Lock()


def ledger_path() -> Path:
    return _config.state_file(LEDGER_ENV, LEDGER_NAME, per_instance=True)


def ledger_path_for(printer_id: Any) -> Path:
    """The ledger the listener for roster printer ``printer_id`` charges through.

    Every roster printer's ledger lives under <state>/printers/<id>/
    (per_instance); an unknown id, or an env override, is this process's
    ledger_path().
    """
    if os.environ.get(LEDGER_ENV):
        return ledger_path()
    from print_handy import settings

    data = _config.cfg()
    wanted = str(printer_id or "").strip()
    roster = {str(row.get("id")) for row in settings.printers(data) if isinstance(row, dict)}
    if wanted and wanted in roster:
        return settings.printer_state_dir(wanted, data) / LEDGER_NAME
    return ledger_path()


def all_ledger_paths() -> list[Path]:
    """Every accounting ledger on this install: this process's, the default one, each printer's."""
    first = ledger_path()
    if os.environ.get(LEDGER_ENV):
        return [first]
    state = _config.state_dir()
    paths = [first, *sorted((state / "printers").glob(f"*/{LEDGER_NAME}"))]
    unique: list[Path] = []
    for path in paths:
        if path not in unique:
            unique.append(path)
    return unique


def _load_strict(path: Path) -> dict[str, Any]:
    """The ledger at ``path``; {} only when it does not exist. Unreadable raises OSError or ValueError."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object, found {type(data).__name__}")
    return data


def _identity_fields(key: str, context: dict[str, Any], job_id: Any) -> dict[str, Any]:
    """The identities a ledger entry records for its print: job key + print number or start, Moonraker job id."""
    ids = {key}
    job_key = context.get("job_key")
    for run in (context.get("print_number"), context.get("started_at")):
        if job_key and run:
            ids.add(f"{job_key}#{run}")
    fields: dict[str, Any] = {"print_ids": sorted(ids)}
    moonraker_id = str(job_id).strip() if job_id is not None else ""
    if moonraker_id:
        fields["moonraker_job_id"] = moonraker_id
    return fields


def accounted_print_ids(ledger: dict[str, Any]) -> set[str]:
    """Every print id the live accounting in ``ledger`` already charged or checked.

    The ledger key (job key + print number or start time), the job key
    alone, each recorded ``print_ids`` entry and the Moonraker job id.
    External intake claims are not live accounting and are left out.
    """
    ids: set[str] = set()
    for key, entry in ledger.items():
        if isinstance(entry, dict) and entry.get("kind") == EXTERNAL_KIND:
            continue
        ids.add(str(key))
        ids.add(str(key).split("#")[0])
        if not isinstance(entry, dict):
            continue
        if entry.get("job_key"):
            ids.add(str(entry["job_key"]))
        if entry.get("moonraker_job_id"):
            ids.add(str(entry["moonraker_job_id"]))
        for value in entry.get("print_ids") or []:
            ids.add(str(value))
    return {value.strip() for value in ids if value and value.strip()}


def _external_claim_for(ledger: dict[str, Any], key: str, context: dict[str, Any],
                        job_id: Any) -> dict[str, Any] | None:
    """The External intake claim that names this print, or None.

    A claim names it by any of its identities (_identity_fields). A claim
    naming only the job key (the file) counts when it was recorded after
    this print started; an earlier one was about an earlier print. A
    Moonraker job id is only a counter on one printer, so it never names
    this print from a claim recorded for another one.
    """
    from print_handy import instance

    fields = _identity_fields(key, context, job_id)
    ids = set(fields["print_ids"])
    own = str(context.get("printer_id") or instance.printer_id() or "")
    job_key = str(context.get("job_key") or "").strip()
    started = _iso_seconds(context.get("started_at"))
    claims = [entry for entry in ledger.values() if isinstance(entry, dict)]
    for other in all_ledger_paths():
        claims.extend(entry for entry in _load(other).values() if isinstance(entry, dict))
    for entry in claims:
        if entry.get("kind") != EXTERNAL_KIND:
            continue
        print_id = str(entry.get("print_id") or "").strip()
        if not print_id:
            continue
        if print_id in ids:
            return entry
        claimed_on = str(entry.get("printer_id") or "")
        if print_id == fields.get("moonraker_job_id") and (not own or not claimed_on or claimed_on == own):
            return entry
        recorded = _number(entry.get("recorded_at"))
        if print_id == job_key and started is not None and recorded is not None and recorded >= started:
            return entry
    return None


def claim_external_print(print_id: Any, *, printer_id: Any, identity: str) -> dict[str, Any]:
    """Claim one External intake print in the accounting ledger before it is charged (#1525).

    Raises AlreadyAccounted when ``print_id`` names a print the live
    accounting already charged or checked in any ledger on this install,
    whatever its slot count. Raises OSError or ValueError when a ledger
    exists but cannot be read: an unreadable ledger cannot prove the print
    was not charged. Otherwise records the claim in the ledger the named
    printer's listener charges through, so its live end skips the print.
    """
    wanted = str(print_id or "").strip()
    with _lock:
        for path in all_ledger_paths():
            if wanted and wanted in accounted_print_ids(_load_strict(path)):
                raise AlreadyAccounted(
                    f"print {wanted} was already charged or checked by Print Handy's own "
                    "print accounting when it finished; refusing to charge the same "
                    "physical print twice.")
        path = ledger_path_for(printer_id)
        ledger = _load_strict(path)
        entry = {"kind": EXTERNAL_KIND, "print_id": wanted, "printer_id": str(printer_id or "").strip(),
                 "identity": identity, "status": "claimed", "recorded_at": time.time()}
        ledger[identity] = entry
        _save(path, ledger)
        return json.loads(json.dumps(entry))


def settle_external_print(identity: str, status: str, *, printer_id: Any) -> None:
    """Record how a claimed External intake print's charge ended (charged, recorded, unconfirmed)."""
    path = ledger_path_for(printer_id)
    with _lock:
        ledger = _load_strict(path)
        entry = ledger.get(identity)
        if not isinstance(entry, dict):
            return
        entry["status"] = status
        _save(path, ledger)


def planned_filament_mm(gcode_text: str) -> float | None:
    """The G-code's planned filament length in mm, from its own header.

    Orca writes the per-tool list ``; filament used [mm] = a, b``; its sum
    is the planned total. None when the header does not name it.
    """
    match = re.search(r"^;\s*filament used \[mm\]\s*=\s*([0-9.,;\s]+)$", gcode_text or "", re.M)
    if not match:
        match = re.search(r"^;\s*total filament (?:used|length) \[mm\]\s*[=:]\s*([0-9.]+)", gcode_text or "", re.M)
    if not match:
        return None
    total = 0.0
    for item in re.split(r"[;,]", match.group(1)):
        item = item.strip()
        if not item:
            continue
        try:
            total += float(item)
        except ValueError:
            return None
    return round(total, 2) if total > 0 else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def _spool_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip()) or None
    return None


def charge_key(context: dict[str, Any] | None) -> str | None:
    """This print's identity in the ledger, or None when the context has none."""
    context = context or {}
    job_key = context.get("job_key")
    run = context.get("print_number") or context.get("started_at")
    if not job_key or not run:
        return None
    return f"{job_key}#{run}"


def slot_plan(context: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """Per-tool (slot, launch-bound spool, planned grams), or None for a non-multi-slot job.

    Only a job whose tools map to two or more distinct slots qualifies: a
    one-slot job keeps Moonraker's active spool and is charged there.
    """
    context = context or {}
    mapping = context.get("tool_to_physical_slot")
    if not isinstance(mapping, dict) or not mapping:
        return None
    slots = {value for value in mapping.values() if isinstance(value, int) and not isinstance(value, bool)}
    if len(slots) < 2:
        return None
    settings = context.get("slicer_settings") or {}
    grams = settings.get("filament_used_g_list") or []
    materials = settings.get("mapped_materials") or {}
    rows = []
    for tool in sorted(mapping, key=lambda t: int(t) if str(t).isdigit() else 99):
        slot = mapping[tool]
        record = materials.get(str(tool)) if isinstance(materials, dict) else None
        index = int(tool) if str(tool).isdigit() else None
        planned = _number(grams[index]) if index is not None and index < len(grams) else None
        rows.append({"tool": str(tool), "slot": slot,
                     "spool_id": _spool_id((record or {}).get("spoolman_id")),
                     "planned_g": planned})
    return rows


def single_spool_plan(context: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """One row (the launch-recorded spool, the print's grams) for a charge-at-end print, else None.

    A one-spool print on a printer whose Moonraker has no Spoolman link
    (#1570) is charged by nothing on the printer; the launch records the
    spool in ``spool_charge_at_end`` and Print Handy charges it here, through
    the same ledger as a multi-slot print. The planned grams are the
    G-code's per-tool list when every entry is a number, else its total.
    """
    context = context or {}
    if slot_plan(context) is not None:
        return None
    charge = context.get("spool_charge_at_end")
    sid = _spool_id(charge.get("spool_id")) if isinstance(charge, dict) else None
    if sid is None:
        return None
    listed = [_number(g) for g in (context.get("slicer_settings") or {}).get("filament_used_g_list") or []]
    if listed and all(g is not None for g in listed):
        planned = float(sum(listed))
    else:
        planned = _number(context.get("estimated_filament_g"))
    return [{"tool": "0", "slot": None, "spool_id": sid, "planned_g": planned}]


def charge_plan(context: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """What Print Handy charges at the end of this print: a multi-slot plan, a charge-at-end spool, or None."""
    return slot_plan(context) or single_spool_plan(context)


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path, data: dict[str, Any]) -> None:
    if len(data) > LEDGER_KEEP:
        newest = sorted(data.items(), key=lambda kv: float((kv[1] or {}).get("recorded_at") or 0))
        data = dict(newest[-LEDGER_KEEP:])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _ratio(outcome: str, actual_mm: Any, planned_mm: Any) -> float | None:
    """The share of the planned grams this print used; None when unknown."""
    if outcome == "complete":
        return 1.0
    actual, planned = _number(actual_mm), _number(planned_mm)
    if actual is None or planned is None or planned <= 0 or actual < 0:
        return None
    return min(1.0, actual / planned)


def _new_entry(key: str, context: dict[str, Any], plan: list[dict[str, Any]], outcome: str,
               ratio: float | None, suspended: bool, actual_mm: Any, planned_mm: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "job_key": context.get("job_key"), "outcome": outcome, "recorded_at": time.time(),
        "actual_mm": _number(actual_mm), "planned_mm": _number(planned_mm),
        "ratio": None if ratio is None else round(ratio, 4), "slots": []}
    if suspended:
        entry.update(status="skipped", reason=SUSPENDED_REASON)
    elif ratio is None:
        entry.update(status="skipped", reason="actual filament use unknown for a stopped print")
    for row in plan:
        slot = dict(row)
        if suspended or ratio is None:
            slot["status"] = "skipped"
        elif slot["spool_id"] is None:
            slot.update(status="skipped", reason="no spool bound to the slot at launch")
        elif slot["planned_g"] is None:
            slot.update(status="skipped", reason="the G-code names no grams for this tool")
        else:
            slot["grams"] = round(slot["planned_g"] * ratio, 2)
            slot["status"] = "planned" if slot["grams"] > 0 else "skipped"
        entry["slots"].append(slot)
    return entry


def _charge_slots(path: Path, ledger: dict[str, Any], key: str, request: Callable[..., Any],
                  base_url: str | None) -> None:
    request = request or spoolman_client.request
    entry = ledger[key]
    for slot in entry["slots"]:
        if slot.get("status") not in ("planned", "pending"):
            continue
        # Mark the slot before the call: a crash mid-call leaves "charging",
        # which is never retried, so one charge can never land twice.
        slot["status"] = "charging"
        _save(path, ledger)
        try:
            request("PUT", f"/api/v1/spool/{int(slot['spool_id'])}/use",
                    {"use_weight": slot["grams"]}, base_url=base_url, timeout=8)
        except spoolman_client.SpoolmanUnavailable as exc:
            # Spoolman answered with a client error (no such spool, archived):
            # retrying cannot help. A request that went out with no reply
            # (a read timeout) may have landed: unconfirmed, never retried.
            # Anything else never reached Spoolman: an outage, retry later.
            final = exc.status is not None and 400 <= int(exc.status) < 500
            unconfirmed = not final and bool(getattr(exc, "unconfirmed", False))
            slot.update(status="failed" if final else "unconfirmed" if unconfirmed else "pending",
                        error=str(exc)[:200])
        except TimeoutError as exc:
            slot.update(status="unconfirmed", error=f"{exc!r}"[:200])
        except Exception as exc:  # never raise into the print lifecycle
            slot.update(status="pending", error=f"{exc!r}"[:200])
        else:
            slot.update(status="charged", charged_at=time.time())
            slot.pop("error", None)
        _save(path, ledger)
    if entry.get("reason"):
        return  # skipped as a whole when it was recorded
    states = {slot.get("status") for slot in entry["slots"]}
    if "pending" in states:
        entry["status"] = "pending"
    elif "unconfirmed" in states:
        entry["status"] = "unconfirmed"
    elif "charged" in states:
        entry["status"] = "charged" if states <= {"charged", "skipped"} else "partial"
    else:
        entry["status"] = "failed" if "failed" in states else "skipped"
    _save(path, ledger)


def charge_finished_print(context: dict[str, Any] | None, outcome: str, *, actual_mm: Any = None,
                          planned_mm: Any = None, suspended: bool = False,
                          request: Callable[..., Any] | None = None,
                          base_url: str | None = None, path: Path | None = None,
                          job_id: Any = None) -> dict[str, Any] | None:
    """Charge each mapped slot's launch-bound spool for a finished multi-slot print.

    ``outcome`` is "complete" for a finished print; anything else is a
    stopped print, charged in proportion to ``actual_mm`` over the planned
    total (``planned_mm``, else the context's ``planned_filament_mm``).
    ``suspended`` (an open spool question pausing usage) charges nothing.
    Returns the ledger entry, or None for a job this does not apply to.
    Idempotent per print: a second call returns the recorded entry and
    only retries slots still pending on a Spoolman outage.

    A one-spool print the launch marked for a charge at the end (no
    Moonraker Spoolman link, #1570) is charged the same way, as a plan of
    one row (single_spool_plan).

    ``job_id`` is Moonraker's history job id, recorded with the entry. A
    print an External intake confirmation already claimed (#1525) is
    recorded as skipped and charged nothing.
    """
    context = context or {}
    plan = charge_plan(context)
    key = charge_key(context)
    if plan is None or key is None:
        return None
    path = path or ledger_path()
    with _lock:
        ledger = _load(path)
        if key not in ledger:
            planned = planned_mm if _number(planned_mm) else context.get("planned_filament_mm")
            claim = _external_claim_for(ledger, key, context, job_id)
            if claim is not None:
                entry = _new_entry(key, context, plan, outcome, None, False, actual_mm, planned)
                entry.update(status="skipped", reason=EXTERNAL_REASON,
                             external_identity=claim.get("identity"))
                ledger[key] = entry
            elif not suspended and effective_authority(context) == "printer":
                # The printer is the accounting authority (#1536): its
                # Moonraker already charged this print live, so the entry
                # records the skip and no slot is charged here.
                entry = _new_entry(key, context, plan, outcome, None, False, actual_mm, planned)
                entry.update(status="skipped", reason=PRINTER_AUTHORITY_REASON,
                             accounting_authority="printer")
                ledger[key] = entry
            else:
                ratio = _ratio(outcome, actual_mm, planned)
                ledger[key] = _new_entry(key, context, plan, outcome, ratio, suspended, actual_mm, planned)
            ledger[key].update(_identity_fields(key, context, job_id))
            _save(path, ledger)
        _charge_slots(path, ledger, key, request, base_url)
        return json.loads(json.dumps(ledger[key]))


def usage_suspended() -> bool:
    """Whether an open spool question pauses filament usage on this printer.

    Reads the listener's runout question record (the same file and the
    same rule as the listener's load_runout_pause: a runout or swap
    question with usage_suspended set, which never expires).
    """
    path = _config.state_file("RUNOUT_PAUSE_STATE", "runout_pause.json", per_instance=True)
    record = _load(path)
    return record.get("cause") in ("runout", "swap") and bool(record.get("usage_suspended"))


def _iso_seconds(value: Any) -> float | None:
    from datetime import datetime, timezone
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


# The launch records its start a little before Moonraker's job starts
# (upload, then heating); an hour of slack covers that without reaching a
# reprint of the same file, which starts after this entry ended.
_CONTEXT_START_SLACK_S = 3600


def context_in_window(context: dict[str, Any] | None, job_start: Any, job_end: Any) -> bool:
    """Whether the print context is this print's: its start is inside the job's window.

    ``job_start`` and ``job_end`` are the Moonraker history entry's Unix
    times (``job_end`` is the time now for a print that just ended). The
    launch records its start up to an hour before Moonraker's job starts;
    a context started after the job ended belongs to a later launch, and
    one started before the slack to an earlier one. Unknown is False.
    """
    started = _iso_seconds((context or {}).get("started_at"))
    job_start, job_end = _number(job_start), _number(job_end)
    if started is None or job_start is None or job_end is None:
        return False
    return job_start - _CONTEXT_START_SLACK_S <= started <= job_end


def weight_set_path() -> Path:
    return _config.state_file(WEIGHT_SET_ENV, WEIGHT_SET_NAME)


def note_weight_set(spool_id: Any, *, path: Path | None = None) -> None:
    """Record that the operator set a spool's weight by hand (/spool weight, Web UI).

    The single-slot check never rewrites a weight set after its print's
    launch: the operator's figure is the truth. Never raises.
    """
    sid = _spool_id(spool_id)
    if sid is None:
        return
    path = path or weight_set_path()
    try:
        with _lock:
            marks = _load(path)
            marks[str(sid)] = {"recorded_at": time.time()}
            if len(marks) > WEIGHT_SET_KEEP:
                newest = sorted(marks.items(), key=lambda kv: float((kv[1] or {}).get("recorded_at") or 0))
                marks = dict(newest[-WEIGHT_SET_KEEP:])
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(marks, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
    except Exception as exc:
        logger.warning("could not record the weight set for spool #%s: %s", sid, exc)


def _weight_set_since(spool_id: int, since: float, path: Path | None = None) -> bool:
    mark = _load(path or weight_set_path()).get(str(int(spool_id)))
    when = _number((mark or {}).get("recorded_at")) if isinstance(mark, dict) else None
    return when is not None and when >= since


# Moonraker legitimately charges a little the print's own filament_used does
# not count (an IFS load, a manual purge): a charge is a runaway only past
# the print's grams plus the larger of these.
GUARD_SLACK_G = 15.0
GUARD_SLACK_RATIO = 0.25
# A baseline older than this before the print's start belongs to another launch.
_BASELINE_MAX_AGE_S = 6 * 3600


def launch_baseline(spool_id: Any, *, request: Callable[..., Any] | None = None,
                    base_url: str | None = None) -> dict[str, Any] | None:
    """The spool's used weight just before a single-slot print starts, or None.

    Read after the launch points Moonraker at the spool and before the
    start, so nothing this print extrudes is in it. None when Spoolman does
    not answer: the end check is then skipped, never guessed.
    """
    sid = _spool_id(spool_id)
    if sid is None:
        return None
    request = request or spoolman_client.request
    try:
        spool = request("GET", f"/api/v1/spool/{sid}", base_url=base_url, timeout=8)
    except Exception:
        return None
    used = _number((spool or {}).get("used_weight")) if isinstance(spool, dict) else None
    if used is None:
        return None
    return {"spool_id": sid, "used_weight": round(used, 4), "recorded_at": time.time()}


def grams_from_mm(mm: Any, context: dict[str, Any] | None) -> float | None:
    """Filament length in mm as grams, from the print's own density and diameter."""
    length = _number(mm)
    if length is None or length < 0:
        return None
    context = context or {}
    density = _number(context.get("filament_density")) or 1.24
    diameter = _number(context.get("filament_diameter_mm")) or 1.75
    return length * 3.141592653589793 * (diameter / 2) ** 2 * density / 1000.0


def _baseline_for(context: dict[str, Any]) -> dict[str, Any] | None:
    baseline = context.get("spool_usage_baseline")
    if not isinstance(baseline, dict) or _spool_id(baseline.get("spool_id")) is None:
        return None
    if _number(baseline.get("used_weight")) is None:
        return None
    started = _iso_seconds(context.get("started_at"))
    recorded = _number(baseline.get("recorded_at"))
    if started is not None and recorded is not None and not (
            started - _BASELINE_MAX_AGE_S <= recorded <= started + _BASELINE_MAX_AGE_S):
        return None
    return baseline


def _marked_empty(spool: dict[str, Any], used: float) -> bool:
    """Whether someone settled the spool as finished: archived, or set to exactly 0 g left.

    The runout answer's depleted disposition archives the spool and sets
    0 g left, so its used weight is exactly its starting weight. A runaway
    charge also leaves 0 g left, but by pushing the used weight past the
    starting weight, which is the case the check exists to correct.
    """
    if spool.get("archived") or str(spool.get("location") or "").strip().lower() == "depleted":
        return True
    initial = _number(spool.get("initial_weight"))
    return initial is not None and initial > 0 and abs(used - initial) < 0.01


def _expected_grams(context: dict[str, Any], outcome: str, actual_mm: Any) -> float | None:
    grams = grams_from_mm(actual_mm, context) if _number(actual_mm) else None
    if grams is not None or outcome != "complete":
        return grams
    listed = [_number(g) for g in (context.get("slicer_settings") or {}).get("filament_used_g_list") or []]
    if listed and all(g is not None for g in listed):
        return float(sum(listed))
    return _number(context.get("estimated_filament_g"))


def guard_single_slot(context: dict[str, Any] | None, outcome: str, *, actual_mm: Any = None,
                      active_spool_id: Any = None, suspended: bool = False,
                      request: Callable[..., Any] | None = None, base_url: str | None = None,
                      path: Path | None = None, job_id: Any = None) -> dict[str, Any] | None:
    """Undo a runaway Moonraker charge on a finished single-slot print (#1374).

    ``actual_mm`` is the filament the print extruded (print_stats or the
    history entry's ``filament_used``); a completed print without it falls
    back to the sliced grams. When the spool's used weight grew by more
    than those grams plus the slack, the used weight is written back to the
    launch baseline plus the print's grams. Returns the ledger entry, or
    None for a print this does not apply to (multi-slot, no baseline).
    Idempotent per print.

    ``active_spool_id`` is Moonraker's active spool at the end (None when
    unknown). The weight is left alone, never guessed, when the baseline
    spool is no longer the active one, is archived or was set to 0 g left
    (the runout answer marked it depleted), or had its weight set by hand
    after the launch (note_weight_set). Nothing here un-archives a spool.
    """
    context = context or {}
    key = charge_key(context)
    baseline = _baseline_for(context)
    if key is None or baseline is None or charge_plan(context) is not None:
        return None
    path = path or ledger_path()
    sid = int(baseline["spool_id"])
    with _lock:
        ledger = _load(path)
        if key in ledger:
            return json.loads(json.dumps(ledger[key]))
        if effective_authority(context) == "printer":
            # This single-slot guard must never correct or re-charge a weight
            # owned by the printer's Moonraker Spoolman integration.
            entry = {"kind": "single_slot", "job_key": context.get("job_key"),
                     "outcome": outcome, "recorded_at": time.time(), "spool_id": sid,
                     "status": "skipped", "reason": PRINTER_AUTHORITY_REASON,
                     "accounting_authority": "printer", **_identity_fields(key, context, job_id)}
            ledger[key] = entry
            _save(path, ledger)
            return json.loads(json.dumps(entry))
    request = request or spoolman_client.request
    before = float(baseline["used_weight"])
    with _lock:
        ledger = _load(path)
        if key in ledger:
            return json.loads(json.dumps(ledger[key]))
        entry: dict[str, Any] = {"kind": "single_slot", "job_key": context.get("job_key"),
                                 "outcome": outcome, "recorded_at": time.time(), "spool_id": sid,
                                 "baseline_used_g": round(before, 2),
                                 **_identity_fields(key, context, job_id)}
        expected = _expected_grams(context, outcome, actual_mm)
        if suspended:
            entry.update(status="skipped", reason=SUSPENDED_REASON)
        elif expected is None:
            entry.update(status="skipped", reason="actual filament use unknown")
        else:
            entry["expected_g"] = round(expected, 2)
            try:
                spool = request("GET", f"/api/v1/spool/{sid}", base_url=base_url, timeout=8)
                now = _number((spool or {}).get("used_weight"))
            except Exception as exc:
                spool, now = None, None
                entry["error"] = str(exc)[:200]
            if now is None:
                entry.update(status="skipped", reason="Spoolman did not answer at the end of the print")
            elif _spool_id(active_spool_id) != sid:
                entry.update(status="skipped", reason="the spool is no longer the active one")
            elif _marked_empty(spool, now):
                entry.update(status="skipped", reason="the spool was marked depleted or archived")
            elif _weight_set_since(sid, float(baseline.get("recorded_at") or 0)):
                entry.update(status="skipped", reason="the spool's weight was set by hand during the print")
            else:
                observed = now - before
                entry["observed_g"] = round(observed, 2)
                final = now
                if observed > expected + max(GUARD_SLACK_G, expected * GUARD_SLACK_RATIO):
                    target = round(before + expected, 2)
                    try:
                        request("PATCH", f"/api/v1/spool/{sid}", {"used_weight": target},
                                base_url=base_url, timeout=8)
                    except Exception as exc:
                        entry.update(status="overcharged", error=str(exc)[:200])
                    else:
                        entry.update(status="corrected", corrected_used_g=target)
                        final = target
                else:
                    entry["status"] = "ok"
                initial = _number((spool or {}).get("initial_weight"))
                if initial and final > initial:
                    entry["over_initial"] = True
        ledger[key] = entry
        _save(path, ledger)
        return json.loads(json.dumps(entry))


def record_printer_charged(context: dict[str, Any] | None, outcome: str, *,
                           active_spool_id: Any = None, job_id: Any = None,
                           path: Path | None = None) -> dict[str, Any] | None:
    """Record a one-spool print the printer's Moonraker charged live, with nothing to check (#1525).

    A one-spool print with neither a Print Handy charge (charge_plan) nor
    a launch baseline (guard_single_slot) left no ledger entry, so nothing
    showed the print was already charged and an External intake
    confirmation could charge it again. When Moonraker charged it (an
    active spool at the end, or the printer as the recorded accounting
    authority) the print is recorded here with its identities; nothing
    is charged or written to Spoolman. Returns the entry (the existing one
    when already recorded), or None when this does not apply.
    """
    context = context or {}
    key = charge_key(context)
    if key is None or charge_plan(context) is not None or _baseline_for(context) is not None:
        return None
    sid = _spool_id(active_spool_id)
    if sid is None and effective_authority(context) != "printer":
        return None
    path = path or ledger_path()
    with _lock:
        ledger = _load(path)
        if key not in ledger:
            ledger[key] = {"kind": "single_slot", "job_key": context.get("job_key"),
                           "outcome": outcome, "recorded_at": time.time(), "spool_id": sid,
                           "status": "printer_charged", "reason": PRINTER_LIVE_REASON,
                           "accounting_authority": "printer", **_identity_fields(key, context, job_id)}
            _save(path, ledger)
        return json.loads(json.dumps(ledger[key]))


HISTORY_STOPPED = ("cancelled", "error", "klippy_shutdown", "klippy_disconnect")


def charge_history_job(job: dict[str, Any] | None, context: dict[str, Any] | None, *,
                       active_spool_id: Any = None, suspended: bool | None = None,
                       request: Callable[..., Any] | None = None, base_url: str | None = None,
                       path: Path | None = None) -> dict[str, Any] | None:
    """Charge a multi-slot print that finished while the listener was down.

    ``job`` is the Moonraker history entry the announcer's missed-finish
    check found; ``context`` is the print context for its file. The
    context is used only when it is this print's: its start falls between
    an hour before the entry's start and the entry's end, so a later
    reprint of the same file is never charged for it. A completed entry
    charges the sliced grams; a cancelled one is scaled by the entry's
    ``filament_used``; so is an entry that ended in an error. Same ledger
    as the live end, so whichever comes first charges and the other is a
    no-op. ``active_spool_id`` is Moonraker's active spool now, for the
    single-slot check (guard_single_slot).
    """
    job, context = job or {}, context or {}
    status = job.get("status")
    if status != "completed" and status not in HISTORY_STOPPED:
        return None
    if not context_in_window(context, job.get("start_time"), job.get("end_time")):
        return None
    outcome = "complete" if status == "completed" else "stopped"
    if charge_plan(context) is None:
        checked = guard_single_slot(
            context, outcome,
            actual_mm=job.get("filament_used"), active_spool_id=active_spool_id,
            suspended=usage_suspended() if suspended is None else suspended,
            request=request, base_url=base_url, path=path, job_id=job.get("job_id"))
        return checked or record_printer_charged(context, outcome, active_spool_id=active_spool_id,
                                                 job_id=job.get("job_id"), path=path)
    planned = ((job.get("metadata") or {}).get("filament_total")
               if not context.get("planned_filament_mm") else None)
    return charge_finished_print(
        context, outcome,
        actual_mm=job.get("filament_used"), planned_mm=planned,
        suspended=usage_suspended() if suspended is None else suspended,
        request=request, base_url=base_url, path=path, job_id=job.get("job_id"))


def retry_pending(*, request: Callable[..., Any] | None = None,
                  base_url: str | None = None, path: Path | None = None) -> list[str]:
    """Retry every slot a Spoolman outage left pending. Returns the retried keys."""
    path = path or ledger_path()
    retried = []
    with _lock:
        ledger = _load(path)
        for key, entry in list(ledger.items()):
            if isinstance(entry, dict) and any(
                    (slot or {}).get("status") == "pending" for slot in entry.get("slots") or []):
                _charge_slots(path, ledger, key, request, base_url)
                retried.append(key)
    return retried


def entry_for(context: dict[str, Any] | None, path: Path | None = None) -> dict[str, Any] | None:
    key = charge_key(context)
    if key is None:
        return None
    entry = _load(path or ledger_path()).get(key)
    return entry if isinstance(entry, dict) else None


def _grams_text(value: Any) -> str:
    return f"{float(value):.2f}".rstrip("0").rstrip(".") + " g"


def _single_slot_line(entry: dict[str, Any]) -> str:
    """The finish-post line for a single-slot check: silent unless something is wrong."""
    sid = entry.get("spool_id")
    status = entry.get("status")
    if status == "corrected":
        line = (f"Spool usage: Moonraker charged spool #{sid} {_grams_text(entry['observed_g'])} "
                f"for a print that used {_grams_text(entry['expected_g'])}; corrected to "
                f"{_grams_text(entry['expected_g'])}.")
    elif status == "overcharged":
        line = (f"Spool usage: Moonraker charged spool #{sid} {_grams_text(entry['observed_g'])} "
                f"for a print that used {_grams_text(entry['expected_g'])}, and the correction "
                f"failed ({entry.get('error') or 'Spoolman refused'}); fix the spool's weight.")
    else:
        line = ""
    if entry.get("over_initial"):
        warn = (f"Spool #{sid} now shows more filament used than it started with; "
                "correct its weight if it is not empty.")
        line = f"{line} {warn}".strip() if line else f"Spool usage: {warn}"
    return line


def summary_line(entry: dict[str, Any] | None) -> str:
    """One finish-post line naming what each slot's spool was charged, or ''."""
    if not entry:
        return ""
    if entry.get("kind") == "single_slot":
        return _single_slot_line(entry)
    if entry.get("reason") == SUSPENDED_REASON:
        return f"Spool usage: not charged, {SUSPENDED_REASON}."
    if entry.get("status") == "skipped" and entry.get("reason"):
        return f"Spool usage: not charged, {entry['reason']}."
    parts = []
    for slot in entry.get("slots") or []:
        status = slot.get("status")
        # A charge-at-end one-spool print (#1570) has a spool but no slot.
        where = f"slot {slot.get('slot')}" if slot.get("slot") is not None else "the print's"
        if status == "charged":
            parts.append(f"{where} spool #{slot['spool_id']} {_grams_text(slot['grams'])}")
        elif status == "pending":
            parts.append(f"{where} spool #{slot['spool_id']} {_grams_text(slot['grams'])} "
                         "(not yet charged: Spoolman did not answer, retried later)")
        elif status in ("charging", "unconfirmed"):
            parts.append(f"{where} spool #{slot['spool_id']} {_grams_text(slot['grams'])} "
                         "(charge unconfirmed: Spoolman did not reply, so it was not retried; "
                         "check the spool in Spoolman)")
        elif status == "failed":
            parts.append(f"{where} spool #{slot['spool_id']} not charged ({slot.get('error') or 'Spoolman refused'})")
    if not parts:
        return ""
    return "Spool usage: " + "; ".join(parts)
