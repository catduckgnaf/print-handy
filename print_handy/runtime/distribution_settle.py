"""Operator settlement for one uncertain distributed-plate start (#2114).

This command is an operator's recorded answer only. It never reads a printer,
uploads or starts anything. The plan lock is shared with print records and
other distribution writers so an answer cannot race a completion or another
settlement.
"""
from __future__ import annotations

import json
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Mapping

from . import plan_distribution, print_next, print_records, state_file, distribution_prepare
from .distribution_start import ASSIGNMENT_KEY, DistributionError, _load, _write

ANSWERS = ("started", "not-started", "failed")
# How long after its approval a start can still be running (#2037): print_next.start lets print-now
# run START_TIMEOUT_S, then stops it with STOP_GRACE_S and reaps it within STOP_REAP_TIMEOUT_S. The
# margin covers the fresh idle check before print-now and the final read of its output. A "starting"
# plate younger than this, or whose claim is still pending and this young, is not settled.
LIVE_START_S = print_next.START_TIMEOUT_S + print_next.STOP_GRACE_S + print_next.STOP_REAP_TIMEOUT_S + 60.0


def command(plan_id: str, plate_id: str, answer: str | None = None, *, as_json: bool = False) -> str:
    """Show or settle one unresolved plate; ``answer`` is operator supplied."""
    if answer not in (None, *ANSWERS):
        raise DistributionError("answer must be --started, --not-started or --failed")
    path = plan_distribution._plan_path(plan_id)
    claim_released = False
    with state_file.locked(path, raise_on_timeout=True):
        plan = _load(plan_id)
        part, assignment = _settleable(plan_id, plan, plate_id, answer=answer)
        start = assignment.get("start") or {}
        output = str(start.get("detail") or "(no print-now output was recorded)")
        printer_id = assignment.get("printer_id")
        state = str(assignment.get("state"))
        with ExitStack() as locks:
            claim = None
            if answer is not None:
                claim = _claim_for(plan, part, assignment)
                record = None
                if claim is not None:
                    locks.enter_context(state_file.locked(claim, raise_on_timeout=True))
                    if answer in ("not-started", "failed"):
                        record = _verify_own_claim(
                            claim, plan_id, plate_id, int(part.get("completed_quantity") or 0) + 1,
                            str((assignment.get("artifact") or {}).get("gcode_sha256") or ""))
                        claim_released = record is not None
                    else:
                        record = _read_claim(claim)
                live = _still_live(state, start, claim, record)
                if live:
                    raise DistributionError(
                        f"{plate_id}'s start on {distribution_prepare._name(str(printer_id))} may still be "
                        f"running ({live}); nothing changed. Wait for print-now to finish, check the printer, "
                        "then settle it")
                if answer == "not-started" and isinstance(record, dict) and record.get("outcome") == "started":
                    raise DistributionError(
                        f"print-now reported that it started {plate_id} on "
                        f"{distribution_prepare._name(str(printer_id))}, so it cannot be recorded as not "
                        "started; nothing changed. Check the printer, then settle it with --started")
                now = print_records.utc_now()
                if answer == "started":
                    part[ASSIGNMENT_KEY] = {**assignment, "state": "started", "approval": "approved",
                                            "start": {**start, "settled_by": "operator", "settled_at": now,
                                                      "outcome": "started"}}
                elif answer == "failed":
                    part[ASSIGNMENT_KEY] = {
                        **{key: value for key, value in assignment.items() if key not in ("start", "last_start")},
                        "state": "print_failed", "approval": "pending",
                        "print_failure": {"at": now, "success": False, "settled_by": "operator"},
                        "last_start": {**start, "settled_by": "operator", "settled_at": now,
                                       "outcome": "failed", "detail": output}}
                else:
                    part[ASSIGNMENT_KEY] = {
                        **{key: value for key, value in assignment.items() if key not in ("start", "last_start")},
                        "state": "prepared", "approval": "pending",
                        "last_start": {**start, "settled_by": "operator", "settled_at": now,
                                       "outcome": "not-started", "detail": output}}
                # Release the verified claim before the plan write, with both locks held.
                # An interruption between the two leaves the plate still unresolved and
                # the claim gone, so the same --settle answer can be repeated safely.
                # The reverse order could leave a prepared plate behind a stale claim.
                if claim is not None and claim_released:
                    claim.unlink(missing_ok=True)
                _write(path, plan)
    if as_json:
        return json.dumps({"plan_id": plan_id, "plate_id": plate_id,
                           "printer_id": printer_id, "previous_state": state,
                           "answer": answer, "state": ("started" if answer == "started" else
                                                         "print_failed" if answer == "failed" else
                                                         "prepared" if answer == "not-started" else state),
                           "approval": ("approved" if answer == "started" else
                                        "pending" if answer in ("not-started", "failed") else assignment.get("approval")),
                           "print_now_output": output,
                           "claim_released": claim_released if answer in ("not-started", "failed") else False}, indent=2)
    summary = f"{plate_id} on {distribution_prepare._name(str(printer_id))}: {state}. Print-now: {output}"
    if answer == "started":
        return summary + "\nRecorded as started; its claim is kept and it will not be started again."
    if answer == "failed":
        return summary + "\nRecorded as failed with no print record; approval is pending. Run --prepare and confirm the bed before a new start, or move it with --reassign."
    if answer == "not-started":
        return summary + "\nRecorded as not started; it is prepared with approval pending. Confirm the bed again before starting."
    if state == "started":
        return summary + f"\nTo clear a started plate whose print record never arrived: --settle {plate_id} --failed. No state changed."
    return summary + f"\nTo record what you observed: --settle {plate_id} --started or --settle {plate_id} --not-started. No state changed."


