"""Start one prepared plate of a recorded distribution on its own printer (#2037, slice 5).

Opt-in and one plate at a time: nothing here runs unless an operator asks with
``model_job distribution-plan <plan_id> --start <plate_id> --bed-clear-sha256 <sha>``.
The SHA256 is the operator's bed-clear confirmation for that plate's prepared
G-code on its destination printer, and it is the plate's start approval: it
names exactly one artifact, so it cannot approve another plate or a later
slice. ``--bed-clear-printer`` names the printer whose bed was checked, so a
plate moved since, even one whose G-code came out identical, is refused.
Approving one plate changes no other plate.

The start itself goes through print_next.start, the same path a next-plate
button uses: a fresh idle check of the destination printer, the durable
one-start claim per plan, plate, copy and G-code, and print-now in a
subprocess with every busy, artifact, approval and upload gate it already
has. Nothing is retried, resent or moved to another printer here.

Each plate keeps its own start state on its recorded assignment:

- ``starting``: the approval is recorded and print-now was asked to run. A
  plate left in this state (a crash or restart mid-start) is treated as
  possibly started and is never started again from here.
- ``started``: print-now sent the start.
- ``start_uncertain``: print-now timed out, was stopped or ended without a
  clean refusal; the plate may have started. Check the printer.
- A clean refusal (nothing was uploaded or started) puts the plate back to
  ``prepared`` with approval pending, so a new start needs a new approval.
- ``print_failed``: the print record for a started plate came back failed or
  cancelled (print_records.update_multipart_plan); approval is pending again.
- A plate with more than one copy goes back to ``prepared`` with approval
  pending when a copy completes and copies are left; the completed copy's
  start is kept as ``last_start``. Each copy takes its own start claim.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from . import distribution_prepare, plan_distribution, print_next, print_records, state_file
from .plan_distribution import ASSIGNMENT_KEY, DistributionError

# A plate in one of these states may already be on a printer: it is never started again,
# prepared again or given a new proposal until it completes or its print record says it failed.
STARTED_STATES = distribution_prepare.STARTED_STATES
SHA_LENGTH = 64

Starter = Callable[[Mapping[str, Any]], Awaitable[tuple[bool, str]]]


def started_plates(plan: Mapping[str, Any]) -> list[str]:
    """Remaining plates whose recorded assignment may already be on a printer."""
    left = {str(part.get("id")) for part, _done in print_next.remaining_parts(plan)}
    rows = []
    for part in plan.get("parts") or ():
        kept = part.get(ASSIGNMENT_KEY) if isinstance(part, dict) else None
        if str(part.get("id")) in left and isinstance(kept, dict) and kept.get("state") in STARTED_STATES:
            rows.append(str(part.get("id")))
    return rows


def start(plan_id: str, plate_id: str, bed_clear_sha256: str,
          starter: Starter | None = None, bed_clear_printer: str | None = None) -> tuple[bool, str, dict[str, Any]]:
    """Approve and start one prepared plate. Returns whether print-now sent it, its words, and the plan.

    ``bed_clear_printer`` is the printer whose bed the operator confirmed. Without it the
    confirmation is for the printer the plate is prepared for as this call begins.
    """
    sha = str(bed_clear_sha256 or "").strip().lower()
    if len(sha) != SHA_LENGTH or any(c not in "0123456789abcdef" for c in sha):
        raise DistributionError("the bed-clear confirmation must be the 64-character SHA256 of the plate's "
                                "prepared G-code")
    plan = _load(plan_id)
    part, kept = _startable(plan_id, plan, plate_id)
    artifact = kept["artifact"]
    if sha != artifact.get("gcode_sha256"):
        raise DistributionError(f"the bed-clear confirmation does not name {plate_id}'s prepared G-code for "
                                f"{_name(artifact.get('printer_id'))}; confirm the bed for that exact file")
    confirmed = str(artifact["printer_id"]) if bed_clear_printer is None else str(bed_clear_printer)
    _confirmed_here(plate_id, artifact, confirmed)
    path = plan_distribution._plan_path(plan_id)
    with state_file.locked(path, raise_on_timeout=True):
        latest = _load(plan_id)
        part, kept = _startable(plan_id, latest, plate_id)
        if kept["artifact"].get("gcode_sha256") != sha:
            raise DistributionError(f"{plate_id} was prepared again while the start was approved; "
                                    "confirm the bed for the new G-code")
        # The same G-code can be prepared for another printer after a move: the bed must be the one confirmed,
        # and the target is built from the record this start is written on.
        _confirmed_here(plate_id, kept["artifact"], confirmed)
        target = _target(latest, part, kept["artifact"])
        part[ASSIGNMENT_KEY] = {**kept, "approval": "approved", "state": "starting",
                                "start": {"requested": "operator", "approved_at": print_records.utc_now(),
                                          "printer_id": kept["printer_id"], "gcode_sha256": sha}}
        _write(path, latest)
    run = starter or print_next.start
    try:
        ok, detail = asyncio.run(run(target))
    except BaseException as exc:
        # print_next.start returns its own outcome; anything raised here left the start unknown.
        _settle(plan_id, plate_id, sha, "start_uncertain",
                f"the start ended without an outcome ({' '.join(str(exc).split()) or type(exc).__name__})")
        raise
    lines = str(detail or "").strip().splitlines()
    refused = not ok and bool(lines) and lines[-1].startswith("REFUSED:")
    state = "started" if ok else ("prepared" if refused else "start_uncertain")
    plan = _settle(plan_id, plate_id, sha, state, detail)
    return ok, str(detail or ""), plan


def _confirmed_here(plate_id: str, artifact: Mapping[str, Any], confirmed: str) -> None:
    if confirmed != str(artifact.get("printer_id")):
        raise DistributionError(f"the bed was confirmed clear on {_name(confirmed)}, but {plate_id} is prepared for "
                                f"{_name(artifact.get('printer_id'))}; confirm that printer's bed")


def command(plan_id: str, plate_id: str, bed_clear_sha256: str, *, as_json: bool = False,
            starter: Starter | None = None, bed_clear_printer: str | None = None) -> tuple[bool, str]:
    """The ``model_job distribution-plan <plan_id> --start <plate_id>`` answer, and whether it started."""
    ok, detail, plan = start(plan_id, plate_id, bed_clear_sha256, starter=starter,
                             bed_clear_printer=bed_clear_printer)
    row = next((p.get(ASSIGNMENT_KEY) or {} for p in plan.get("parts") or ()
                if isinstance(p, dict) and str(p.get("id")) == str(plate_id)), {})
    if as_json:
        return ok, json.dumps({"plan_id": plan.get("plan_id"), "plate_id": plate_id, "started": ok,
                               "assignment": row, "detail": detail}, indent=2)
    name = _name(row.get("printer_id"))
    head = {"started": f"Started {plate_id} on {name}.",
            "prepared": f"{plate_id} was not started on {name}: nothing was uploaded or started, and its "
                        "approval is pending again.",
            "start_uncertain": f"{plate_id} may have started on {name}. Check the printer before doing "
                               "anything else; it will not be started again from here."}.get(
        row.get("state"), f"{plate_id} is now {row.get('state') or 'unknown'} on {name}.")
    block = plan.get("distribution") or {}
    return ok, "\n".join((head, "print-now said:", detail.strip() or "(no output)", "",
                          plan_distribution.describe(plan, block)))


def plan_link(job: Mapping[str, Any], gcode: Path) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The plan and plate a prepared destination job's G-code was bound to, or None.

    A destination job (distribution_prepare._destination_job) is not the
    plate's own job, so its start record would not name the plan. The link is
    trusted only when the plan's recorded assignment still binds exactly this
    G-code to that plate, so a stale or copied job cannot credit a plan.
    """
    link = job.get("distribution_prepare") if isinstance(job, Mapping) else None
    if not isinstance(link, dict) or not link.get("plan_id") or not link.get("plate_id"):
        return None
    try:
        plan = print_next.load_plan(str(link["plan_id"]))
    except print_next.NextPlateError:
        return None
    want = Path(gcode).resolve()
    for part in plan.get("parts") or ():
        if not isinstance(part, dict) or str(part.get("id")) != str(link["plate_id"]):
            continue
        artifact = (part.get(ASSIGNMENT_KEY) or {}).get("artifact") or {}
        if artifact.get("gcode") and Path(str(artifact["gcode"])).resolve() == want:
            return plan, part
    return None


