"""Resolve and start the next required plate of a multipart plan.

Used by the ``/print-next <plan_id>`` chat command. Resolution is exact: the plan part must record the archived
``job_json`` and absolute ``gcode_path`` written when the plate was sliced.
Bare filenames are never searched for, because names like ``plate_1.gcode``
repeat across jobs and a guess could start the wrong plate.

Starting always goes through ``python3 -m print_handy.core.model_job print-now`` in a subprocess, so the
existing busy, mesh, filament, artifact binding, approval and upload gates stay
authoritative. This module never uploads or starts anything itself.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.error import URLError

from .. import settings
from ..core import print_name
from . import _config, state_file

ARCHIVE = _config.archive_dir()
CLAIMS_DIR = _config.state_dir() / "print-next-claims"
# print-now runs as a module in a subprocess: python3 -m print_handy.core.model_job print-now ...
MODEL_JOB_MODULE = "print_handy.core.model_job"
START_LABEL = "Start next plate · bed is clear"
CANCEL_LABEL = "Cancel"
START_TIMEOUT_S = 420
STOP_GRACE_S = 2.0
STOP_REAP_TIMEOUT_S = 15.0


class NextPlateError(ValueError):
    """The plan cannot name one exact, current artifact. Nothing was started."""


class ReprintNeedsReslice(NextPlateError):
    """A numbered print cannot be repeated exactly; only a re-slice can print it again.

    Raised by ``print_control.resolve_print`` for "print N" when print N's own
    G-code or printer is no longer what it was (the file is gone or changed,
    the job was re-sliced since, or its printer left the roster). It never
    substitutes another slice. Chat offers a re-slice of the job's saved
    source instead; callers that do not know this subclass still see a
    plain NextPlateError with the reason.
    """

    def __init__(self, number: int, title: str, job_json: str, reason: str,
                 printer_id: str | None = None):
        super().__init__(f"print #{number} cannot be repeated exactly: {reason}")
        self.number = number
        self.title = title
        self.job_json = job_json
        self.reason = reason
        self.printer_id = printer_id


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def required_parts(plan: Mapping[str, Any]) -> list[tuple[dict[str, Any], int]]:
    """Every required part in plan order, finished ones included, each with its completed copy count."""
    from .print_records import _plan_parts

    rows = []
    for part in _plan_parts(plan.get("parts")):
        if part.get("optional") is True or part.get("required") is False:
            continue
        if part.get("alternative_group") and part.get("selected") is not True:
            continue
        quantity = part["quantity"]
        rows.append((part, quantity if part.get("status") == "completed" else part["completed_quantity"]))
    return rows


def remaining_parts(plan: Mapping[str, Any]) -> list[tuple[dict[str, Any], int]]:
    """Required parts with copies left, in plan order, each with its completed copy count."""
    return [(part, done) for part, done in required_parts(plan) if done < part["quantity"]]


def next_required_part(plan: Mapping[str, Any], part_id: str | None = None) -> tuple[dict[str, Any], int] | None:
    """First required part with copies left (same ordering as the completion summary).

    With ``part_id`` only that exact remaining part qualifies; a completed or unknown id gives None.
    """
    rows = remaining_parts(plan)
    if part_id is None:
        return rows[0] if rows else None
    return next((row for row in rows if str(row[0].get("id")) == str(part_id)), None)


def has_exact_start_target(part: Mapping[str, Any] | None) -> bool:
    return bool(part and part.get("job_json") and part.get("gcode_path"))


def load_plan(plan_id: str, plans_dir: Path | None = None) -> dict[str, Any]:
    from .print_records import PLANS_DIR, _safe_slug

    raw = str(plan_id or "").strip()
    slug = _safe_slug(raw, "")
    if not slug or slug != raw:
        raise NextPlateError("unknown plan id")
    path = (plans_dir or PLANS_DIR) / f"{slug}.json"
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise NextPlateError(f"no plan named {slug}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise NextPlateError(f"plan {slug} is unreadable") from exc
    if not isinstance(plan, dict):
        raise NextPlateError(f"plan {slug} is malformed")
    plan.setdefault("plan_id", slug)
    return plan


def _printer_name(printer_id: Any) -> str:
    """The roster name of a printer, else its id."""
    try:
        return str(settings.by_id(str(printer_id)).get("name") or printer_id)
    except settings.SettingsError:
        return str(printer_id)


def distribution_elsewhere(plan: Mapping[str, Any], part: Mapping[str, Any]) -> str | None:
    """Why a next-plate start must not start this plate's own G-code, or None when it may.

    A next-plate start runs the plate's own G-code on the printer its JOB.json
    names. A plate that a recorded distribution (#2037) assigned to another
    printer is started only there, through ``distribution-plan --start``, with
    its own bed-clear confirmation for that printer. That holds whatever the
    assignment's state (proposed, prepared, failed or print_failed), and it
    fails closed: when the plate's own printer cannot be read, a plate with an
    assignment is not started from here. A plate kept on its own printer whose
    is started here only while its assignment is prepared: not before
    --prepare has checked its G-code against its assigned tool, not when that
    check failed (a tool mismatch, an unusable slice), and not after its
    distribution start failed or was cancelled, until --prepare passes again.
    """
    own = next((p for p in plan.get("parts") or () if isinstance(p, dict) and str(p.get("id")) == str(part.get("id"))),
               part)
    kept = own.get("distribution_assignment")
    if not isinstance(kept, dict):
        return None
    if kept.get("state") in ("starting", "started", "start_uncertain"):
        # This plate was sent to start on its distribution printer; a next-plate start here
        # would print it a second time.
        return (f"{part.get('label') or part.get('id')} was already sent to start on printer "
                f"{kept.get('printer_id')} through its distribution; it is not started again here")
    from ..jobs import store

    try:
        job = json.loads(Path(str(own.get("job_json") or part.get("job_json"))).read_text(encoding="utf-8"))
        here = store._job_printer_id(job) if isinstance(job, dict) else None
    except (OSError, ValueError, TypeError, settings.SettingsError):
        here = None
    if here is not None and str(kept.get("printer_id")) == str(here):
        if kept.get("state") == "failed":
            # Preparing it here failed, for instance because its own G-code was sliced for another
            # tool than the one that holds its material now: starting that G-code would print from
            # the wrong tool, so it waits until the cause is fixed and --prepare passes.
            return (f"{part.get('label') or part.get('id')} could not be prepared for "
                    f"{_printer_name(here)}: {kept.get('failure') or 'its preparation failed'}. "
                    f"Fix that and run distribution-plan {plan.get('plan_id')} --prepare again")
        if kept.get("state") == "print_failed":
            # Its distribution start failed or was cancelled: like distribution-plan --start, a new
            # try waits for --prepare to check its G-code again and for a fresh bed-clear approval.
            return (f"{part.get('label') or part.get('id')}'s print on {_printer_name(here)} failed. "
                    f"Run distribution-plan {plan.get('plan_id')} --prepare again before a new start")
        if kept.get("state") != "prepared":
            # Recorded but not prepared yet: --prepare has not checked that its own G-code was sliced
            # for the tool the distribution gave it, so it may print from the wrong tool.
            return (f"{part.get('label') or part.get('id')} is kept on {_printer_name(here)} by its recorded "
                    f"distribution but is not prepared yet. Run distribution-plan {plan.get('plan_id')} "
                    "--prepare before starting it")
        return None
    return (f"{part.get('label') or part.get('id')} is assigned to {_printer_name(kept.get('printer_id'))} by its "
            f"recorded distribution; start it there with distribution-plan {plan.get('plan_id')} --start "
            f"{part.get('id')} and its own bed-clear confirmation")


def approval_used(job_path: Path, job: Mapping[str, Any], gcode_sha256: str) -> bool:
    """Whether a bed-clear approval for ``gcode_sha256`` was already consumed (#2145)."""
    for entry in job.get("approvals") or ():
        if isinstance(entry, Mapping) and entry.get("gcode_sha256") == gcode_sha256 and entry.get("consumed_at"):
            return True
    from .. import state_layout
    from ..core import launch_state
    from ..jobs import store

    try:
        printer_id = store._job_printer_id(job)
        db = launch_state.db_path(printer_id)
    except (settings.SettingsError, state_layout.StrandedStateError):
        return False
    if not db.is_file():
        return False
    try:
        con = sqlite3.connect(db)
    except sqlite3.Error:
        # The database became unreadable after is_file() passed: unknown, so the normal flow decides.
        return False
    try:
        row = con.execute(
            "SELECT 1 FROM approvals WHERE job_json=? AND gcode_sha256=? LIMIT 1",
            (str(job_path.resolve()), gcode_sha256),
        ).fetchone()
    except sqlite3.Error:
        return False
    finally:
        con.close()
    return bool(row)


def retry_reprint_needed(plan: Mapping[str, Any], part: Mapping[str, Any],
                         job_path: Path, job: Mapping[str, Any], gcode_sha256: str) -> bool:
    """True when retrying a prepared plate whose prior copy consumed its approval (#2145)."""
    own = next((p for p in plan.get("parts") or () if isinstance(p, dict) and str(p.get("id")) == str(part.get("id"))),
               part)
    kept = own.get("distribution_assignment") if isinstance(own, Mapping) else None
    if not isinstance(kept, Mapping) or kept.get("state") != "prepared":
        return False
    last_start = kept.get("last_start")
    had_prior = bool(kept.get("print_failure")) or (
        isinstance(last_start, Mapping) and last_start.get("outcome") not in (None, "", "refused")
    )
    return had_prior and approval_used(job_path, job, gcode_sha256)


def resolve_next(plan: Mapping[str, Any], archive: Path | None = None, part_id: str | None = None) -> dict[str, Any]:
    """Return the exact artifact (the next required plate, or ``part_id``), or raise NextPlateError. Read only."""
    archive = (archive or ARCHIVE).resolve()
    found = next_required_part(plan, part_id)
    if found is None:
        if part_id is not None:
            raise NextPlateError(f"plate {part_id} is already complete or is not part of this plan")
        raise NextPlateError("every required part is already complete")
    if part_id is None:
        # The next plate this printer may start: a plate a recorded distribution assigned to another
        # printer is skipped here and started there.
        found = next((row for row in remaining_parts(plan) if distribution_elsewhere(plan, row[0]) is None), found)
    part, done = found
    elsewhere = distribution_elsewhere(plan, part)
    if elsewhere:
        raise NextPlateError(elsewhere)
    if not has_exact_start_target(part):
        raise NextPlateError(f"the plan does not record the exact sliced file for {part['label']}")
    job_path = Path(str(part["job_json"])).expanduser().resolve()
    gcode = Path(str(part["gcode_path"])).expanduser().resolve()
    if job_path.name != "JOB.json" or not job_path.is_relative_to(archive) or not job_path.is_file():
        raise NextPlateError("recorded job is not an archived JOB.json")
    if not gcode.is_relative_to(job_path.parent) or gcode.suffix != ".gcode" or not gcode.is_file():
        raise NextPlateError("recorded G-code is missing or outside its job folder")
    if part.get("gcode_file") and Path(str(part["gcode_file"])).name != gcode.name:
        raise NextPlateError("recorded G-code name does not match the plan part")
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise NextPlateError("recorded JOB.json is unreadable") from exc
    known = {Path(str(job.get("gcode"))).resolve()} if job.get("gcode") else set()
    known |= {Path(str(row["gcode"])).resolve() for row in job.get("derived_plates") or []
              if isinstance(row, dict) and row.get("gcode")}
    if gcode not in known:
        raise NextPlateError("recorded G-code is not a current artifact of its JOB.json")
    sha = _sha256(gcode)
    run, plate = part.get("run", part.get("run_id")), part.get("plate", part.get("plate_id"))
    where = ", ".join(x for x in (f"Run {run}" if run is not None else "",
                                  f"Plate {plate}" if plate is not None else "") if x)
    return {"plan_id": plan.get("plan_id"), "part_id": part["id"], "label": part["label"],
            "where": where, "title": job.get("title") or job_path.parent.name,
            "copy": done + 1, "quantity": part["quantity"],
            "reprint": done > 0 or retry_reprint_needed(plan, part, job_path, job, sha),
            "job_json": str(job_path), "gcode": str(gcode), "gcode_sha256": sha,
            # The printer this approval is asked for (#2230 P19): start() refuses when the job has
            # since moved to another printer, whose bed nobody confirmed.
            "printer_id": job_printer_id(job),
            # Read here, off the event loop like the hash above, for the confirmation question.
            "temperatures": _target_temperatures(gcode)}


def _target_temperatures(gcode: Path) -> str:
    """'Target temperatures: nozzle 220 °C, bed 60 °C' of the plate's file, or '' when it names none."""
    from .print_control import target_temperatures_line
    try:
        return target_temperatures_line(gcode)
    except Exception:
        logging.getLogger(__name__).debug("could not read the target temperatures from the G-code", exc_info=True)
        return ""


def describe_plate(part: Mapping[str, Any]) -> dict[str, Any]:
    """Display facts for one plate: parts, colors, duration. Read only; unknowns stay unknown."""
    from . import discord_print_summary as summary

    gcode = str(part.get("gcode_path") or "")
    plate: dict[str, Any] = {}
    try:
        if gcode:
            plate = summary.find_job(gcode)[1] or {}
    except Exception:
        plate = {}
    seconds = plate.get("seconds")
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds < 0:
        try:
            seconds = summary.gcode_metadata(gcode)[0] if gcode else None
        except Exception:
            seconds = None
    parts = ", ".join(str(x) for x in plate.get("parts") or []) or str(part.get("label") or part.get("id"))
    color = " ".join(str(x) for x in (plate.get("color"), plate.get("material")) if x)
    return {"parts": parts, "colors": color or "colors unknown",
            "duration": f"~{summary.human(seconds)}" if isinstance(seconds, (int, float)) and seconds >= 0 else "time unknown"}


def plate_choice_label(part: Mapping[str, Any], number: int | None = None) -> str:
    """'Plate N: <parts> · <colors> · ~<duration>' for pickers. Discord caps option labels at 100."""
    info = describe_plate(part)
    number = number if number is not None else part.get("plate")
    head = f"Plate {number}" if number is not None else str(part.get("label") or part.get("id"))
    return f"{head}: {info['parts']} · {info['colors']} · {info['duration']}"[:100]


PLATE_LATER_LABEL = "Later"
# The smallest button label any transport keeps whole (Telegram's inline
# keyboard, 64); Discord keeps 80, and Matrix and web chat show the full
# text. Cutting here once means every transport shows the same labels.
PLATE_LABEL_LIMIT = 64
# One button per plate plus Later, inside the 25 every button transport takes.
PLATE_CHOICE_MAX = 24


def plate_question(plan: Mapping[str, Any]) -> tuple[str, list[str], list[str]] | None:
    """The shared 'Which plate is next?' prompt, or None when there is no choice to make.

    Asked by /print-next without a plate on every transport (Discord,
    Telegram, Matrix, web chat) through the one prompt layer, so a typed
    command offers the same plate choice the Discord completion picker
    does. Returns (question, choice labels ending with Later, part ids in
    label order). A choice is never an approval: the picked plate still
    gets its own bed-clear confirmation.
    """
    from .print_records import remaining_plate_choices

    parts = remaining_plate_choices(plan)
    if len(parts) < 2:
        return None
    shown = parts[:PLATE_CHOICE_MAX]
    labels: list[str] = []
    ids: list[str] = []
    for part in shown:
        # Escape before cutting and comparing: the escape can add characters,
        # so cutting first could push a label past the limit, and comparing a
        # raw label with escaped ones misses a duplicate, which would make
        # labels.index() map the second plate to the first plate's id.
        label = print_name.chat_safe(plate_choice_label(part))[:PLATE_LABEL_LIMIT]
        if label in labels or label == PLATE_LATER_LABEL:
            # The id suffix can itself collide with an earlier label (a plate
            # already titled "Plate (p2)"), so keep widening it until the label
            # is unique against every label already collected.
            # The id is plan data: escape it for chat, flatten line breaks and cap it so the
            # suffix always fits. The raw id stays in `ids` for selection.
            shown_id = print_name.chat_safe(" ".join(str(part["id"]).split()))[:24]
            base, suffix, count = label, f" ({shown_id})", 1
            while True:
                label = base[:PLATE_LABEL_LIMIT - len(suffix)] + suffix
                if label not in labels and label != PLATE_LATER_LABEL:
                    break
                count += 1
                suffix = f" ({shown_id} #{count})"
        labels.append(label)
        ids.append(str(part["id"]))
    title = print_name.chat_label(plan.get("title")) if plan.get("title") else "this project"
    more = (f" Showing {len(shown)} of {len(parts)}; name another with /print-next "
            f"{plan.get('plan_id')} <plate id>." if len(parts) > len(shown) else "")
    question = (f"{title}: {len(parts)} plates are left. Which plate is next?{more}\n"
                "Nothing starts until you confirm the bed is clear for the plate you pick.")
    return question, labels + [PLATE_LATER_LABEL], ids


PREPARING_MARK = "PREPARATION STILL RUNNING"
SUBMITTED_MARK = "START SUBMITTED; AWAITING CONFIRMATION"  # what model_job print-now really prints
START_MESSAGES = _config.state_file("PRINT_HANDY_START_MESSAGES", "print_handy_start_messages.json")
# Rows for a named printer (#2036): {printer_id: {remote: row}} under this key; unnamed rows
# (single-printer installs, files written before it) stay keyed by remote at the top.
START_MESSAGES_BY_PRINTER = "_by_printer"
START_MESSAGE_TTL_S = float(_config.cfg()["listener"]["start_claim_ttl_s"])


# The uniform outcome line print-now ends with: `START READBACK {json with phase}`. The mapped native route's
# older "MAPPED START READBACK {...}" contains the same marker, so one parser reads both.
OUTCOME_MARK = "START READBACK "
# Phases that mean the start was sent but the printer has not confirmed it.
UNRESOLVED_PHASES = frozenset({"awaiting_confirmation", "preparing_or_unresolved", "submitted_unconfirmed"})


def start_outcome(detail: str) -> dict[str, Any]:
    """The last `START READBACK {json}` object in print-now's output, or {} when there is none."""
    for line in reversed(str(detail or "").splitlines()):
        at = line.find(OUTCOME_MARK)
        if at < 0:
            continue
        try:
            value = json.loads(line[at + len(OUTCOME_MARK):])
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def start_note(detail: str) -> str:
    """What the printer could not be told before this start (adapter.prepare_start), or ''."""
    return str(start_outcome(detail).get("start_note") or "")


def with_start_note(message: str, detail: str) -> str:
    """A start post with the start's note, if it has one, on its own line."""
    note = start_note(detail)
    return f"{message}\n{note}" if note else message


def outcome_unreadable(detail: str) -> bool:
    """Whether the output carries a START READBACK fragment that does not parse (a cut-off or damaged line).

    The intake treats that as unresolved, never as started: the line existed, so a phase was reported.
    """
    for line in reversed(str(detail or "").splitlines()):
        if "READBACK" not in line:
            continue
        at = line.find("{")
        if at < 0:
            return True
        try:
            return not isinstance(json.loads(line[at:]), dict)
        except ValueError:
            return True
    return False


def start_unresolved(outcome: Mapping[str, Any]) -> bool:
    """Whether a parsed outcome says the start was sent but is not confirmed (awaiting_confirmation,
    preparing_or_unresolved). The phase decides; without one, an unknown/unconfirmed outcome does."""
    phase = str(outcome.get("phase") or "")
    if phase:
        return phase in UNRESOLVED_PHASES
    return outcome.get("outcome") in ("unknown", "unconfirmed")


def explicit_refusal(detail: str) -> bool:
    """Whether print-now's output ends with a `REFUSED:` line: the one end that means nothing was
    uploaded or started. Any other failure (a crash, a kill, a submission that may have reached the
    printer) is uncertain, never refused."""
    lines = str(detail or "").strip().splitlines()
    return bool(lines) and lines[-1].startswith("REFUSED:")


def still_preparing(detail: str) -> bool:
    """print-now accepted the start but native heating/leveling is still running.

    It kept its start claim, so the listener will not post a second "Print started" when
    print_stats reaches printing; it edits (or follows up on) the intake's one message.
    """
    text = str(detail or "")
    if PREPARING_MARK in text or SUBMITTED_MARK in text:
        return True
    outcome = start_outcome(text)
    return bool(outcome.get("started")) and outcome.get("outcome") != "printing"


def started_file(detail: str) -> str | None:
    """The Moonraker file name print-now reports in its START SUBMITTED / ACCEPTED JSON line."""
    for line in reversed(str(detail or "").splitlines()):
        start = line.find("{")
        if start < 0:
            continue
        try:
            value = json.loads(line[start:])
        except ValueError:
            continue
        name = value.get("file") if isinstance(value, dict) else None
        if name:
            return Path(str(name)).name
    return None


def _read_start_messages() -> dict[str, Any]:
    try:
        value = json.loads(START_MESSAGES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _timestamp(value: Any) -> float | None:
    """A recorded row's timestamp as a float, or None when it cannot be read as one (#404)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fresh_start_messages(rows: Mapping[str, Any], now: float) -> dict[str, Any]:
    kept = {}
    for k, v in rows.items():
        if not isinstance(v, dict) or k == START_MESSAGES_BY_PRINTER:
            continue
        ts = _timestamp(v.get("ts") or 0)
        if ts is not None and now - ts < START_MESSAGE_TTL_S:
            kept[k] = v
    return kept


def record_start_message(filename: str, message_id: str, now: float | None = None,
                         chat_id: str | None = None, thread_id: str | None = None,
                         printer_id: str | None = None, note: str = "") -> None:
    """Remember the one Discord start message so the listener can edit it after warmup.

    The destination it was posted to is recorded alongside the id (#P2-11):
    an intake may originate in any authorized channel or a Discord thread,
    and the warmup edit must go to that channel (a thread is its own
    channel), not the single configured announcement channel. A start for a
    named printer is kept under that printer (#2036): two printers can start
    the same remote name, and each listener edits its own printer's card.
    ``note`` (start_note) is kept because that edit rewrites the whole post.
    """
    now = time.time() if now is None else now
    row = {"message_id": str(message_id), "ts": now}
    if note:
        row["note"] = str(note)
    channel_id = str(thread_id or chat_id or "") or None
    if channel_id:
        row["channel_id"] = channel_id
    # Every printer's start card shares this file: the read, merge and write hold the
    # shared state-file lock so a concurrent start cannot drop another printer's card.
    with state_file.locked(START_MESSAGES):
        old = _read_start_messages()
        rows = _fresh_start_messages(old, now)
        named = old.get(START_MESSAGES_BY_PRINTER)
        named = {pid: kept for pid, by_name in (named.items() if isinstance(named, dict) else ())
                 if isinstance(by_name, dict) and (kept := _fresh_start_messages(by_name, now))}
        (named.setdefault(str(printer_id), {}) if printer_id else rows)[Path(str(filename)).name] = row
        if named:
            rows[START_MESSAGES_BY_PRINTER] = named
        state_file.write_atomic(START_MESSAGES, rows, indent=None)


def _start_message_key(rows: Mapping[str, Any], filename: str) -> str | None:
    name = str(filename or "")
    key = Path(name).name
    if key in rows:
        return key
    # Recorded under the uploaded name; the listener asks with the printer's path (3mf_print/X.gcode).
    from ..core.launch_state import same_remote
    return next((k for k in rows if k != START_MESSAGES_BY_PRINTER
                 and (same_remote(name, k) or same_remote(Path(name).name, k))), None)


def take_start_message_target(filename: str, now: float | None = None,
                              printer_id: str | None = None) -> tuple[str | None, str | None]:
    """The recorded start message id and its destination channel, consumed once.

    The channel is None for rows recorded before destinations were kept;
    callers fall back to the configured announcement channel then. The
    printer defaults to this process's (a listener's own, #2036): its own
    start first, then an unnamed one; with no printer, any recorded start.
    """
    from .. import instance
    now = time.time() if now is None else now
    pid = printer_id or instance.printer_id()
    with state_file.locked(START_MESSAGES):  # the same lock record_start_message holds
        rows = _read_start_messages()
        named = rows.get(START_MESSAGES_BY_PRINTER)
        named = named if isinstance(named, dict) else {}
        maps = ([named.get(str(pid))] if pid else []) + [rows]
        if not pid:
            maps += list(named.values())
        row = None
        for found in maps:
            key = _start_message_key(found, filename) if isinstance(found, dict) else None
            if key is not None:
                row = found.pop(key)
                break
        if START_MESSAGES_BY_PRINTER in rows:
            named = {k: v for k, v in named.items() if v}
            if named:
                rows[START_MESSAGES_BY_PRINTER] = named
            else:
                del rows[START_MESSAGES_BY_PRINTER]
        ts = _timestamp(row.get("ts") or 0) if isinstance(row, dict) else None
        if ts is None or not 0 <= now - ts < START_MESSAGE_TTL_S:
            return None, None
        state_file.write_atomic(START_MESSAGES, rows, indent=None)
    message_id = str(row.get("message_id") or "") or None
    channel_id = str(row.get("channel_id") or "") or None
    return message_id, channel_id


def _locate_start_row(rows: dict[str, Any], filename: str, pid: str | None):
    """(map holding the row, its key, the row) for this printer's start card, or Nones."""
    named = rows.get(START_MESSAGES_BY_PRINTER)
    named = named if isinstance(named, dict) else {}
    maps = ([named.get(str(pid))] if pid else []) + [rows]
    if not pid:
        maps += list(named.values())
    for found in maps:
        key = _start_message_key(found, filename) if isinstance(found, dict) else None
        if key is not None:
            return found, key, found[key]
    return None, None, None


def peek_start_message_target(filename: str, now: float | None = None,
                              printer_id: str | None = None):
    """The recorded start card's (message id, channel id, recorded ts), left in place.

    The non-consuming counterpart of take_start_message_target (#2082): a caller whose
    Discord edit can fail reads the card first and consumes it only once the edit landed,
    so a failed edit can be retried. The ts, with the id, identifies this exact launch's
    card; None, None, None when there is no fresh card.
    """
    from .. import instance
    now = time.time() if now is None else now
    pid = printer_id or instance.printer_id()
    with state_file.locked(START_MESSAGES):
        _map, _key, row = _locate_start_row(_read_start_messages(), filename, pid)
    ts = _timestamp(row.get("ts") or 0) if isinstance(row, dict) else None
    if ts is None or not 0 <= now - ts < START_MESSAGE_TTL_S:
        return None, None, None
    return (str(row.get("message_id") or "") or None, str(row.get("channel_id") or "") or None, ts)


def start_message_note(filename: str, printer_id: str | None = None) -> str:
    """The note recorded with this printer's start card, or ''. Read before the card is taken."""
    from .. import instance
    pid = printer_id or instance.printer_id()
    with state_file.locked(START_MESSAGES):
        _map, _key, row = _locate_start_row(_read_start_messages(), filename, pid)
    return str(row.get("note") or "") if isinstance(row, dict) else ""


def consume_start_message(filename: str, message_id: str, ts: float,
                          printer_id: str | None = None) -> bool:
    """Drop this printer's start card only if it is still the one (message id, ts) that was read.

    A newer launch of the same file records a new card under the same key; this then
    leaves it alone and returns False, so a late settle of an old start can never consume
    or release a newer one (#2082). The lock is held only for the file read and write,
    never across the Discord edit.
    """
    from .. import instance
    pid = printer_id or instance.printer_id()
    with state_file.locked(START_MESSAGES):
        rows = _read_start_messages()
        holder, key, row = _locate_start_row(rows, filename, pid)
        if not isinstance(row, dict) or str(row.get("message_id")) != str(message_id) \
                or _timestamp(row.get("ts") or 0) != ts:
            return False
        del holder[key]
        named = rows.get(START_MESSAGES_BY_PRINTER)
        if isinstance(named, dict):
            named = {k: v for k, v in named.items() if v}
            if named:
                rows[START_MESSAGES_BY_PRINTER] = named
            else:
                del rows[START_MESSAGES_BY_PRINTER]
        state_file.write_atomic(START_MESSAGES, rows, indent=None)
    return True


ABANDONED_RETRY_MAX = 5
ABANDONED_RETRY_BASE_S = 30.0
ABANDONED_RETRY_MAX_BACKOFF_S = 900.0


def _retry_attempts(row: Mapping[str, Any]) -> int:
    raw = row.get("abandoned_attempts")
    if isinstance(raw, bool):
        return 0
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def mark_start_message_abandoned(filename: str, message_id: str, ts: float,
                                 printer_id: str | None = None) -> bool:
    """Record on the card itself that its abandonment edit still has to land (#2082).

    The flag lives in the start-message store, so a listener restart after a refused edit
    still finds the card. It is set only if the card is still the one (message id, ts) that
    was read; a newer launch's card is never flagged, and a new launch drops the flag with
    the row it replaces.
    """
    from .. import instance
    pid = printer_id or instance.printer_id()
    with state_file.locked(START_MESSAGES):
        rows = _read_start_messages()
        _holder, _key, row = _locate_start_row(rows, filename, pid)
        if not isinstance(row, dict) or str(row.get("message_id")) != str(message_id) \
                or _timestamp(row.get("ts") or 0) != ts:
            return False
        if row.get("abandoned") is not True or "abandoned_attempts" not in row:
            row["abandoned"] = True
            row.setdefault("abandoned_attempts", 0)
            state_file.write_atomic(START_MESSAGES, rows, indent=None)
    return True


def record_abandoned_retry_failure(filename: str, message_id: str, ts: float,
                                   printer_id: str | None = None, now: float | None = None) -> str:
    """Record one failed retry attempt with exponential backoff, dropping after ABANDONED_RETRY_MAX."""
    from .. import instance
    now = time.time() if now is None else now
    pid = printer_id or instance.printer_id()
    with state_file.locked(START_MESSAGES):
        rows = _read_start_messages()
        holder, key, row = _locate_start_row(rows, filename, pid)
        if not isinstance(row, dict) or str(row.get("message_id")) != str(message_id) \
                or _timestamp(row.get("ts") or 0) != ts:
            return "missing"
        attempts = _retry_attempts(row) + 1
        if attempts >= ABANDONED_RETRY_MAX:
            del holder[key]
            named = rows.get(START_MESSAGES_BY_PRINTER)
            if isinstance(named, dict):
                named = {k: v for k, v in named.items() if v}
                if named:
                    rows[START_MESSAGES_BY_PRINTER] = named
                else:
                    del rows[START_MESSAGES_BY_PRINTER]
            state_file.write_atomic(START_MESSAGES, rows, indent=None)
            return "exhausted"
        delay = min(ABANDONED_RETRY_BASE_S * (2 ** (attempts - 1)), ABANDONED_RETRY_MAX_BACKOFF_S)
        row["abandoned_attempts"] = attempts
        row["next_retry_at"] = now + delay
        state_file.write_atomic(START_MESSAGES, rows, indent=None)
    return "backed_off"


def pending_abandoned_cards(printer_id: str, include_unscoped: bool = False,
                            now: float | None = None) -> list[tuple[str, str, str | None, float]]:
    """(filename, message id, channel id, ts) of this printer's fresh cards ready for retry.

    Read from the store, never from process memory, so a restart loses no retry. A sibling
    printer's cards are not returned; unscoped legacy cards belong to the default printer.
    """
    now = time.time() if now is None else now
    with state_file.locked(START_MESSAGES):
        rows = _read_start_messages()
    named = rows.get(START_MESSAGES_BY_PRINTER)
    named = named if isinstance(named, dict) else {}
    maps = [named.get(str(printer_id))] + ([rows] if include_unscoped else [])
    found = []
    for by_name in maps:
        for key, row in (by_name.items() if isinstance(by_name, dict) else ()):
            if key == START_MESSAGES_BY_PRINTER or not isinstance(row, dict) \
                    or row.get("abandoned") is not True:
                continue
            if _retry_attempts(row) >= ABANDONED_RETRY_MAX:
                continue
            next_retry = _timestamp(row.get("next_retry_at"))
            if next_retry is not None and now < next_retry:
                continue
            ts = _timestamp(row.get("ts") or 0)
            message_id = str(row.get("message_id") or "")
            if message_id and ts is not None and 0 <= now - ts < START_MESSAGE_TTL_S:
                found.append((key, message_id, str(row.get("channel_id") or "") or None, ts))
    return found


def take_start_message(filename: str, now: float | None = None) -> str | None:
    """The recorded start message id for this file, consumed so a replay cannot edit it twice."""
    message_id, _channel_id = take_start_message_target(filename, now=now)
    return message_id


def question_text(target: Mapping[str, Any]) -> str:
    copy = f" (copy {target['copy']} of {target['quantity']})" if target["quantity"] > 1 else ""
    where = f", {target['where']}" if target["where"] else ""
    # The printer the start runs on (#2037): with plates of one project on several printers, the
    # confirmation names the bed to clear.
    printer_id = _target_printer_id(target)
    on = f" on {print_name.chat_safe(_printer_name(printer_id))}" if printer_id else ""
    return (f"Next plate for {print_name.chat_label(target['title'])}: "
            f"{print_name.chat_safe(target['label'])}{copy}{where}{on}.\n"
            + (f"{target['temperatures']}.\n" if target.get("temperatures") else "") +
            "Starting uploads and prints immediately. Confirm the bed is clear.")


def _target_printer_id(target: Mapping[str, Any]) -> str | None:
    """The roster printer a start target's job belongs to, from its JOB.json (#335).

    print-now keys everything off the job record; the pre-start idle check
    must look at the same printer. A target without a readable job record
    names no printer and the check falls back to the configured one.
    """
    job_json = target.get("job_json") if isinstance(target, Mapping) else None
    if not job_json:
        return None
    try:
        job = json.loads(Path(str(job_json)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pid = job.get("printer_id") if isinstance(job, dict) else None
    return str(pid) if pid else None


def job_printer_id(job: Any) -> str | None:
    """The roster printer a job record belongs to right now: its own printer_id, else the default
    printer, or None when the roster names no default (print-now refuses that start itself)."""
    from ..jobs import store

    try:
        printer_id = store._job_printer_id(job if isinstance(job, dict) else None)
    except settings.SettingsError:
        return None
    return str(printer_id) if printer_id else None


def approved_printer_refusal(target: Mapping[str, Any]) -> str | None:
    """Why an approval no longer covers its printer, or None when it still does (#2230 P19).

    A target that names a ``printer_id`` was approved for that printer: the confirmation
    question named its bed. The start itself runs on whatever printer JOB.json names when
    print-now reads it, so a job moved to another printer after the question was asked
    would start on a bed nobody confirmed. print-now checks the same binding again on the
    job it launches (``--bed-clear-printer``), so a move after this read is refused too.
    A target without a printer_id (saved before this binding existed) is not bound.
    """
    if target.get("printer_id") is None:
        return None
    approved = target["printer_id"]
    if not isinstance(approved, str) or not approved.strip():
        return ("REFUSED: this start's approval names its printer in a form that cannot be read. "
                "Nothing uploaded or started. Ask for the start again.")
    if not target.get("job_json"):
        return None  # a loose G-code has no job to read here; print-now checks where it goes
    try:
        job = json.loads(Path(str(target["job_json"])).read_text(encoding="utf-8"))
        current = job_printer_id(job) if isinstance(job, dict) else None
    except (OSError, ValueError):
        current = None
    if current is None:
        return (f"REFUSED: this start was approved for {_printer_name(approved)}, but its job record can no "
                "longer be read, so the printer cannot be confirmed. Nothing uploaded or started. "
                "Ask for the start again.")
    if current != approved:
        return (f"REFUSED: this start was approved for {_printer_name(approved)}, but the job now belongs to "
                f"{_printer_name(current)}. Nothing uploaded or started. Ask for the start again, "
                "so the bed that is confirmed clear is the one that prints.")
    return None


APPROVAL_KEYS = ("gcode_sha256", "printer_id", "copy")


def approval_binding(target: Mapping[str, Any]) -> dict[str, Any]:
    """What a saved Start button approves: this exact G-code, on this printer, as this copy."""
    return {key: target[key] for key in APPROVAL_KEYS}


def resolve_approved(approval: Mapping[str, Any]) -> dict[str, Any]:
    """The plate a saved Start button was shown for, or NextPlateError when it is no longer that plate.

    The button may be pressed long after it was drawn. A plate sliced again, moved to
    another printer or already on its next copy needs a new confirmation; so does a
    button saved without its binding.
    """
    target = resolve_next(load_plan(approval["plan_id"]), part_id=approval["part_id"])
    if approval_binding(target) != {key: approval.get(key) for key in APPROVAL_KEYS}:
        raise NextPlateError(f"{target['label']} is not the exact file, printer and copy this button was shown "
                             f"for; use `/print-next {approval['plan_id']} {approval['part_id']}` to confirm it again")
    return target


def live_idle_check(printer_id: str | None = None) -> None:
    """Fresh read-only printer state query. Raises unless the printer is provably idle.

    With a printer_id (#335) the query is that roster printer's: its adapter,
    its state record, its Moonraker. Checking the configured printer instead
    would wave through — or block — a start on the wrong machine.
    """
    from print_handy import printers
    from print_handy.core import printer_state
    from ..launch.gates import _printer_phase

    if printer_id:
        from print_handy import settings
        entry = settings.by_id(printer_id)
        adapter = printers.get(entry["model"], settings.view_for(printer_id))
        state = printer_state.load(printer_id)
        ok, problems, facts = printer_state.check(state, printer_id=printer_id, adapter=adapter)
        if getattr(adapter, "transport", None) == "bambulab_lan" and not facts.get("lan_configured"):
            raise RuntimeError("Bambu LAN status is not configured ([bambu] lan_host and lan_serial plus the access code)")
        if not ok:
            raise RuntimeError("; ".join(problems) or "printer readiness problems")
        if getattr(adapter, "connection", None) == "moonraker":
            # printer_state.check proves hardware/spool readiness for a
            # Moonraker printer but never queries print_stats, so a paused or
            # errored printer would pass on readiness alone. Ask that
            # printer's Moonraker for its execution state, as the unrouted
            # path below does for the configured printer.
            phase, filename, busy = _printer_phase(state, native=adapter.has_native_screen)
            if phase not in ("standby", "complete", "cancelled") or busy == "Printing":
                raise RuntimeError(f"printer is not idle ({phase}, {filename}, {busy})")
        return

    transport = getattr(printers.current(), "transport", None)
    if transport in ("bambulab_lan", "octoprint"):
        # No Moonraker on these printers: _printer_phase would build a bare /printer/objects/query
        # path and fail with "unknown url type". printer_state.check already reads the adapter's own
        # live status and readiness problems (the signature bit, HMS errors, busy state); print-now
        # repeats every gate after this (#269).
        ok, problems, facts = printer_state.check(printer_state.load())
        if transport == "bambulab_lan" and not facts.get("lan_configured"):
            raise RuntimeError("Bambu LAN status is not configured ([bambu] lan_host and lan_serial plus the access code)")
        if not ok:
            raise RuntimeError("; ".join(problems) or "printer readiness problems")
        return
    state, filename, busy = _printer_phase(printer_state.load())
    if state not in ("standby", "complete", "cancelled") or busy == "Printing":
        raise RuntimeError(f"printer is not idle ({state}, {filename}, {busy})")


def claim_path(target: Mapping[str, Any], claims_dir: Path | None = None) -> Path:
    """One durable claim per plan, part, copy and exact artifact."""
    from .print_records import _safe_slug

    name = "--".join((_safe_slug(str(target["plan_id"]), "plan"), _safe_slug(str(target["part_id"]), "part"),
                      f"copy{int(target['copy'])}", str(target["gcode_sha256"])[:16]))
    return (claims_dir or CLAIMS_DIR) / f"{name}.json"


def _take_claim(path: Path, target: Mapping[str, Any]) -> str | None:
    """Atomically create the claim. Returns an error string if it already exists."""
    with state_file.locked(path, raise_on_timeout=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            try:
                when = json.loads(path.read_text(encoding="utf-8")).get("claimed_at", "earlier")
            except (OSError, json.JSONDecodeError):
                when = "earlier"
            return (f"REFUSED: this exact plate (copy {target['copy']}) was already started from a button at {when}. "
                    f"Nothing uploaded or started. If that start really failed, check the printer, then delete {path} to allow one new try.")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"claimed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "outcome": "pending",
                       **{k: target[k] for k in ("plan_id", "part_id", "copy", "gcode", "gcode_sha256")},
                       **({"claim_id": target["claim_id"]} if target.get("claim_id") else {})}, handle)
            handle.flush()
            os.fsync(handle.fileno())
    return None


def _settle_claim(path: Path, outcome: str, release: bool) -> None:
    with state_file.locked(path, raise_on_timeout=True):
        if release:
            path.unlink(missing_ok=True)
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        data["outcome"] = outcome
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)


async def _stop_and_reap(proc, communication=None) -> bool:
    """Stop the exact print-now child, escalate if needed, and reap it within bounded waits."""
    if proc.returncode is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            # The child exited between the returncode check and terminate(): nothing to stop.
            logging.getLogger(__name__).debug("print-now child already exited before terminate")
        except (PermissionError, OSError) as exc:
            logging.getLogger(__name__).warning("print-now child terminate failed: %r", exc)
        try:
            await asyncio.wait_for(proc.wait(), STOP_GRACE_S)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                # Exited after the grace timeout but before kill(): already stopped.
                logging.getLogger(__name__).debug("print-now child already exited before kill")
            except (PermissionError, OSError) as exc:
                logging.getLogger(__name__).warning("print-now child kill failed: %r", exc)
            try:
                await asyncio.wait_for(proc.wait(), STOP_REAP_TIMEOUT_S)
            except asyncio.TimeoutError:
                # Not reaped after SIGKILL; the caller sees reaped=False and reports it.
                logging.getLogger(__name__).warning(
                    "print-now child not reaped %.0fs after kill", STOP_REAP_TIMEOUT_S)
        except Exception:
            __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    reaped = proc.returncode is not None
    if communication is not None:
        if reaped and not communication.done():
            try:
                await asyncio.wait_for(asyncio.shield(communication), 5.0)
            except asyncio.TimeoutError:
                communication.cancel()
            except Exception:
                __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
        if communication.done():
            try:
                communication.result()
            except (asyncio.CancelledError, Exception):
                __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    return reaped


def _uncertain_stop_detail(reason: str, reaped: bool) -> str:
    stopped = ('The print-now process was stopped and reaped.' if reaped else
               'The print-now process could not be confirmed stopped.')
    return (f"UNCERTAIN: {reason} {stopped} The plate may already have uploaded or started. "
            "Check the printer before doing anything else. Not retrying.")


async def start(target: Mapping[str, Any], model_job: Path | None = None,
                timeout: float = START_TIMEOUT_S, idle_check: Callable[[], None] | None = None,
                claims_dir: Path | None = None) -> tuple[bool, str]:
    """Run print-now once for the exact artifact. Never retried, never replayed."""
    moved = approved_printer_refusal(target)
    if moved:
        return False, moved
    gcode = Path(target["gcode"])
    # The hash reads the whole file: off the event loop.
    if not gcode.is_file() or await asyncio.to_thread(_sha256, gcode) != target["gcode_sha256"]:
        return False, "REFUSED: the next plate's G-code changed after the prompt. Nothing uploaded or started."
    if idle_check is not None:
        check = idle_check
    else:
        target_printer = _target_printer_id(target)
        check = (lambda: live_idle_check(target_printer)) if target_printer else live_idle_check
    try:
        await asyncio.to_thread(check)
    except (ConnectionError, TimeoutError, URLError):
        return False, 'REFUSED: printer is offline/unreachable. Nothing uploaded or started.'
    except RuntimeError as exc:  # a readiness problem the check states in words
        return False, f"REFUSED: fresh printer check failed: {exc}. Nothing uploaded or started."
    except Exception as exc:  # fail closed on any other read error, named as Print Handy's own
        # A bare KeyError read "'moonraker_url'" and was posted as a printer warning (2026-12-17).
        return False, (f"REFUSED: fresh printer check failed: internal error ({type(exc).__name__}: {exc}). "
                       "Nothing uploaded or started.")
    claim = claim_path(target, claims_dir)
    refused = _take_claim(claim, target)
    if refused:
        return False, refused
    runner = [str(model_job)] if model_job else [sys.executable, "-m", MODEL_JOB_MODULE]
    # The operator's bed-clear confirmation for exactly this artifact (#1147): print-now refuses
    # without it, and the SHA binds it to the G-code verified just above.
    argv = [*runner, "print-now", str(gcode), "--bed-clear-sha256", str(target["gcode_sha256"])]
    if target.get("printer_id") is not None:
        argv += ["--bed-clear-printer", str(target["printer_id"])]
    if target.get("accept_spool_change"):
        argv.append("--accept-spool-change")
    if target.get("accept_material"):
        # The operator's Print as sliced answer, bound to this exact G-code (#1336).
        from ..core import material_accept
        argv += material_accept.argv(target["accept_material"], target["gcode_sha256"])
    if target.get("reprint"):
        argv.append("--reprint")
    if target.get("yolo"):
        argv.append("--yolo")
    # Who asked for this start (prepared_intake.with_starter): print-now writes it
    # onto JOB.json so the terminal post pings this print's starter. Without one,
    # print-now records no starter and the print pings nobody.
    starter = target.get("started_by")
    if isinstance(starter, dict) and str(starter.get("user_id") or ""):
        argv += ["--started-by", json.dumps(starter, sort_keys=True)]
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        cwd=str(settings.ROOT)))
    try:
        proc = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        # Shield spawn too: cancellation must not orphan a child whose handle was never returned.
        try:
            proc = await asyncio.shield(spawn)
        except OSError:
            _settle_claim(claim, "spawn_failed", release=True)
            return False, "REFUSED: print-now could not be spawned. Nothing uploaded or started."
        reaped = await _stop_and_reap(proc)
        _settle_claim(claim, "uncertain_cancelled", release=False)
        return False, _uncertain_stop_detail("Cancellation arrived while print-now was starting.", reaped)
    except OSError as exc:
        _settle_claim(claim, "spawn_failed", release=True)
        return False, f"REFUSED: could not run print-now: {exc}. Nothing uploaded or started."
    communication = asyncio.create_task(proc.communicate())
    try:
        out, _ = await asyncio.wait_for(asyncio.shield(communication), timeout)
    except asyncio.TimeoutError:
        reaped = await _stop_and_reap(proc, communication)
        _settle_claim(claim, "uncertain_timeout", release=False)
        return False, _uncertain_stop_detail("print-now timed out.", reaped)
    except asyncio.CancelledError:
        reaped = await _stop_and_reap(proc, communication)
        _settle_claim(claim, "uncertain_cancelled", release=False)
        return False, _uncertain_stop_detail("Stop was requested after print-now launched.", reaped)
    text = out.decode(errors="replace").strip()
    tail = "\n".join(text.splitlines()[-6:])[-1500:]
    ok = proc.returncode == 0
    # A clean pre-upload refusal releases the claim so a fixed problem can be retried with a new tap.
    safe_refusal = not ok and explicit_refusal(text)
    _settle_claim(claim, "started" if ok else ("refused" if safe_refusal else "failed_uncertain"),
                  release=bool(safe_refusal))
    return ok, tail or f"print-now exited {proc.returncode} with no output"


def find_scoped_plans(*, platform: str, requester_id: str, channel_id: str, printer_id: str, plans_dir: Path | None = None) -> list[dict[str, Any]]:
    """Find remaining plans whose persisted request scope exactly matches this caller."""
    from .print_records import PLANS_DIR
    directory = plans_dir or PLANS_DIR
    matches = []
    for path in directory.glob("*.json"):
        try:
            plan = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(plan, dict) or not remaining_parts(plan):
            continue
        scope = plan.get("request_scope")
        if not isinstance(scope, dict):
            continue
        expected = (platform, requester_id, channel_id, printer_id)
        actual = tuple(scope.get(field) for field in
                       ("platform", "requester_id", "channel_id", "printer_id"))
        if any(not isinstance(value, str) or not value.strip() for value in actual):
            continue
        if actual == expected and all(isinstance(value, str) and value.strip() for value in expected):
            matches.append(plan)
    return sorted(matches, key=lambda plan: str(plan.get("plan_id") or ""))