def _settleable(plan_id: str, plan: dict[str, Any], plate_id: str, *, answer: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    block, problems = plan_distribution.recorded(plan)
    if block is None:
        raise DistributionError(f"plan {plan_id} has no recorded distribution proposal")
    if problems:
        raise DistributionError(f"plan {plan_id} changed since the proposal was recorded: {'; '.join(problems)}")
    part = next((row for row in plan.get("parts") or ()
                 if isinstance(row, dict) and str(row.get("id")) == str(plate_id)), None)
    if part is None:
        raise DistributionError(f"plate {plate_id} is not part of plan {plan_id}")
    remaining = {str(row.get("id")) for row, _done in print_next.remaining_parts(plan)}
    if str(plate_id) not in remaining:
        raise DistributionError(f"plate {plate_id} is already settled by its print record")
    assignment = part.get(ASSIGNMENT_KEY)
    state = assignment.get("state") if isinstance(assignment, dict) else "unassigned"
    if answer == "failed":
        if not isinstance(assignment, dict) or state != "started":
            raise DistributionError(
                f"plate {plate_id} is {state}, not started; --failed only clears a started plate whose print record never arrived")
        return part, assignment
    allowed = ("starting", "start_uncertain", "started") if answer is None else ("starting", "start_uncertain")
    if not isinstance(assignment, dict) or state not in allowed:
        raise DistributionError(f"plate {plate_id} is {state}, not starting or start_uncertain; it cannot be settled")
    return part, assignment


def _claim_for(plan: Mapping[str, Any], part: Mapping[str, Any], assignment: Mapping[str, Any]) -> Path | None:
    artifact = assignment.get("artifact")
    sha = str((artifact or {}).get("gcode_sha256") or "")
    if not sha:
        return None
    target = {"plan_id": plan.get("plan_id") or "", "part_id": part.get("id") or "",
              "copy": int(part.get("completed_quantity") or 0) + 1, "gcode_sha256": sha}
    return print_next.claim_path(target)


def _still_live(state: str, start: Mapping[str, Any], claim: Path | None,
                record: Mapping[str, Any] | None) -> str | None:
    """Why a "starting" plate's print-now may still be running, or None once it cannot be.

    The start approval and the pending claim are both stamped when the start
    begins, and print_next.start ends every print-now within LIVE_START_S. A
    start older than that whose claim is still pending was abandoned (a crash
    or restart mid-start) and can be settled.
    """
    if state != "starting":
        return None
    now = time.time()
    approved = print_records._timestamp(start.get("approved_at"))
    if approved is not None and now - approved < LIVE_START_S:
        return f"approved at {start.get('approved_at')}"
    if claim is not None and isinstance(record, Mapping) and record.get("outcome") == "pending":
        try:
            age = now - claim.stat().st_mtime
        except OSError:
            age = 0.0  # fail closed: a pending claim of unknown age may belong to a live start
        if age < LIVE_START_S:
            return "its start claim is still pending"
    return None


def _read_claim(path: Path) -> dict[str, Any] | None:
    """The claim record, or None when there is none or it cannot be read."""
    try:
        claim = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return claim if isinstance(claim, dict) else None


def _verify_own_claim(path: Path, plan_id: str, plate_id: str, copy: int, sha: str) -> dict[str, Any] | None:
    """Verify the exact claim under its lock and return it; None means there is no claim to release."""
    try:
        claim = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise DistributionError(f"could not verify the start claim for {plate_id}; it was not removed") from exc
    if not isinstance(claim, dict):
        raise DistributionError(f"the start claim for {plate_id} is not a claim record; it was not removed")
    if (claim.get("plan_id"), str(claim.get("part_id")), claim.get("copy"), claim.get("gcode_sha256")) != (
            plan_id, str(plate_id), copy, sha):
        raise DistributionError(f"the start claim for {plate_id} does not match its plan record; it was not removed")
    return claim