_CLOCK_SKEW_S = 60.0
# The longest a print-now start runs; matches distribution_settle.LIVE_START_S.
_START_WINDOW_S = (print_next.START_TIMEOUT_S + print_next.STOP_GRACE_S
                   + print_next.STOP_REAP_TIMEOUT_S + _CLOCK_SKEW_S)
_UNKNOWN_PRINTERS = frozenset(("", "unknown", "Klipper 3D Printer"))


def _failure_matches_start(kept: Mapping[str, Any], data: Mapping[str, Any]) -> bool:
    """Whether a failed print record belongs to this plate's current start (#2145)."""
    start = kept.get("start") if isinstance(kept.get("start"), Mapping) else {}
    expected_id = str(start.get("printer_id") or kept.get("printer_id") or "").strip()
    if expected_id:
        rec_pid = str(data.get("printer_id") or "").strip()
        rec_printer = str(data.get("printer") or "").strip()
        if rec_pid:
            if rec_pid != expected_id:
                return False
        else:
            if not rec_printer or rec_printer in _UNKNOWN_PRINTERS:
                return False
            if rec_printer.casefold() not in {expected_id.casefold(), _name(expected_id).casefold()}:
                return False
    approved = print_records._timestamp(start.get("approved_at"))
    if approved is not None:
        rec_start = print_records._timestamp(data.get("started_at"))
        rec_done = print_records._timestamp(data.get("completed_at"))
        # A later print on the same printer is not this start: the print began within the
        # start's own window (its recorded outcome, or the longest a start may run).
        outcome = print_records._timestamp(start.get("outcome_at"))
        ceiling = outcome + _CLOCK_SKEW_S if outcome is not None else approved + _START_WINDOW_S
        if rec_start is not None:
            if rec_start < approved or rec_start > ceiling:
                return False
        elif rec_done is not None:
            # No start time: place the print by its recorded duration. A print runs far longer
            # than the start window, so the window bounds when it began, never when it ended.
            duration = data.get("print_duration_seconds")
            if isinstance(duration, bool) or not isinstance(duration, (int, float)) \
                    or not 0 < duration < float("inf"):
                return False
            began = rec_done - float(duration)
            if began < approved - _CLOCK_SKEW_S or began > ceiling:
                return False
        else:
            return False
    return True


