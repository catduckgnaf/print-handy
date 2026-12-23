"""Distribution proposals for a recorded multipart plan (#2037, slices 2 and 3).

Builds the inputs of the pure planner (core.distribution_plan) from real
state: the plates from a plan record and each plate's own JOB.json, the
printers from the roster, each printer's adapter, hardware record and a
fresh read-only idle check. The proposal can be kept on the plan record
(``Plans/<plan_id>.json``) so it is there after a restart and after a
plate's completion updates the plan.

Opt-in: nothing here runs unless an operator asks for a proposal with
``model_job distribution-plan``. A proposal is display and record only. It
never slices, uploads or starts, and it never writes an approval, lease,
start claim or bed-clear record: every assignment it records is "pending".
The only printer contact is print_next.live_idle_check, the same read-only
check a next-plate start runs before it does anything.

For the proposal a plate counts as fitting a printer only when that
printer's bed and height hold the bed the plate was laid out on. A smaller
bed is never assumed to fit. The plate's exact fit on its destination's own
geometry is checked when the plates are prepared (runtime.distribution_prepare).

``--reassign`` moves one plate of the recorded proposal off its printer onto
another that can take it now (core.distribution_plan.reassign_plate). Only
that plate changes: its earlier preparation and any start approval are
dropped and it needs a fresh one. Every other plate keeps its printer, its
prepared G-code and its start record. A plate already sent to start is
never moved.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.error import URLError

from .. import printers, settings
from ..core import delivery, distribution_plan, printer_state
from . import print_next, print_records, state_file

RECORD_SCHEMA = "plan_distribution_record_v1"
MANIFEST_SCHEMA = "distribution_manifest_v1"
ASSIGNMENT_KEY = "distribution_assignment"
FIT_RULE = "destination_bed_holds_source_bed"
# How the recorded view words each start state (runtime.distribution_start).
START_WORDS = {"starting": "Start requested; its outcome was not recorded. It may have started: check the printer. "
                           "Reconcile with --settle <plate> after checking the printer.",
               "started": "Sent to start.",
               "start_uncertain": "May have started: check the printer. It is not started again from here. "
                                 "Reconcile with --settle <plate> after checking the printer."}
STARTED_STATES = tuple(START_WORDS)
_NOT_IDLE = "printer is not idle"


class DistributionError(ValueError):
    """No proposal can be made for this plan. Nothing was recorded."""


def read_printer(printer_id: str) -> dict[str, Any]:
    """Ready and busy facts for one roster printer, from the next-plate start's own idle check.

    Read only. A printer that cannot be reached, or whose state cannot be
    read, is not ready and its busy state is unknown.
    """
    try:
        print_next.live_idle_check(printer_id)
    except (ConnectionError, TimeoutError, URLError) as exc:
        return {"ready": False, "problems": [f"could not be reached ({_one_line(exc)})"], "busy": None}
    except Exception as exc:  # fail closed: any other read error is not ready
        text = _one_line(exc)
        if isinstance(exc, RuntimeError) and text.startswith(_NOT_IDLE):
            return {"ready": True, "problems": [], "busy": True, "busy_reason": "is busy" + text[len(_NOT_IDLE):]}
        return {"ready": False, "problems": [text or type(exc).__name__], "busy": None}
    return {"ready": True, "problems": [], "busy": False}


def printer_snapshots(read: Callable[[str], Mapping[str, Any]] | None = None) -> list[dict[str, Any]]:
    """One planner snapshot per roster printer, in roster order."""
    read = read or read_printer
    rows = []
    for entry in settings.printers():
        pid = entry["id"]
        view = settings.view_for(pid)
        snap: dict[str, Any] = {"id": pid, "name": entry.get("name") or pid, "model": entry["model"]}
        adapter = printers.get(entry["model"], view)
        try:
            state = printer_state.load(pid)
        except Exception as exc:  # no record: the printer cannot be checked, so it gets nothing
            state, missing = {}, f"has no readable hardware record ({_one_line(exc)})"
        else:
            missing = ""
        # A size that is missing, not a number, NaN, infinite or not above zero is left out, so the
        # printer reports no bed or height and nothing is proved to fit it or from it.
        bed, height = state.get("bed_mm"), state.get("max_print_height_mm")
        if isinstance(bed, (list, tuple)) and len(bed) >= 2 and _size(bed[0]) and _size(bed[1]):
            snap["bed_mm"] = [float(bed[0]), float(bed[1])]
        if _size(height):
            snap["max_print_height_mm"] = float(height)
        nozzle = (state.get("nozzle") or {}).get("diameter_mm") if isinstance(state.get("nozzle"), dict) else None
        snap["profile"] = adapter.model.templates + (f" {float(nozzle):g} mm nozzle" if _size(nozzle) else "")
        snap["loaded"] = _loaded(state)
        snap["can_receive"] = adapter.connection != "offline" and delivery.PRINTER in delivery.methods(view)
        snap["split_capable"] = _split_capable(adapter)
        snap.update(read(pid))
        if missing:
            snap["ready"] = False
            snap["problems"] = [*snap.get("problems", []), missing]
        rows.append(snap)
    return rows


def plan_plates(plan: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Planner plates for the plan's remaining plates, and the plan's source kind.

    Each plate's parts, scale and material come from the plate's own
    JOB.json, read only. A completed plate is not proposed again.
    """
    remaining = {str(part["id"]) for part, _done in print_next.remaining_parts(plan)}
    if not remaining:
        raise DistributionError("every plate of this plan is already complete")
    plates, kinds, jobs = [], [], {}
    for part in plan.get("parts") or []:
        if not isinstance(part, dict) or str(part.get("id")) not in remaining:
            continue
        pid = str(part["id"])
        job_json = part.get("job_json")
        if not job_json:
            raise DistributionError(f"{pid} does not record its JOB.json")
        if job_json not in jobs:
            try:
                jobs[job_json] = json.loads(Path(str(job_json)).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise DistributionError(f"the JOB.json of {pid} is unreadable") from exc
        job = jobs[job_json]
        split = job.get("full_size_split_plan") if isinstance(job.get("full_size_split_plan"), dict) else {}
        kinds.append("full_size_split" if split.get("plates")
                     else str(plan.get("source_kind") or job.get("project_source_kind") or ""))
        keys = part.get("component_keys") or _derived_keys(job, part.get("gcode_path"))
        if not keys:
            raise DistributionError(f"{pid} does not record which parts it holds")
        try:
            scale = float(split.get("scale", job.get("scale", 1.0)))
        except (TypeError, ValueError) as exc:
            raise DistributionError(f"the scale of {pid} is not a number") from exc
        if not _size(scale):
            raise DistributionError(f"the scale of {pid} is not a finite number above zero")
        selection = _selection(job)
        seconds = part.get("plate_estimate_seconds", part.get("estimated_part_seconds"))
        plates.append({"id": pid, "label": part.get("label") or pid, "part_keys": [str(k) for k in keys],
                       "scale": round(scale * 100, 4), "material": selection.get("material"),
                       "color": selection.get("color"), "estimated_seconds": seconds,
                       "source_printer_id": job.get("printer_id") or settings.default_printer_id()})
    _check_split_is_whole(plan, jobs)
    kind = "full_size_split" if kinds and all(k == "full_size_split" for k in kinds) else next(
        (k for k in kinds if k != "full_size_split"), "")
    return plates, kind


def _check_split_is_whole(plan: Mapping[str, Any], jobs: Mapping[str, Mapping[str, Any]]) -> None:
    """Refuse a plan whose plates do not hold every part of their full-size split exactly once.

    Finished plates count too. Without this a plate missing from the plan would be left out of
    the proposal, and the project would read as complete without it.
    """
    for job_json, job in jobs.items():
        split = job.get("full_size_split_plan")
        plates = split.get("plates") if isinstance(split, dict) else None
        if not plates:
            continue
        expected = Counter(str(key) for group in plates for key in group)
        held = Counter(str(key) for part in plan.get("parts") or () if isinstance(part, dict)
                       and part.get("job_json") == job_json
                       for key in part.get("component_keys") or _derived_keys(job, part.get("gcode_path")))
        problems = [f"{label} {', '.join(sorted(keys))}" for label, keys in (
            ("missing", expected - held), ("repeated or unknown", held - expected)) if keys]
        if problems:
            raise DistributionError("the plan does not hold every part of its split exactly once "
                                    f"({'; '.join(problems)})")


def build_manifest(plan: Mapping[str, Any], plates: list[Mapping[str, Any]]) -> dict[str, Any]:
    """The parts and copies the proposed plates owe, fixed when the proposal is recorded."""
    parts = {str(part.get("id")): part for part in plan.get("parts") or () if isinstance(part, dict)}
    rows = []
    for plate in plates:
        copies = _copies(parts[plate["id"]])
        if copies is None:
            raise DistributionError(f"{plate['id']} does not record a whole number of copies above zero")
        rows.append({"plate_id": plate["id"], "part_keys": list(plate["part_keys"]), "copies": copies})
    return {"schema": MANIFEST_SCHEMA, "plates": rows, "sha256": _manifest_digest(rows)}


def manifest_problems(plan: Mapping[str, Any], block: Mapping[str, Any]) -> list[str]:
    """How the plan differs from the parts and copies recorded with its proposal, in words.

    A proposal recorded before manifests were kept has none, and nothing to compare.
    """
    if "manifest" not in block:
        return []
    kept = block["manifest"]
    rows = kept.get("plates") if isinstance(kept, dict) and kept.get("schema") == MANIFEST_SCHEMA else None
    if not isinstance(rows, list) or not rows or kept.get("sha256") != _manifest_digest(rows):
        return ["the recorded list of expected parts and copies was changed or cannot be read"]
    proposed = {p.get("id"): p.get("part_keys") for p in block.get("plates") or () if isinstance(p, dict)}
    required = {str(part["id"]) for part, _done in print_next.required_parts(plan)}
    problems = []
    for row in rows:
        pid = row["plate_id"]
        own = [p for p in plan.get("parts") or () if isinstance(p, dict) and str(p.get("id")) == pid]
        if len(own) != 1:
            problems.append(f"{pid} is on the plan {len(own)} times, not once")
            continue
        if pid not in required:
            problems.append(f"{pid} is no longer a required plate")
        if _copies(own[0]) != row["copies"]:
            problems.append(f"{pid} asks for {own[0].get('quantity')} copies, not the {row['copies']} recorded")
        for keys in ([str(k) for k in own[0].get("component_keys") or row["part_keys"]], proposed.get(pid)):
            if keys != row["part_keys"]:
                problems.append(f"{pid} holds parts {keys}, not the recorded {row['part_keys']}")
    return problems


def progress(plan: Mapping[str, Any], block: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The recorded manifest against what finished: per plate its parts, copies owed and copies completed.

    Only a completed print record adds to ``completed``. ``state`` says what the next copy is
    waiting for: a print that failed or was canceled, or a start whose result is not known.
    """
    if "manifest" not in block or manifest_problems(plan, block):
        return []
    done = {str(part["id"]): count for part, count in print_next.required_parts(plan)}
    kept = {str(p.get("id")): p.get(ASSIGNMENT_KEY) or {} for p in plan.get("parts") or () if isinstance(p, dict)}
    rows = []
    for row in block["manifest"]["plates"]:
        pid, completed = row["plate_id"], done[row["plate_id"]]
        state = kept.get(pid, {}).get("state")
        rows.append({**row, "completed": completed,
                     "state": "completed" if completed >= row["copies"] else state or "unassigned"})
    return rows


def _manifest_digest(rows: list[Any]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _copies(part: Mapping[str, Any]) -> int | None:
    copies = part.get("quantity", part.get("required_quantity", 1))
    return copies if type(copies) is int and copies >= 1 else None


def fits(plate: Mapping[str, Any], printer: Mapping[str, Any]) -> bool | str:
    """True when the printer's bed and height hold the bed the plate was laid out on.

    Every size must be a finite number above zero, on the source and on the
    destination, before anything is compared: a NaN compares false both
    ways and would otherwise read as a fit. A missing or unusable size fails
    closed.
    """
    if not plate.get("required_bed_mm"):
        return (f"{plate.get('id')} was laid out on {plate.get('source_printer_id')}, whose bed size is not "
                "known, so its fit on another printer cannot be checked")
    if not _size(plate.get("required_height_mm")):
        return (f"{plate.get('id')} was laid out on {plate.get('source_printer_id')}, whose print height is not "
                "known, so its fit on another printer cannot be checked")
    verdict = distribution_plan.footprint_fit(plate, printer)
    if verdict is not True:
        return verdict
    need, have = plate.get("required_height_mm"), printer.get("max_print_height_mm")
    if not _size(have):
        return f"{printer.get('name') or printer.get('id')} reports no print height"
    if float(need) > float(have):
        return (f"{plate.get('id')} needs {float(need):g} mm of height; "
                f"{printer.get('name') or printer.get('id')} has {float(have):g} mm")
    return True


def propose(plan: Mapping[str, Any], read: Callable[[str], Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """A fresh proposal for the plan: its plates, the printer snapshots and the planner's result."""
    plates, kind = plan_plates(plan)
    snapshots = printer_snapshots(read)
    by_id = {snap["id"]: snap for snap in snapshots}
    for plate in plates:
        source = by_id.get(plate["source_printer_id"]) or {}
        if source.get("bed_mm"):
            plate["required_bed_mm"] = list(source["bed_mm"])
        if _size(source.get("max_print_height_mm")):
            plate["required_height_mm"] = source["max_print_height_mm"]
    try:
        proposal = distribution_plan.plan_distribution(plates, snapshots, fit=fits, source_kind=kind)
    except ValueError as exc:
        raise DistributionError(str(exc)) from exc
    if len(plates) == 1 and len(plan.get("parts") or ()) > 1:
        proposal["reason"] = "Only one plate is left, so it stays on one printer."
    return {"plates": plates, "printers": snapshots, "proposal": proposal}


def record(plan_id: str, fresh: Mapping[str, Any]) -> dict[str, Any]:
    """Keep a proposal on the plan record, atomically. Returns the updated plan.

    Each assigned plate gets its own pending assignment, and the plan gets a
    ``distribution`` block holding the proposal and the plates it was made
    for. A newer proposal replaces the old one whole. Nothing is approved.

    The proposal was built before the lock was taken, so a plate can have
    completed since. Under the lock the plates it was made for must still be
    exactly the plan's remaining plates, or nothing is written and the
    operator is asked for a fresh proposal. It is not rebuilt here: that
    needs a fresh read of every printer, and printers are not read while the
    plan is locked.
    """
    path = _plan_path(plan_id)
    proposal = fresh["proposal"]
    rows = {a["plate_id"]: a for a in proposal.get("assignments") or ()}
    with state_file.locked(path, raise_on_timeout=True):
        plan = print_next.load_plan(plan_id)
        proposed = {str(p.get("id")) for p in fresh["plates"]}
        left = {str(part.get("id")) for part, _done in print_next.remaining_parts(plan)}
        if proposed != left:
            raise DistributionError(_changed(plan_id, proposed, left))
        manifest = build_manifest(plan, fresh["plates"])
        from .distribution_start import release_failed_claim, started_plates
        sent = started_plates(plan)
        if sent:
            # A new proposal would drop their start records and could send them to a second printer.
            raise DistributionError(f"{', '.join(sent)} {'was' if len(sent) == 1 else 'were'} already sent to "
                                    "start; a new proposal waits until each completes or its print fails")
        for part in plan.get("parts") or []:
            if not isinstance(part, dict):
                continue
            failed = _failure(part.get(ASSIGNMENT_KEY))
            if str(part.get("id")) in left:
                release_failed_claim(plan, part)
            part.pop(ASSIGNMENT_KEY, None)
            row = rows.get(str(part.get("id")))
            if row:
                part[ASSIGNMENT_KEY] = {
                    **{key: row.get(key) for key in ("printer_id", "printer_model", "profile", "material",
                                                     "color", "tool", "scale", "part_keys")},
                    "approval": "pending", "state": "proposed",
                    "assignment_digest": proposal["assignment_digest"], **failed}
        plan["distribution"] = {
            "schema": RECORD_SCHEMA, "status": "proposed", "requested": "operator",
            "recorded_at": print_records.utc_now(), "fit_rule": FIT_RULE,
            "plates": fresh["plates"], "manifest": manifest, "proposal": proposal}
        print_records._atomic_write(path, json.dumps(plan, ensure_ascii=False, indent=2) + "\n")
    return plan


def _failure(kept: Any) -> dict[str, Any]:
    """What a new assignment keeps of the plate's failed print.

    Its bed-clear approval was used, so a later start of the same G-code must say it is a
    reprint (print_next.retry_reprint_needed), and its start is not mistaken for a later one.
    """
    return {key: kept[key] for key in ("print_failure", "failed_start") if key in kept} if isinstance(kept, dict) else {}


def assigns_plates(proposal: Mapping[str, Any]) -> bool:
    """True when a recorded proposal places its plates on printers.

    An offered proposal does. So does a reassignment that found a printer for
    the plate it moved, even when the planner would not offer the result as a
    new proposal, for instance because a plate that is printing keeps its
    busy printer or every plate now shares one printer.
    """
    if proposal.get("offered"):
        return True
    return bool(proposal.get("replaces_digest")) and bool(proposal.get("assignments")) and not proposal.get(
        "unassigned")


def unsettled_change(plan_id: str, plan: Mapping[str, Any], block: Mapping[str, Any], when: str) -> str | None:
    """Why the plan's remaining plates no longer match the recorded proposal, or None.

    A plate this distribution sent to start that has since completed is
    progress, not a change. Any other plate that completed or appeared since
    the proposal was recorded is.
    """
    proposed = {str(p.get("id")) for p in block.get("plates") or ()}
    left = {str(part.get("id")) for part, _done in print_next.remaining_parts(plan)}
    parts = {str(p.get("id")): p for p in plan.get("parts") or () if isinstance(p, dict)}
    settled = {pid for pid in proposed - left
               if ((parts.get(pid) or {}).get(ASSIGNMENT_KEY) or {}).get("state") in STARTED_STATES}
    if left - proposed or (proposed - left) - settled:
        return _changed(plan_id, proposed, left | settled).replace(" while the proposal was made", when)
    return None


def reassign(plan_id: str, plate_id: str, read: Callable[[str], Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Move one plate of the recorded proposal to another printer that can take it now. Returns the updated plan.

    The printers are read fresh, without the plan lock, the same way a
    proposal is made. Under the lock the plan must still hold the proposal the
    move was made from, or nothing is written. Nothing is sliced, uploaded,
    started or approved: the moved plate needs --prepare and its own fresh
    bed-clear confirmation on its new printer.
    """
    plate_id = str(plate_id)
    plan = _load(plan_id)
    block = _movable(plan_id, plan, plate_id, " since the proposal was recorded")
    proposal = block["proposal"]
    snapshots = printer_snapshots(read)
    try:
        new = distribution_plan.reassign_plate(proposal, plate_id, plates=list(block.get("plates") or ()),
                                               printers=snapshots, fit=fits)
    except (ValueError, RuntimeError) as exc:
        raise DistributionError(f"{plate_id} cannot be moved: {_one_line(exc)}") from exc
    if new.get("unassigned"):
        reasons = "; ".join(new["unassigned"][0].get("reasons") or ())
        raise DistributionError(f"{plate_id} cannot move: no other available printer can take it ({reasons}); "
                                "its assignment is unchanged")
    path = _plan_path(plan_id)
    with state_file.locked(path, raise_on_timeout=True):
        latest = _load(plan_id)
        latest_block = _movable(plan_id, latest, plate_id, " while the printers were read")
        if latest_block["proposal"].get("assignment_digest") != proposal.get("assignment_digest"):
            raise DistributionError(f"plan {plan_id} got a new proposal or move while the printers were read; "
                                    "nothing was moved")
        stamp = print_records.utc_now()
        old_digest, digest = proposal["assignment_digest"], new["assignment_digest"]
        rows = {a["plate_id"]: a for a in new["assignments"]}
        for part in latest.get("parts") or ():
            pid = str(part.get("id")) if isinstance(part, dict) else ""
            kept = part.get(ASSIGNMENT_KEY) if pid in rows else None
            if not isinstance(kept, dict):
                continue
            if pid == plate_id:
                from .distribution_start import release_failed_claim
                release_failed_claim(latest, part)
                row = rows[pid]
                part[ASSIGNMENT_KEY] = {
                    **{key: row.get(key) for key in ("printer_id", "printer_model", "profile", "material",
                                                     "color", "tool", "scale", "part_keys")},
                    "approval": "fresh_required", "state": "proposed", "assignment_digest": digest,
                    "reassigned_from": row.get("reassigned_from"), "reassigned_at": stamp,
                    "replaced": {key: kept[key] for key in ("printer_id", "state", "failure", "print_failure")
                                 if kept.get(key)}, **_failure(kept)}
                continue
            # Its printer and tool are unchanged, so its preparation and start record carry over to the new revision.
            carried = {**kept, "assignment_digest": digest}
            artifact = kept.get("artifact")
            if isinstance(artifact, dict) and artifact.get("assignment_digest") == old_digest:
                carried["artifact"] = {**artifact, "assignment_digest": digest}
            part[ASSIGNMENT_KEY] = carried
        latest["distribution"] = {**latest_block, "status": "reassigned", "reassigned_at": stamp, "proposal": new}
        print_records._atomic_write(path, json.dumps(latest, ensure_ascii=False, indent=2) + "\n")
    return latest


def reassign_command(plan_id: str, plate_id: str, *, as_json: bool = False) -> str:
    """The ``model_job distribution-plan <plan_id> --reassign <plate>`` answer."""
    plan = reassign(plan_id, plate_id)
    part = next(p for p in plan.get("parts") or () if isinstance(p, dict) and str(p.get("id")) == str(plate_id))
    row = part[ASSIGNMENT_KEY]
    if as_json:
        return json.dumps({"plan_id": plan.get("plan_id"), "moved": str(plate_id), "assignment": row,
                           "distribution": plan["distribution"]}, indent=2)
    names = {r.get("printer_id"): r.get("name") or r.get("printer_id")
             for r in plan["distribution"]["proposal"].get("printers") or ()}
    return (f"Moved {plate_id} of plan {plan.get('plan_id')} from {names.get(row['reassigned_from'], row['reassigned_from'])} "
            f"to {names.get(row['printer_id'], row['printer_id'])}. Nothing is sliced, uploaded or started. "
            f"It needs --prepare and then its own --start with a fresh bed-clear confirmation.\n"
            + describe(plan, plan["distribution"]))


def _load(plan_id: str) -> dict[str, Any]:
    try:
        return print_next.load_plan(plan_id)
    except print_next.NextPlateError as exc:
        raise DistributionError(str(exc)) from exc


def _movable(plan_id: str, plan: Mapping[str, Any], plate_id: str, when: str) -> dict[str, Any]:
    """The recorded block, refused unless the plate may be moved now."""
    block, problems = recorded(plan)
    if block is None:
        raise DistributionError(f"plan {plan_id} has no recorded distribution proposal")
    if problems:
        raise DistributionError(f"plan {plan_id} changed{when}: {'; '.join(problems)}; ask for a fresh proposal")
    proposal = block.get("proposal") or {}
    if not assigns_plates(proposal):
        raise DistributionError(f"the recorded proposal for plan {plan_id} assigns no plates: {proposal.get('reason')}")
    change = unsettled_change(plan_id, plan, block, when)
    if change:
        raise DistributionError(change)
    if plate_id not in {a.get("plate_id") for a in proposal.get("assignments") or ()}:
        raise DistributionError(f"{plate_id} is not a plate of the recorded proposal for plan {plan_id}")
    if plate_id not in {str(part.get("id")) for part, _done in print_next.remaining_parts(plan)}:
        raise DistributionError(f"{plate_id} is already complete")
    part = next(p for p in plan.get("parts") or () if isinstance(p, dict) and str(p.get("id")) == plate_id)
    kept = part.get(ASSIGNMENT_KEY) or {}
    if kept.get("assignment_digest") != proposal.get("assignment_digest"):
        raise DistributionError(f"{plate_id}'s recorded assignment does not match the proposal; "
                                "ask for a fresh proposal")
    if kept.get("state") in STARTED_STATES:
        raise DistributionError(f"{plate_id} was already sent to start on {kept.get('printer_id')} "
                                f"(state {kept.get('state')}); a plate sent to start is never moved. "
                                "If its print fails it can be moved then")
    from .distribution_start import _source_claim
    claim = _source_claim(plan, part)
    if claim is not None:
        raise DistributionError(f"{plate_id} was already started from a next-plate button; it is not moved "
                                f"to another printer (claim {claim.name})")
    return block


def recorded(plan: Mapping[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """The proposal kept on the plan and any problems with it. Reads no printer."""
    block = plan.get("distribution")
    if not isinstance(block, dict):
        return None, []
    if block.get("schema") != RECORD_SCHEMA:
        return block, [f"unknown distribution record schema {block.get('schema')!r}"]
    proposal, plates = block.get("proposal") or {}, block.get("plates") or []
    problems = distribution_plan.validate_distribution_plan(proposal, plates)
    rows = {a.get("plate_id"): a for a in proposal.get("assignments") or ()}
    for part in plan.get("parts") or []:
        if not isinstance(part, dict):
            continue
        kept, row = part.get(ASSIGNMENT_KEY), rows.get(str(part.get("id")))
        if (kept or {}).get("printer_id") != (row or {}).get("printer_id"):
            problems.append(f"{part.get('id')}'s recorded printer does not match the proposal")
    problems += manifest_problems(plan, block)
    return block, problems


def command(plan_id: str, *, keep: bool = False, show_recorded: bool = False, as_json: bool = False) -> str:
    """The ``model_job distribution-plan`` answer: a fresh proposal, or the one kept on the plan."""
    try:
        plan = print_next.load_plan(plan_id)
    except print_next.NextPlateError as exc:
        raise DistributionError(str(exc)) from exc
    if show_recorded:
        block, problems = recorded(plan)
        if block is None:
            raise DistributionError(f"plan {plan_id} has no recorded distribution proposal")
        if as_json:
            return json.dumps({"plan_id": plan.get("plan_id"), "recorded": True, "problems": problems,
                               "distribution": block, "progress": progress(plan, block)}, indent=2)
        return describe(plan, block, problems=problems)
    fresh = propose(plan)
    if keep:
        plan = record(plan_id, fresh)
        fresh = plan["distribution"]
    if as_json:
        return json.dumps({"plan_id": plan.get("plan_id"), "recorded": keep, "distribution": fresh}, indent=2)
    return describe(plan, fresh)


def describe(plan: Mapping[str, Any], block: Mapping[str, Any], problems: list[str] | None = None) -> str:
    """Plain words for a proposal: each plate's printer, or why it has none, and each printer's state."""
    proposal = block.get("proposal") or {}
    plates = {p["id"]: p for p in block.get("plates") or () if isinstance(p, dict) and p.get("id")}
    status = {str(p.get("id")): p.get("status") or "planned" for p in plan.get("parts") or () if isinstance(p, dict)}
    parts_by_id = {str(p.get("id")): p for p in plan.get("parts") or () if isinstance(p, dict)}
    names = {row.get("printer_id"): row.get("name") or row.get("printer_id") for row in proposal.get("printers") or ()}
    # Only the record's own assignments carry a preparation state; a fresh proposal has none yet.
    kept = {str(p.get("id")): p.get(ASSIGNMENT_KEY) or {} for p in plan.get("parts") or ()
            if isinstance(p, dict) and block.get("recorded_at")}
    sliced = any(row.get("state") in ("prepared", "failed") for row in kept.values())
    sent = any(row.get("state") in (*START_WORDS, "print_failed") for row in kept.values())
    lines = [f"Distribution proposal for {plan.get('title') or 'this project'} (plan {plan.get('plan_id')})",
             (f"Recorded on the plan at {block['recorded_at']}." if block.get("recorded_at")
              else "Not recorded. Add --record to keep it on the plan."),
             ("Each plate starts only on its own --start with a bed-clear confirmation for its printer; "
              "nothing else is uploaded or started." if sent else
              "Prepared plates are sliced on disk only: nothing is uploaded or started, and no approval is given."
              if sliced else "Proposal only: nothing is sliced, uploaded or started, and no approval is given.")]
    for problem in problems or ():
        lines.append(f"Warning: {problem}.")
    if assigns_plates(proposal):
        lines.append(f"Plates across {len({a['printer_id'] for a in proposal['assignments']})} printers:")
        for a in proposal.get("assignments") or ():
            plate = plates.get(a["plate_id"], {})
            color = f" {a['color']}" if a.get("color") else ""
            lines.append(f"- {_plate_name(a['plate_id'], plate)}: parts "
                         f"{', '.join(a['part_keys'])} at {a['scale']:g}%, {a['material']}{color}. "
                         f"Goes to {names.get(a['printer_id'], a['printer_id'])} ({a['printer_model']}), "
                         f"tool {a['tool']}, profile {a['profile']}. "
                         f"Plate {status.get(a['plate_id'], 'planned')}, approval {a.get('approval')}.")
            row = kept.get(a["plate_id"]) or {}
            if row.get("reassigned_from") and row.get("state") not in (*START_WORDS, "print_failed"):
                lines.append(f"  Moved here from {names.get(row['reassigned_from'], row['reassigned_from'])} at "
                             f"{row.get('reassigned_at')}: its earlier preparation and approval do not carry "
                             "over, so it needs a fresh bed-clear confirmation for this printer.")
            if row.get("state") == "prepared":
                artifact = row.get("artifact") or {}
                how = "sliced for" if artifact.get("sliced") else "its own slice, laid out for"
                lines.append(f"  Prepared: {Path(str(artifact.get('gcode'))).name}, {how} "
                             f"{names.get(row.get('printer_id'), row.get('printer_id'))}. "
                             f"Start it with --start {a['plate_id']} --bed-clear-sha256 "
                             f"{artifact.get('gcode_sha256')} --bed-clear-printer {artifact.get('printer_id')} "
                             "once its bed is clear.")
                last = row.get("last_start") or {}
                if last.get("outcome") == "copy_completed":
                    lines.append(f"  Copy {last.get('copy')} of {(parts_by_id.get(a['plate_id']) or {}).get('quantity') or '?'} "
                                 "completed; the next copy needs its own bed-clear confirmation.")
                elif last.get("outcome") == "failed":
                    lines.append("  Its last print was settled as failed and is not counted.")
                elif last.get("outcome") == "not-started":
                    lines.append("  The last start was settled as never started.")
                elif last:
                    lines.append(f"  Last start refused, nothing uploaded or started: {last.get('detail')}")
            elif row.get("state") == "failed":
                lines.append(f"  Failed: {row.get('failure')}.")
            elif row.get("state") in START_WORDS:
                began = row.get("start") or {}
                lines.append(f"  {START_WORDS[row['state']]}"
                             + (f" Approved at {began['approved_at']}." if began.get("approved_at") else "")
                             + (f" Last word: {began['detail']}" if began.get("detail") else ""))
            elif row.get("state") == "print_failed":
                lines.append("  Print failed: its print record came back failed or cancelled. "
                             "A new start needs --prepare and a new bed-clear confirmation.")
            elif row.get("state"):
                lines.append(f"  {str(row['state']).capitalize()}: not prepared yet.")
    else:
        lines.append(f"Not offered: {proposal.get('reason')}")
        for plate_id, plate in plates.items():
            ok = [names.get(c["printer_id"], c["printer_id"]) for c in proposal.get("compatibility") or ()
                  if c["plate_id"] == plate_id and c["ok"]]
            lines.append(f"- {_plate_name(plate_id, plate)}: "
                         + ("can go to " + ", ".join(ok) if ok else "no available printer can take it") + ".")
    counted = progress(plan, block) if block.get("recorded_at") else []
    if counted:
        lines.append(f"Copies finished: {sum(row['completed'] for row in counted)} of "
                     f"{sum(row['copies'] for row in counted)}.")
    if block.get("recorded_at") and assigns_plates(proposal):
        waiting = {str(part.get("id")) for part, _done in print_next.remaining_parts(plan)}
        for row in proposal.get("needs_attention") or ():
            if row.get("plate_id") in waiting and (kept.get(row["plate_id"]) or {}).get("state") not in START_WORDS:
                lines.append(f"Warning: {row['plate_id']} is on {names.get(row['printer_id'], row['printer_id'])}, "
                             f"which cannot take it now ({row.get('reason')}). Move it with --reassign "
                             f"{row['plate_id']}.")
    for row in proposal.get("unassigned") or ():
        lines.append(f"{row['plate_id']} has no printer: " + "; ".join(row["reasons"]) + ".")
    lines.append("Printers:")
    for row in proposal.get("printers") or ():
        lines.append(f"- {row['name']} ({row['model']}): " + ("available" if row["available"]
                                                              else "not available: " + "; ".join(row["reasons"])))
        for c in proposal.get("compatibility") or ():
            if c["printer_id"] == row["printer_id"] and not c["ok"] and row["available"]:
                lines.append(f"  - cannot take {c['plate_id']}: {c['reason']}")
    seq = proposal.get("sequential") or {}
    lines.append("One printer in sequence: " + (
        "possible on " + ", ".join(names.get(p, p) for p in seq.get("printer_ids") or ())
        if seq.get("feasible") else f"not possible now. {seq.get('reason')}"))
    return "\n".join(lines)


def _changed(plan_id: str, proposed: set[str], left: set[str]) -> str:
    news = []
    for ids, state in ((proposed - left, "no longer left to print"), (left - proposed, "now left to print")):
        if ids:
            names = sorted(ids)
            news.append(f"{', '.join(names)} {'is' if len(names) == 1 else 'are'} {state}")
    return f"plan {plan_id} changed while the proposal was made: {' and '.join(news)}; ask for a fresh proposal"


def _plate_name(plate_id: str, plate: Mapping[str, Any]) -> str:
    label = plate.get("label")
    return f"{plate_id}, {label}" if label and label != plate_id else plate_id


def _plan_path(plan_id: str) -> Path:
    return print_records.PLANS_DIR / f"{print_records._safe_slug(str(plan_id))}.json"


def _selection(job: Mapping[str, Any]) -> dict[str, Any]:
    decisions = job.get("color_decisions")
    selection = decisions.get("selection") if isinstance(decisions, dict) else None
    if not isinstance(selection, dict):
        selection = job.get("filament_selection")
    return selection if isinstance(selection, dict) else {}


def _derived_keys(job: Mapping[str, Any], gcode_path: Any) -> list[str]:
    if not gcode_path:
        return []
    want = Path(str(gcode_path)).resolve()
    for row in job.get("derived_plates") or ():
        if isinstance(row, dict) and row.get("gcode") and Path(str(row["gcode"])).resolve() == want:
            return [str(k) for k in row.get("part_keys") or ()]
    return []


def _loaded(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Loaded slots or toolheads with a recorded material, as planner tools."""
    slots = state.get("filament_slots")
    rows = []
    for key, slot in (slots.items() if isinstance(slots, dict) else ()):
        if not isinstance(slot, dict) or slot.get("loaded") is False or not slot.get("material"):
            continue
        try:
            tool = int(key)
        except (TypeError, ValueError):
            continue
        rows.append({"tool": tool, "material": slot["material"], "color": slot.get("color")})
    return rows


def _split_capable(adapter) -> bool:
    # The same rule the slicer applies before it slices a full-size split plan.
    from ..jobs import slice as jobs_slice
    generic = not (adapter.multi_slot and adapter.slots_bound_by_record)
    return not generic or jobs_slice._u1_split_color_supported(adapter, {}, {"mode": "single_color"})


def _size(value: Any) -> bool:
    """A real number that is finite and above zero; NaN and infinity are not sizes."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _one_line(exc: BaseException) -> str:
    return " ".join(str(exc).split())