def note_print_failed(plan: dict[str, Any], part_id: str, data: Mapping[str, Any]) -> bool:
    """Mark a started plate whose print record failed; approval is pending again. True when changed."""
    for part in plan.get("parts") or ():
        if not isinstance(part, dict) or str(part.get("id")) != str(part_id):
            continue
        if part.get("status") == "completed":
            return False  # finished work is never reopened by a late or repeated failure
        kept = part.get(ASSIGNMENT_KEY)
        if not isinstance(kept, dict) or kept.get("state") not in STARTED_STATES:
            return False
        if not _failure_matches_start(kept, data):
            return False
        part[ASSIGNMENT_KEY] = {**kept, "state": "print_failed", "approval": "pending",
                                # Kept through later steps: it tells this start's claim from a newer one.
                                "failed_start": dict(kept.get("start") or {}),
                                "print_failure": {"at": data.get("completed_at") or print_records.utc_now(),
                                                  "success": data.get("success")}}
        return True
    return False


def _startable(plan_id: str, plan: dict[str, Any], plate_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The plate's part and its prepared assignment, refused unless it may start now."""
    block, problems = plan_distribution.recorded(plan)
    if block is None:
        raise DistributionError(f"plan {plan_id} has no recorded distribution proposal")
    if problems:
        raise DistributionError(f"plan {plan_id} changed since the proposal was recorded: "
                                f"{'; '.join(problems)}; ask for a fresh proposal")
    proposal = block["proposal"]
    if not plan_distribution.assigns_plates(proposal):
        raise DistributionError(f"the recorded proposal for plan {plan_id} assigns no plates: "
                                f"{proposal.get('reason')}")
    proposed = {str(p.get("id")) for p in block.get("plates") or ()}
    left = {str(part.get("id")): part for part, _done in print_next.remaining_parts(plan)}
    if set(left) - proposed:
        raise DistributionError(plan_distribution._changed(plan_id, proposed, set(left)).replace(
            " while the proposal was made", " since the proposal was recorded"))
    if str(plate_id) not in proposed:
        raise DistributionError(f"{plate_id} is not a plate of the recorded proposal for plan {plan_id}")
    if str(plate_id) not in left:
        raise DistributionError(f"{plate_id} is already complete")
    # remaining_parts gives normalized copies; the start is recorded on the plan's own part.
    part = next(p for p in plan.get("parts") or () if isinstance(p, dict) and str(p.get("id")) == str(plate_id))
    row = next(a for a in proposal["assignments"] if a["plate_id"] == str(plate_id))
    kept = part.get(ASSIGNMENT_KEY) or {}
    if kept.get("assignment_digest") != proposal["assignment_digest"] or any(
            kept.get(key) != row.get(key) for key in ("printer_id", "tool")):
        raise DistributionError(f"{plate_id}'s recorded assignment does not match the proposal; "
                                "ask for a fresh proposal")
    state = kept.get("state")
    if state in STARTED_STATES:
        when = (kept.get("start") or {}).get("approved_at") or "earlier"
        raise DistributionError(
            f"{plate_id} was already sent to start on {_name(kept.get('printer_id'))} at {when} "
            f"(state {state}); it is never started again from here. Check the printer")
    if state == "print_failed":
        raise DistributionError(
            f"{plate_id}'s print on {_name(kept.get('printer_id'))} failed. Run --prepare again "
            "and confirm the bed for the plate before a new start")
    problem = distribution_prepare._still_prepared(kept, {**row, "assignment_digest":
                                                          proposal["assignment_digest"]})
    if problem:
        raise DistributionError(f"{plate_id} cannot start: {problem}; run --prepare first")
    source = _source_claim(plan, part)
    if source is not None:
        raise DistributionError(f"{plate_id} was already started from a next-plate button; it is not "
                                f"started again on another printer (claim {source.name})")
    return part, kept


def _source_claim(plan: Mapping[str, Any], part: Mapping[str, Any]) -> Path | None:
    """The next-plate start claim for this plate's own G-code, when one is held.

    A plate prepared for the printer it was laid out for starts its own
    G-code, so its distribution start takes this same claim. That claim is
    the distribution's own, recorded with the plate's start, and is left to
    print_next.start, which refuses it with its own words on how to allow one
    new try. A claim taken after that start had its outcome is a next-plate
    button's own, even for the same G-code.
    """
    gcode = Path(str(part.get("gcode_path") or ""))
    if not gcode.is_file():
        return None
    sha = print_next._sha256(gcode)
    claim = _start_claim(plan, part, sha)
    if not claim.exists():
        return None
    kept = part.get(ASSIGNMENT_KEY) or {}
    own = any(began.get("gcode_sha256") == sha and _claimed_by(claim, began)
              for began in (kept.get("start") or {}, kept.get("failed_start") or {}))
    return None if own else claim


def _start_claim(plan: Mapping[str, Any], part: Mapping[str, Any], sha: str) -> Path:
    """Where the start claim for the plate's next copy of this G-code is kept."""
    return print_next.claim_path({"plan_id": plan.get("plan_id"), "part_id": part.get("id"),
                                  "copy": int(part.get("completed_quantity") or 0) + 1, "gcode_sha256": sha})


def _claimed_by(claim: Path, began: Mapping[str, Any]) -> bool:
    """Whether the claim was taken by this distribution start, and not by a later one.

    A start takes its claim before its outcome is recorded. A claim that cannot be read or
    placed counts as someone else's, so nothing is started or released over it.
    """
    try:
        taken = json.loads(claim.read_text(encoding="utf-8")).get("claimed_at")
    except (OSError, ValueError, AttributeError):
        return False
    taken = print_records._timestamp(taken)
    ended = print_records._timestamp(began.get("outcome_at") or began.get("settled_at"))
    # Both are whole seconds of this host's clock.
    return taken is not None and ended is not None and taken <= ended


def release_failed_claim(plan: Mapping[str, Any], part: Mapping[str, Any]) -> None:
    """Free the start claim of a plate whose print came back failed, when the plate gets a new assignment.

    The new assignment drops the failed start, and the claim it left would then read as a
    next-plate start and refuse the plate on every printer. The caller holds the plan lock and
    writes the plan after this, so an interruption leaves the plate failed and the step repeatable.
    A claim that is not provably the failed start's own is left alone.
    """
    kept = part.get(ASSIGNMENT_KEY) or {}
    began = kept.get("failed_start") or {}
    sha = str(began.get("gcode_sha256") or "")
    if kept.get("state") in STARTED_STATES or not sha:
        return
    from .distribution_settle import _verify_own_claim

    claim = _start_claim(plan, part, sha)
    with state_file.locked(claim, raise_on_timeout=True):
        copy = int(part.get("completed_quantity") or 0) + 1
        if _verify_own_claim(claim, str(plan.get("plan_id")), str(part.get("id")), copy, sha) is not None \
                and _claimed_by(claim, began):
            claim.unlink(missing_ok=True)


def _target(plan: Mapping[str, Any], part: Mapping[str, Any], artifact: Mapping[str, Any]) -> dict[str, Any]:
    """The start target for the plate's prepared G-code, in the shape print_next.start takes."""
    done = int(part.get("completed_quantity") or 0)
    job_path = Path(str(artifact["job_json"])).expanduser().resolve()
    sha = str(artifact["gcode_sha256"])
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DistributionError(f"{part.get('id')}'s prepared job cannot be read ({exc})") from exc
    return {"plan_id": plan.get("plan_id"), "part_id": part["id"], "label": part.get("label") or part["id"],
            "where": "", "title": job.get("title") or job_path.parent.name,
            # Later copies and failed-copy retries print the same G-code again: print-now needs
            # --reprint with this copy's fresh bed-clear confirmation when the approval was used.
            "copy": done + 1, "quantity": part.get("quantity") or 1,
            "reprint": done > 0 or print_next.retry_reprint_needed(plan, part, job_path, job, sha),
            "job_json": str(artifact["job_json"]), "gcode": str(artifact["gcode"]),
            "gcode_sha256": sha,
            # The printer the plate was prepared for, whose bed the operator confirmed.
            "printer_id": str(artifact["printer_id"])}


def _settle(plan_id: str, plate_id: str, sha: str, state: str, detail: str) -> dict[str, Any]:
    """Record the start's outcome on the one plate it was for."""
    path = plan_distribution._plan_path(plan_id)
    lines = str(detail or "").strip().splitlines()
    with state_file.locked(path, raise_on_timeout=True):
        plan = _load(plan_id)
        for part in plan.get("parts") or ():
            if not isinstance(part, dict) or str(part.get("id")) != str(plate_id):
                continue
            kept = part.get(ASSIGNMENT_KEY) or {}
            began = kept.get("start") or {}
            if kept.get("state") != "starting" or began.get("gcode_sha256") != sha:
                break  # another writer moved this plate on; its record stands
            outcome = {**began, "outcome_at": print_records.utc_now(), "detail": lines[-1] if lines else ""}
            if state == "prepared":
                part[ASSIGNMENT_KEY] = {**{k: v for k, v in kept.items() if k != "start"}, "state": "prepared",
                                        "approval": "pending", "last_start": {**outcome, "outcome": "refused"}}
            else:
                part[ASSIGNMENT_KEY] = {**kept, "state": state, "start": {**outcome, "outcome": state}}
        _write(path, plan)
    return plan


def _load(plan_id: str) -> dict[str, Any]:
    try:
        return print_next.load_plan(plan_id)
    except print_next.NextPlateError as exc:
        raise DistributionError(str(exc)) from exc


def _write(path: Path, plan: Mapping[str, Any]) -> None:
    print_records._atomic_write(path, json.dumps(plan, ensure_ascii=False, indent=2) + "\n")


def _name(printer_id: Any) -> str:
    return distribution_prepare._name(str(printer_id)) if printer_id else "its printer"
