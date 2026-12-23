"""Stop/pause alerts with Resume and Cancel buttons for #3d-printer.

The listener posts the alert (Discord REST, bot token) and records a short alert id.
The chat handlers receive the button click and calls ``handle_click``.
Every action re-reads the printer first and refuses when the state no longer matches.
"""
from __future__ import annotations

import json
import re
import secrets
import logging
import math
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from print_handy.bot import rest
from print_handy.core import print_name

from . import _config
from . import state_file

STATE = _config.state_file("PRINT_ALERT_STATE", "print_alert_buttons.json")
BASE = _config.moonraker_url()
PREFIX = "pbalert"
RETRY_PREFIX = "pbretry"
INSERTION_PREFIX = "pbinsert"
SPOOL_QUESTION_PREFIX = "pbspool"
BIND_CONFIRM_PREFIX = "pbbindconfirm"
NEW_SPOOL_PREFIX = "pbnewspool"
NEW_SPOOL_SELECT_PREFIX = "pbnewspoolselect"
PLATE_PREFIX = "pbplate"
CONFIRM_LABEL = "Confirm bed is clear & print"
RECOVER_LABEL = "Restart printer & end job"
MAINTENANCE_FOLLOW_UP = ("The stopped print is cleared. Check the filament path and consider a "
                         "maintenance quick check before the next print. To clean the nozzle or "
                         "free the part, use `/print-bed-down` (Prepare to clean: separate bed and "
                         "nozzle). It asks first and never homes or heats.")
TTL = 24 * 3600

logger = logging.getLogger(__name__)


class _StoreLock:
    """Serialize every read-modify-write of the alert store.

    The listener process records alerts and the gateway process claims
    them, both by load, modify, replace of one file: a thread lock alone
    lets one process save an older snapshot over the other's row (a lost
    alert, or a claimed row coming back for a second click). The shared
    state-file lock (#1585, ``state_file.locked``) covers processes and
    threads. If the lock cannot be had in ``wait_s`` the write proceeds
    unlocked, which is the behavior before this lock. ``STATE`` is read
    at entry time so tests that repoint the store get the lock beside
    the store they repointed.
    """

    wait_s, stale_s = 5.0, 30.0

    def __init__(self) -> None:
        self._stack: list = []

    def __enter__(self) -> "_StoreLock":
        cm = state_file.locked(STATE, lock_path=STATE.with_suffix(".lock"),
                               wait_s=self.wait_s, stale_s=self.stale_s)
        try:
            cm.__enter__()
        except OSError:
            logger.debug("alert store lock unavailable; writing without it", exc_info=True)
            return self
        self._stack.append(cm)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._stack:
            self._stack.pop().__exit__(*exc)


_LOCK = _StoreLock()

# The alert store gets its own small executor (#1584): the bot loop's
# default executor is sized to the CPU quota and shared with long printer
# waits (handle_click polls and recoveries) and other slow work, so a
# store claim queued behind those could itself miss Discord's 3 s
# interaction window. Store operations are short file reads/writes and
# run here; long printer waits run on the separate action executor, so
# neither can starve the other.
from concurrent.futures import ThreadPoolExecutor

_EXECUTORS: dict[str, ThreadPoolExecutor] = {}
_EXECUTOR_LOCK = threading.Lock()


def store_executor() -> ThreadPoolExecutor:
    """The alert store's own executor (short file operations only)."""
    with _EXECUTOR_LOCK:
        executor = _EXECUTORS.get("store")
        if executor is None:
            executor = _EXECUTORS["store"] = ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="ph-alert-store")
        return executor


def action_executor() -> ThreadPoolExecutor:
    """Executor for long alert actions (printer waits in handle_click)."""
    with _EXECUTOR_LOCK:
        executor = _EXECUTORS.get("action")
        if executor is None:
            executor = _EXECUTORS["action"] = ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="ph-alert-action")
        return executor


def _base_for(printer_id: str | None) -> str:
    """The Moonraker base URL for a roster printer (#335); the configured one when printer_id is None."""
    if not printer_id:
        return BASE
    from print_handy import settings
    return str(settings.view_for(printer_id)["services"]["moonraker_url"])


def _call(path: str, method: str = "GET", timeout: float = 10, printer_id: str | None = None) -> dict[str, Any]:
    from .. import moonraker
    return moonraker.moonraker_json(
        _config.require(_base_for(printer_id), "services.moonraker_url"),
        path, method=method, data=b"" if method == "POST" else None, timeout=timeout)


def shutdown_message(printer_id: str | None = None) -> str:
    """Printer firmware's own reason for the stop. Empty when it can't be read."""
    try:
        s = (_call("/printer/objects/query?webhooks=state_message", printer_id=printer_id).get("result") or {}).get("status") or {}
        return str((s.get("webhooks") or {}).get("state_message") or "")
    except Exception:
        return ""


def explain(state_message: str, printer_id: str | None = None) -> str:
    """Plain English cause. Unknown text is passed through, never guessed at.

    The firmware named is the roster printer's (``printer_id``), so a routed
    printer's stop is not attributed to the default printer's firmware (#2230).
    """
    from . import print_control as pc
    firmware = pc.firmware_name(printer_id)
    text = (state_message or "").strip()
    if not text:
        return f"{firmware} didn't say why. Check the printer screen."
    weight = re.search(r"Weight\s*(\d+(?:\.\d+)?)\s*g?\s*>\s*(?:max\s*)?(\d+(?:\.\d+)?)", text)
    if weight or re.search(r"nozzle hit|part detachment", text, re.I):
        z = re.search(r"\bZ\s*=\s*(-?\d+(?:\.\d+)?)", text)
        bits = []
        if weight:
            bits.append(f"the nozzle load cell read {float(weight.group(1)):g} g against a "
                        f"{float(weight.group(2)):g} g limit")
        if z:
            bits.append(f"at Z={float(z.group(1)):g} mm")
        detail = (" (" + ", ".join(bits) + ")") if bits else ""
        return ("Nozzle collision stop: the nozzle hit something" + detail + ". Usually a blob on the bed, "
                "a curled edge, or a part that came loose. Clear the bed and check the nozzle before anything else.")
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), text)
    return f"{firmware} says: {first}"


def _load() -> dict[str, Any]:
    return state_file.read_object(STATE)


def _save(data: dict[str, Any]) -> None:
    # A temp name of its own per write, with fsync: two processes share
    # this store. The shared helper writes indent=1 like this module
    # always has, plus its trailing newline.
    state_file.write_atomic(STATE, data, indent=1)


def _timestamp(value: Any) -> float | None:
    """A stored row's timestamp as a float, or None when it cannot be read as one (#404)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fresh(row: Any, now: float) -> bool:
    """True only for a mapping row whose timestamp reads as a number inside the TTL."""
    if not isinstance(row, dict):
        return False
    at = _timestamp(row.get("at", 0))
    return at is not None and now - at < TTL


def record(kind: str, filename: str, now: float | None = None, **extra: Any) -> str:
    """Remember one alert; returns its short id. Extra fields support inventory-only UI flows."""
    now = time.time() if now is None else now
    aid = secrets.token_hex(4)
    with _LOCK:
        loaded = _load()
        data = {k: v for k, v in loaded.items() if _fresh(v, now)}
        if isinstance(loaded.get(_MUTE_STORE), dict):
            data[_MUTE_STORE] = loaded[_MUTE_STORE]  # the per-print mute store is not an alert row
        data[aid] = {"kind": kind, "filename": filename, "at": now, **extra}
        _save(data)
    return aid


def peek(aid: str) -> dict[str, Any] | None:
    """Read an alert without claiming it, so a bad choice can be refused and the prompt stays usable."""
    alert = _load().get(aid)
    if _fresh(alert, time.time()):
        return alert
    return None


def open_insertion_slots(now: float | None = None) -> set[int]:
    """IFS slots whose insertion prompt is still unanswered and inside the TTL."""
    now = time.time() if now is None else now
    return {int(row["slot"]) for row in _load().values()
            if _fresh(row, now) and row.get("kind") in ("insertion", "insertion-select")
            and str(row.get("slot")).isdigit()}


def take(aid: str) -> dict[str, Any] | None:
    """Claim an alert once. A second click on the same alert gets None."""
    with _LOCK:
        data = _load()
        alert = data.pop(aid, None)
        _save(data)
    if _fresh(alert, time.time()):
        return alert
    return None


# ---------------------------------------------------------------------------
# Per-print visual-watchdog mute (#476)
#
# "Stop asking for this print" silences every watchdog post (suspicious-
# verdict alerts and dark-camera notices) for ONE print. The record lives in
# this module's shared state file, under a reserved key the alert pruning in
# record() must carry over untouched, so the listener process that checks
# the mute and the gateway process that records a button press see the same
# store. The mute keys to the print's identity (the listener's notification
# identity / the Bambu monitor's job key), never to the filename alone: the
# next print asks again even when it has the same filename. When a caller
# has no identity, the fallback key is filename + day, so an old same-named
# job can mute at most the rest of that day, never a later reprint.

_MUTE_STORE = "visual_muted"
_MUTE_KEEP_S = 7 * 24 * 3600


def _active_state_path() -> Path:
    """Sidecar file beside STATE tracking each printer's current print identity."""
    return STATE.with_name(f"{STATE.stem}.active.json")


def _active_key(printer_id: str | None) -> str:
    owner = _owner(printer_id)
    return str(owner or printer_id or "_default")


def note_active_print(identity: Any, printer_id: str | None = None,
                      now: float | None = None) -> None:
    """Record or clear the active print identity for ``printer_id``.

    Listeners record the print's per-instance identity at a fresh start
    and clear it (``None``) when the print ends. Pause alerts use this
    to reject a stale alert even if a later print of the same file hits
    the exact same ``print_duration`` or runs on a family with no duration.
    """
    now = time.time() if now is None else float(now)
    key = _active_key(printer_id)
    ident = str(identity or "").strip() or None
    path = _active_state_path()
    with _LOCK:
        loaded = state_file.read_object(path)
        # A record that still names a print never ages out: an active print can
        # stay paused longer than any expiry, and its alert must still be checked
        # against it. Only cleared records (print ended) are pruned by age.
        data = {
            k: v for k, v in loaded.items()
            if isinstance(v, dict) and (str(v.get("identity") or "").strip()
                                        or now - (_timestamp(v.get("at")) or 0) < _MUTE_KEEP_S)
        }
        data[key] = {"identity": ident, "at": now}
        state_file.write_atomic(path, data, indent=1)


def active_print_identity(printer_id: str | None = None) -> tuple[bool, str | None]:
    """Return ``(tracked, identity)`` for ``printer_id`` from the listener sidecar."""
    loaded = state_file.read_object(_active_state_path())
    row = loaded.get(_active_key(printer_id))
    if not isinstance(row, dict):
        return False, None
    ident = str(row.get("identity") or "").strip() or None
    if ident:
        return True, ident  # an active print's record stays valid for the whole print
    at = _timestamp(row.get("at"))
    if at is None or time.time() - at >= _MUTE_KEEP_S:
        return False, None
    return True, None


def _mute_key(filename: str, identity: Any = None, printer_id: str | None = None) -> str:
    identity = str(identity or "").strip()
    if identity:
        key = f"id:{identity}|{filename or ''}"
    else:
        key = f"file:{filename or ''}|day:{time.strftime('%Y-%m-%d')}"
    # Per printer (#2036): every printer's Moonraker numbers its own history,
    # so two printers can run one file under one job id, and a print with no
    # identity falls back to the file and day. A mute on one printer is that
    # printer's alone.
    return f"printer:{printer_id}|{key}" if printer_id else key


def _mute_printer(printer_id: str | None) -> str | None:
    """The printer a mute is for: given, else this process's (the default without one)."""
    try:
        return _owner(printer_id)
    except Exception:
        logging.getLogger(__name__).warning("could not name the printer for a watchdog mute", exc_info=True)
        return str(printer_id) if printer_id else None


def mute_visual(filename: str, identity: Any = None, now: float | None = None,
                printer_id: str | None = None) -> str:
    """Record the per-print watchdog mute for this printer; returns the store key used."""
    now = time.time() if now is None else now
    pid = _mute_printer(printer_id)
    key = _mute_key(filename, identity, pid)
    with _LOCK:
        data = _load()
        store = data.get(_MUTE_STORE)
        if not isinstance(store, dict):
            store = {}
        store = {k: v for k, v in store.items()
                 if isinstance(v, dict) and now - (_timestamp(v.get("at")) or 0) < _MUTE_KEEP_S}
        store[key] = {"filename": str(filename or ""), "identity": str(identity or ""),
                      "printer_id": pid or "", "at": now}
        data[_MUTE_STORE] = store
        _save(data)
    return key


def visual_muted(filename: str, identity: Any = None, printer_id: str | None = None) -> bool:
    """True when the operator muted watchdog posts for this print on this printer (#476, #2036).

    A mute recorded before mutes were per printer has no printer in its key
    and still counts, so a print muted across an upgrade stays muted.
    """
    store = _load().get(_MUTE_STORE)
    if not isinstance(store, dict):
        return False
    pid = _mute_printer(printer_id)
    return (bool(pid) and _mute_key(filename, identity, pid) in store) or _mute_key(filename, identity) in store


MUTE_LABEL = "Stop asking for this print"


def _mute_button(aid: str) -> dict[str, Any]:
    """The per-print watchdog mute (#476): silences camera posts for one print only."""
    return {"type": 2, "style": 2, "label": MUTE_LABEL, "custom_id": f"{PREFIX}:mute:{aid}"}


def components(aid: str, kind: str) -> list[dict[str, Any]]:
    from ..printers.flashforge_opencreator.alerts import choices
    offers = choices(kind)
    if offers:
        return [{"type": 1, "components": [
            {"type": 2, "style": 2, "label": label, "custom_id": f"{PREFIX}:{action}:{aid}"}
            for action, label in offers]}]
    if kind == "visual":
        return [{"type": 1, "components": [
            {"type": 2, "style": 2, "label": "Pause", "custom_id": f"{PREFIX}:pause:{aid}"},
            {"type": 2, "style": 3, "label": "It's fine", "custom_id": f"{PREFIX}:acknowledge:{aid}"},
            _mute_button(aid),
        ]}]
    if kind == "visual-dark":
        # The dark-camera notice (#476) carries no print-action buttons at
        # all — only the mute, so a dead camera cannot nag for a whole print.
        return [{"type": 1, "components": [_mute_button(aid)]}]
    if kind == "shutdown":
        # An emergency stop cannot be resumed, and Cancel refuses during a
        # controller shutdown (#838), so the only button is the one action the
        # handler performs: the /print-reboot clear, then cancel any loaded job.
        return [{"type": 1, "components": [
            {"type": 2, "style": 4, "label": RECOVER_LABEL, "custom_id": f"{PREFIX}:recover:{aid}"}]}]
    buttons = []
    if kind == "paused":
        buttons.append({"type": 2, "style": 3, "label": "Resume print", "custom_id": f"{PREFIX}:resume:{aid}"})
    buttons.append({"type": 2, "style": 4, "label": "Cancel print", "custom_id": f"{PREFIX}:cancel:{aid}"})
    return [{"type": 1, "components": buttons}]


def insertion_components(aid: str) -> list[dict[str, Any]]:
    """Three non-actuating choices for one idle IFS insertion prompt."""
    return [{"type": 1, "components": [
        {"type": 2, "style": 2, "label": "Same spool", "custom_id": f"{INSERTION_PREFIX}:same:{aid}"},
        {"type": 2, "style": 1, "label": "Existing spool", "custom_id": f"{INSERTION_PREFIX}:existing:{aid}"},
        {"type": 2, "style": 1, "label": "New spool", "custom_id": f"{INSERTION_PREFIX}:new:{aid}"},
    ]}]


def lane_claim_components(aid: str, claim: dict[str, Any]) -> list[dict[str, Any]]:
    """The claimed_elsewhere answers (#1886): keep the record (first), move the spool here, pick another.

    The insertion prompt's prefix and alert, with two more answers: keep
    rewrites the screen lane to Print Handy's recorded spool, move takes
    the spool the screen names out of its other slot. Pick another is the
    insertion prompt's own Existing spool step.
    """
    spool_id = claim.get("spool_id")
    recorded = claim.get("recorded_spool_id")
    buttons = []
    if recorded:
        buttons.append({"type": 2, "style": 1, "label": f"Keep spool #{recorded}",
                        "custom_id": f"{INSERTION_PREFIX}:keep:{aid}"})
    buttons.append({"type": 2, "style": 2, "label": f"Move spool #{spool_id} here",
                    "custom_id": f"{INSERTION_PREFIX}:move:{aid}"})
    buttons.append({"type": 2, "style": 2, "label": "Pick another",
                    "custom_id": f"{INSERTION_PREFIX}:existing:{aid}"})
    return [{"type": 1, "components": buttons}]


def _facts_button_label(facts: dict[str, Any] | None) -> str:
    """'Spool #16: Matte White PLA', cut to Discord's 80-character button label."""
    facts = facts or {}
    what = " ".join(part for part in (facts.get("name"), facts.get("material")) if part)
    label = f"Spool #{facts.get('spool_id')}" + (f": {what}" if what else "")
    return label if len(label) <= 80 else label[:79] + "\u2026"


def lane_conflict_components(aid: str, conflict: dict[str, Any]) -> list[dict[str, Any]]:
    """The slot question's answers (#2186): one button per candidate spool, then Skip.

    The recorded spool comes first (Print Handy's record wins until the
    operator says otherwise, #1816); the screen's spool opens the usual
    bind confirmation. Skip changes nothing.
    """
    return [{"type": 1, "components": [
        {"type": 2, "style": 1, "label": _facts_button_label(conflict.get("recorded")),
         "custom_id": f"{INSERTION_PREFIX}:record:{aid}"},
        {"type": 2, "style": 1, "label": _facts_button_label(conflict.get("lane")),
         "custom_id": f"{INSERTION_PREFIX}:screen:{aid}"},
        {"type": 2, "style": 2, "label": "Skip", "custom_id": f"{INSERTION_PREFIX}:skip:{aid}"},
    ]}]


def spool_question_components(aid: str, prior_spool_id: int | None = None,
                              cause: str | None = None) -> list[dict[str, Any]]:
    """Answers for a paused runout or swap question.

    Same/Existing/New are inventory-only. Cancel print is the one actuating
    choice: it ends the paused print through print_stop.cancel (the same
    path as the paused alert's Cancel button) and closes the question.
    """
    buttons = []
    if prior_spool_id is not None:
        # After a runout the old roll is empty: "same" means a fresh roll of it.
        buttons.append({"type": 2, "style": 2,
                        "label": "New roll, same filament" if cause == "runout" else "Same spool",
                        "custom_id": f"{SPOOL_QUESTION_PREFIX}:same:{aid}"})
        if cause == "runout":
            # The distinct same-spool recovery (#1063, incl. the jam
            # follow-up): the same physical spool stays in the slot while
            # the operator clears a stuck feed or jam — no new roll, no
            # depletion, weight record untouched. It must never blur with
            # the new-roll button above.
            buttons.append({"type": 2, "style": 2,
                            "label": "Same spool — fix feed or jam",
                            "custom_id": f"{SPOOL_QUESTION_PREFIX}:refeed:{aid}"})
    buttons.extend([
        {"type": 2, "style": 1, "label": "Existing spool",
         "custom_id": f"{SPOOL_QUESTION_PREFIX}:existing:{aid}"},
        {"type": 2, "style": 1, "label": "New spool",
         "custom_id": f"{SPOOL_QUESTION_PREFIX}:new:{aid}"},
        {"type": 2, "style": 4, "label": "Cancel print",
         "custom_id": f"{SPOOL_QUESTION_PREFIX}:cancel:{aid}"},
    ])
    return [{"type": 1, "components": buttons}]


def plate_picker_options(options: list[dict[str, str]]) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Map picker options to Discord-safe select values.

    Discord caps a select value at 100 characters. A part id longer than
    that must travel as a short opaque token mapped back to the full id
    (stored on the alert record), never truncated: a truncated id matches
    nothing in print_next.resolve_next's exact-id lookup, so the plate
    could never be started from the picker. Returns (options, mapping).
    """
    mapped, full = [], {}
    for index, option in enumerate(options[:25]):
        value = str(option["value"])
        if len(value) > 100:
            token = f"part-{index}"
            full[token] = value
            value = token
        mapped.append({"label": str(option["label"])[:100], "value": value})
    return mapped, full


def plate_part_id(alert: dict[str, Any] | None, selected: Any) -> str:
    """Resolve a returned picker value to the full part id it stands for."""
    selected = str(selected)
    mapping = (alert or {}).get("part_ids") or {}
    return str(mapping.get(selected, selected))


def plate_picker_components(aid: str, options: list[dict[str, str]]) -> list[dict[str, Any]]:
    """One select menu listing the remaining plates; choosing one only prepares a Confirm button."""
    mapped, _full = plate_picker_options(options)
    return [{"type": 1, "components": [
        {"type": 3, "custom_id": f"{PLATE_PREFIX}:pick:{aid}", "placeholder": "Choose the next plate",
         "min_values": 1, "max_values": 1,
         "options": mapped}]}]


def parse_plate_custom_id(custom_id: str) -> tuple[str, str] | None:
    """Return ('pick' | 'go' | 'spool' | 'drop' | 'material', alert id) for plate controls, or None."""
    parts = str(custom_id or "").split(":")
    if (len(parts) == 3 and parts[0] == PLATE_PREFIX
            and parts[1] in ("pick", "go", "spool", "drop", "material") and parts[2]):
        return parts[1], parts[2]
    return None


def post_plate_picker(token: str, channel_id: str, content: str, plan_id: str,
                      options: list[dict[str, str]]) -> bool:
    """Post the remaining-plate picker. False means the caller should fall back to a plain-text line."""
    if not token or not channel_id or not plan_id or not options:
        return False
    _mapped, part_ids = plate_picker_options(options)
    aid = record("plate-picker", "", plan_id=plan_id, part_ids=part_ids)
    body = json.dumps({"content": content[:1990], "components": plate_picker_components(aid, options),
                       "allowed_mentions": {"parse": []}}).encode()
    req = urllib.request.Request(f"{rest.API}/channels/{channel_id}/messages", data=body,
                                 method="POST", headers={"Authorization": f"Bot {token}",
                                                         "Content-Type": "application/json",
                                                         "User-Agent": rest.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:
        take(aid)
        return False


def post_plate_confirm(token: str, channel_id: str, content: str, plan_id: str, part_id: str) -> bool:
    """Post the empty-bed offer with the existing next-plate confirm button.

    The go button is the same control the plate picker uses, so confirm runs
    print_next.start. Drop leaves the queue alone. This function only posts.
    """
    if not token or not channel_id or not plan_id or not part_id:
        return False
    from . import print_next
    from .next_plate_offer import confirm_components
    # What the button approves is fixed now, not when it is pressed.
    target = print_next.resolve_next(print_next.load_plan(plan_id), part_id=str(part_id))
    aid = record("plate-confirm", "", plan_id=plan_id, part_id=str(part_id), **print_next.approval_binding(target))
    body = json.dumps({
        "content": content[:1990],
        "components": confirm_components(aid, confirm_label=print_next.START_LABEL,
                                         cancel_label=print_next.CANCEL_LABEL),
        "allowed_mentions": {"parse": []}}).encode()
    req = urllib.request.Request(f"{rest.API}/channels/{channel_id}/messages", data=body,
                                 method="POST", headers={"Authorization": f"Bot {token}",
                                                         "Content-Type": "application/json",
                                                         "User-Agent": rest.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:
        take(aid)
        return False


def post_spool_question(token: str, channel_id: str, content: str, context: dict[str, Any],
                        message_id: str | None = None) -> str | None:
    """Post or edit one paused-spool question. Returns its Discord message id."""
    if not token or not channel_id:
        return None
    aid = record("spool-question", "", context=dict(context or {}), message_id=message_id or "")
    body = json.dumps({"content": content[:1990],
                       "components": spool_question_components(aid, context.get("prior_spool_id"),
                                                                 context.get("cause")),
                       "allowed_mentions": {"parse": []}}).encode()
    url = f"{rest.API}/channels/{channel_id}/messages"
    method = "POST"
    if message_id:
        url += f"/{message_id}"
        method = "PATCH"
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"Authorization": f"Bot {token}",
                                          "Content-Type": "application/json",
                                          "User-Agent": rest.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read() or b"{}")
            return str(data.get("id") or message_id or "") or None
    except Exception:
        take(aid)
        return None


PERMANENT_EDIT_STATUSES = frozenset((400, 403, 404))
_EDIT_STATUS = threading.local()


def clear_edit_status() -> None:
    """Clear the thread-local HTTP status recorded by :func:`edit_message`."""
    _EDIT_STATUS.status = None


def last_edit_status() -> int | None:
    """HTTP status from the most recent :func:`edit_message` call on this thread, or None."""
    return getattr(_EDIT_STATUS, "status", None)


def edit_message(token: str, channel_id: str, message_id: str, content: str,
                 components: list | None = None) -> bool:
    """Replace the text of one bot message in place. False on any failure.

    ``components`` is omitted from the payload unless given: an explicit
    list replaces the message's buttons ([] strips them), while the
    default leaves them untouched, as every pre-existing caller relies on.
    """
    clear_edit_status()
    if not (token and channel_id and message_id):
        return False
    payload = {"content": content[:1990], "allowed_mentions": {"parse": []}}
    if components is not None:
        payload["components"] = components
    req = urllib.request.Request(
        f"{rest.API}/channels/{channel_id}/messages/{message_id}",
        data=json.dumps(payload).encode(),
        method="PATCH", headers={"Authorization": f"Bot {token}", "Content-Type": "application/json",
                                 "User-Agent": rest.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            _EDIT_STATUS.status = resp.status
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        _EDIT_STATUS.status = exc.code
        return False
    except Exception:
        _EDIT_STATUS.status = None
        return False


def latest_alert_message(kind: str, filename: str, printer_id: str | None = None) -> tuple[str, str] | None:
    """(channel_id, message_id) of the newest Discord alert of ``kind`` for this job, or None.

    ``printer_id`` limits the search to that printer's alerts, as ``retire_alerts``
    scopes (#2036): two printers can run the same file, and one printer's runout
    rewrite must not edit the other's alert. None searches every printer.
    """
    with _LOCK:
        data = _load()
    best = None
    for row in data.values():
        if not isinstance(row, dict) or row.get("kind") != kind or row.get("filename") != filename:
            continue
        if not _retired_for(row, printer_id):
            continue
        if not (row.get("message_id") and row.get("channel_id")):
            continue
        if best is None or float(row.get("at") or 0) >= float(best.get("at") or 0):
            best = row
    return (str(best["channel_id"]), str(best["message_id"])) if best else None


def rearm_alert(token: str, channel_id: str, message_id: str, content: str, kind: str,
                filename: str, printer_id: str | None = None,
                identity: Any = None, print_duration: Any = None) -> bool:
    """Rewrite an existing alert message in place with fresh buttons. False on any failure.

    The message's old buttons may already be spent (a press claims its
    alert), so a new alert row is recorded for the same message and its
    buttons replace the old ones. A failed edit forgets the new row.
    """
    extra = alert_fields(printer_id=printer_id, identity=identity, print_duration=print_duration)
    extra.update(message_id=str(message_id), channel_id=str(channel_id))
    aid = record(kind, filename, **extra)
    if edit_message(token, channel_id, message_id, content, components(aid, kind)):
        return True
    take(aid)
    return False


def post_insertion_confirmation(token: str, channel_id: str, content: str, slot: int,
                                lane_claim: dict[str, Any] | None = None,
                                lane_conflict: dict[str, Any] | None = None) -> bool:
    """Post an answer-only IFS insertion UI. It has no printer or inventory side effect.

    ``lane_claim`` (#1886) is the claimed_elsewhere notice's facts
    (``spool_id``, ``other_slot``, ``recorded_spool_id``): the alert keeps
    them and the post carries :func:`lane_claim_components` instead.
    ``lane_conflict`` (#2186) is an open slot question from
    ``spool_sync.open_lane_conflicts``; the post carries
    :func:`lane_conflict_components`.
    """
    if not token or not channel_id or slot not in (1, 2, 3, 4):
        return False
    if lane_conflict:
        aid = record("insertion", "", slot=slot, lane_conflict=dict(lane_conflict))
        components = lane_conflict_components(aid, lane_conflict)
    elif lane_claim:
        aid = record("insertion", "", slot=slot, lane_claim=dict(lane_claim))
        components = lane_claim_components(aid, lane_claim)
    else:
        aid = record("insertion", "", slot=slot)
        components = insertion_components(aid)
    body = json.dumps({"content": content[:1990], "components": components,
                       "allowed_mentions": {"parse": []}}).encode()
    req = urllib.request.Request(f"{rest.API}/channels/{channel_id}/messages", data=body,
                                 method="POST", headers={"Authorization": f"Bot {token}",
                                                         "Content-Type": "application/json",
                                                         "User-Agent": rest.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:
        take(aid)
        return False


def new_spool_components(aid: str) -> list[dict[str, Any]]:
    """Load / shelf / dismiss for one spool created outside Print Handy (#483).

    Every choice is inventory-only at this step: Load opens the slot choice,
    the other two simply close the prompt (the watcher already recorded the
    spool as known when it prompted, so no answer is ever asked twice).
    """
    return [{"type": 1, "components": [
        {"type": 2, "style": 1, "label": "Load into a slot", "custom_id": f"{NEW_SPOOL_PREFIX}:load:{aid}"},
        {"type": 2, "style": 2, "label": "Leave on the shelf", "custom_id": f"{NEW_SPOOL_PREFIX}:shelf:{aid}"},
        {"type": 2, "style": 2, "label": "Dismiss", "custom_id": f"{NEW_SPOOL_PREFIX}:dismiss:{aid}"},
    ]}]


def post_new_spool(token: str, channel_id: str, content: str, spool_id: int, label: str) -> bool:
    """Post the one-time new-spool prompt (#483). False means the caller should fall back to plain text."""
    if not token or not channel_id or not spool_id:
        return False
    aid = record("spoolman-new", "", spool_id=int(spool_id), label=str(label))
    body = json.dumps({"content": content[:1990], "components": new_spool_components(aid),
                       "allowed_mentions": {"parse": []}}).encode()
    req = urllib.request.Request(f"{rest.API}/channels/{channel_id}/messages", data=body,
                                 method="POST", headers={"Authorization": f"Bot {token}",
                                                         "Content-Type": "application/json",
                                                         "User-Agent": rest.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:
        take(aid)
        return False


def new_spool_slot_options(state: dict[str, Any] | None) -> list[dict[str, str]]:
    """Select options for the new-spool load step: every slot, with what it holds now."""
    slots = (state or {}).get("filament_slots") or {}
    options = []
    for slot in (1, 2, 3, 4):
        rec = slots.get(str(slot)) or {}
        sid = rec.get("spoolman_id")
        if not sid:
            detail = "empty"
        elif rec.get("color") and rec.get("material"):
            # A fully recorded slot names its spool in the one picker shape.
            from .discord_print_summary import spool_picker_label
            detail = spool_picker_label(rec.get("color"), rec.get("material"), sid,
                                        rec.get("remaining_grams"))
        else:
            detail = f"#{sid} {rec.get('name') or ''}".strip()
        options.append({"label": f"Slot {slot}", "value": str(slot),
                        "description": f"Now holds {detail}"[:100]})
    return options


def insertion_select_options(spools: list[dict[str, Any]], mapped: dict[str, Any] | None = None,
                             excluded_ids: set[int] | None = None) -> list[dict[str, str]]:
    """Discord select options, closest material/color to the old slot record first."""
    mapped = mapped or {}
    excluded_ids = excluded_ids or set()
    material = str(mapped.get("material") or "").casefold()
    color = str(mapped.get("color") or "").casefold()

    def score(spool):
        filament = spool.get("filament") or {}
        candidate_material = str(filament.get("material") or "").casefold()
        candidate_color = str(filament.get("name") or "").casefold()
        return (candidate_material != material, candidate_color != color, int(spool.get("id") or 0))

    options = []
    for spool in sorted((s for s in spools if isinstance(s, dict) and not s.get("archived")
                         and int(s.get("id") or 0) not in excluded_ids), key=score)[:25]:
        filament = spool.get("filament") or {}
        from .discord_print_summary import spool_picker_label
        label = spool_picker_label(filament.get("name"), filament.get("material"),
                                   spool.get("id"), spool.get("remaining_weight"), filament=filament)
        options.append({"label": label[:100], "value": str(spool.get("id")),
                        "description": "Select this shelf spool"})
    return options


def bind_confirm_components(aid: str) -> list[dict[str, Any]]:
    """Confirm / cancel for one picker-chosen bind (#792 part 2).

    A spool picker selection never binds by itself: it lands here, on a
    message that names the exact spool (the picker label: color, material,
    number, remaining) and the displaced spool's fate, and only this
    Confirm press writes anything.
    """
    return [{"type": 1, "components": [
        {"type": 2, "style": 3, "label": "Confirm bind", "custom_id": f"{BIND_CONFIRM_PREFIX}:confirm:{aid}"},
        {"type": 2, "style": 2, "label": "Cancel", "custom_id": f"{BIND_CONFIRM_PREFIX}:cancel:{aid}"},
    ]}]


def parse_bind_confirm_custom_id(custom_id: str) -> tuple[str, str] | None:
    """Return ('confirm' | 'cancel', alert id) for bind-confirmation controls, or None."""
    parts = str(custom_id or "").split(":")
    if len(parts) == 3 and parts[0] == BIND_CONFIRM_PREFIX and parts[1] in ("confirm", "cancel") and parts[2]:
        return parts[1], parts[2]
    return None


# ---------------------------------------------------------------------------
# Conversational new-spool intake walkthrough (#512)
#
# "New spool" on an insertion prompt (or a paused spool question) used to
# open one five-field text modal. The walkthrough replaces it with one
# button/select step at a time — material, brand (only when the operator
# turned spool.prompt_brand on), colour/finish, starting weight, the
# replaced spool's disposition, and one confirmation — so it works on
# mobile, where modals are at their worst. The state for one walkthrough
# rides on the alert record (kind "intake"); this layer stays data-only so
# the whole step machine is covered without a gateway. Single free-text
# values (an "Other" material/colour, a custom weight, a typed brand) are
# the only pieces the click layer still collects with a one-field modal.
# When any extraction route is available (the label's barcode/QR code,
# a vision endpoint, or local OCR), the first step also offers a photo of
# the spool label (#514): the click layer waits for the photo message,
# spool_label extracts a spec, and the values land here as a pre-filled
# state that still ends at the same confirmation — nothing is created
# from a photo without it.

INTAKE_PREFIX = "pbintake"
INTAKE_SELECT_PREFIX = "pbintakeselect"
# Append only: custom_ids carry the index, so reordering would remap buttons on live prompts.
INTAKE_MATERIALS = ("PLA", "Silk PLA", "PLA+", "PETG", "TPU", "ABS", "Matte PLA", "PCTG", "ASA")
INTAKE_WEIGHTS = (1000, 500, 250)
INTAKE_COMMON_COLORS = ("Black", "White", "Matte White", "Grey", "Red", "Blue", "Green",
                        "Orange", "Yellow", "Pink", "Purple", "Natural")
INTAKE_OTHER = "__other__"
# Every walkthrough field carried from one step to the next (both the button
# and the dropdown handlers rebuild state from this list).
INTAKE_STATE_KEYS = ("origin", "slot", "context", "step", "predicted_id", "prompt_brand", "types",
                     "brand", "material", "color", "grams", "old_spool_id", "old_remaining",
                     "disposition", "photo_offered", "from_photo", "photo_route", "nozzle_temp",
                     "bed_temp", "hex", "color_confirmed", "primary", "new_field", "new_value")
INTAKE_SKIP = "__skip__"

_MATERIAL_ACTIONS = {f"mat_{i}": label for i, label in enumerate(INTAKE_MATERIALS)}
_WEIGHT_ACTIONS = {f"w_{grams}": grams for grams in INTAKE_WEIGHTS}
_DISPOSITION_ACTIONS = {"disp_shelf": "shelf", "disp_archive": "archive",
                        "disp_depleted": "depleted", "disp_delete": "delete"}
INTAKE_ACTIONS = frozenset(
    [*_MATERIAL_ACTIONS, "mat_other", *_WEIGHT_ACTIONS, "w_custom",
     *_DISPOSITION_ACTIONS, "brand_type", "brand_skip", "photo", "edit",
     "color_ok", "color_fix", "new_ok", "new_fix", "confirm", "cancel"])


def parse_intake_custom_id(custom_id: str) -> tuple[str, str] | None:
    """Return the walkthrough action and alert id, or None for unrelated controls."""
    parts = str(custom_id or "").split(":")
    if len(parts) == 3 and parts[0] == INTAKE_PREFIX and parts[1] in INTAKE_ACTIONS and parts[2]:
        return parts[1], parts[2]
    return None


def intake_clean_typed(field: str, value: str, state: dict[str, Any]) -> str | None:
    """A typed walkthrough answer in its canonical spelling (core.spool_canon).

    Material must be one on the menu ("pla plus" -> "PLA+"); anything else is
    refused so a typo never becomes a Spoolman filament type. Brand and color are
    tidied ("sunlu" -> "SUNLU", "black pla" -> "Black"); a placeholder brand
    ("unknown", "generic") becomes no brand.
    """
    from ..core import spool_canon
    if field == "material":
        canon = spool_canon.canonical_material(value)
        if canon is None:
            raise ValueError(f"I do not know the material {value!r}. Use one of: {', '.join(spool_canon.MATERIALS)}.")
        return canon
    if field == "brand":
        return spool_canon.canonical_brand(value)
    if field == "color":
        color = spool_canon.canonical_color(value, state.get("material"), state.get("brand"))
        if not re.search(r"[A-Za-z]", color):
            raise ValueError("A color or finish name is required (e.g. Black, Matte White).")
        return color
    return value


def intake_material_for_action(action: str) -> str | None:
    return _MATERIAL_ACTIONS.get(action)


def intake_weight_for_action(action: str) -> int | None:
    return _WEIGHT_ACTIONS.get(action)


def intake_disposition_for_action(action: str) -> str | None:
    return _DISPOSITION_ACTIONS.get(action)


def intake_preview_text(slot: Any) -> str:
    """The walkthrough's first-step text: never a spool number (#1063).

    The number used to be predicted (max id + 1) and shown from the first
    step so the operator could label the roll early (#512 §2) — but a
    prediction is not the spool's number: if another spool was created in
    between, the roll got labeled with the wrong number. The actual
    number exists only once Spoolman assigns it at creation, and the
    completion message announces it immediately, before any load step.
    """
    return (f"Preparing a new spool for Slot {slot}. Nothing is created until you confirm "
            "at the end — its number is assigned on creation, and I will announce the "
            "actual number right away so you can label the roll.")


def intake_color(state: dict[str, Any]) -> tuple[str | None, str | None]:
    """The color code the walkthrough will record: (hex, source).

    A picked swatch (or label read) wins; otherwise the color name is read
    against the named-color table. (None, None) means nothing could be
    worked out and the swatch step must ask.
    """
    from ..core import filament_color
    picked = filament_color.normalize_hex(state.get("hex"))
    if picked:
        return picked, "picked"
    derived = filament_color.derive_hex(state.get("color"), state.get("material"))
    return (derived, "name") if derived else (None, None)


def _needs_swatch(state: dict[str, Any]) -> bool:
    return bool(str(state.get("color") or "").strip()) and intake_color(state)[0] is None


def _needs_colorcheck(state: dict[str, Any]) -> bool:
    """True when the color as parsed needs a confirm-or-correct step (#792 part 2).

    A color that parses to multiple colors or carries unrecognized
    fragment words (filament_color.color_sanity) is not minted on the
    strength of a picker tap or a label read: the walkthrough names what
    was understood and the operator confirms it as labeled or types it
    again. Once confirmed (``color_confirmed``), it is never asked twice.
    """
    if state.get("color_confirmed"):
        return False
    color = str(state.get("color") or "").strip()
    if not color:
        return False
    from ..core import filament_color
    return filament_color.color_sanity(color, state.get("material")) is not None


def intake_next_step(state: dict[str, Any]) -> str:
    """The step after the next one, unless the color code is still unknown.

    When a color name cannot be read (a typed "Galaxy"), the walkthrough
    asks once with swatch buttons — never for a hex — before going on, so a
    new spool always records a color code. A color whose parse is
    suspicious (color_sanity) earns the confirm-or-correct step first.
    """
    following = _intake_following_step(state)
    if following in ("weight", "disposition", "confirm") and _needs_colorcheck(state):
        return "colorcheck"
    if following in ("weight", "disposition", "confirm") and _needs_swatch(state):
        return "swatch"
    return following


def _intake_following_step(state: dict[str, Any]) -> str:
    """The step after the one ``state['step']`` names as just completed.

    Brand is asked only when the walkthrough was started with
    prompt_brand on (#512 intake refinement); the disposition step exists
    only for an insertion into an occupied slot (a paused spool question
    keeps its own runout/shelf semantics in the answer path).
    """
    step = state.get("step")
    if step == "start":
        return "material"
    if step in ("material", "subtype"):
        return "brand" if state.get("prompt_brand") else "color"
    if step == "brand":
        return "color"
    if step == "color":
        return "weight"
    if step in ("swatch", "colorcheck"):
        if state.get("grams") is None:
            return "weight"
        if state.get("origin") == "insertion" and state.get("old_spool_id"):
            return "disposition" if not state.get("disposition") else "confirm"
        return "confirm"
    if step == "weight":
        if state.get("origin") == "insertion" and state.get("old_spool_id"):
            return "disposition"
        return "confirm"
    if step == "disposition":
        return "confirm"
    return "confirm"


def _intake_spec_line(state: dict[str, Any]) -> str:
    head = " ".join(x for x in (str(state.get("brand") or "").strip(),
                                str(state.get("material") or "").strip()) if x)
    color = str(state.get("color") or "").strip()
    hx, _ = intake_color(state)
    if color and hx:
        color = f"{color} (#{hx})"
    return ", ".join(x for x in (head, color) if x)


def intake_step_text(state: dict[str, Any]) -> str:
    """The message for the walkthrough step ``state['step']`` is about to ask."""
    step = state.get("step")
    slot = state.get("slot")
    if step == "material":
        return (intake_preview_text(slot)
                + "\n\n**Material** — pick the type (PLA, PETG, ...). PLA asks which kind next.")
    if step == "subtype":
        return f"**Which {state.get('primary')}?** — plain, plus, silk or matte. Changeovers treat PLA and PLA+ alike."
    if step == "newcheck":
        what = {"brand": "brand", "color": "color"}.get(str(state.get("new_field")), "value")
        return (f"**New {what}** — “{state.get('new_value')}” is not in the list. Adding it creates a new "
                f"{what} in Spoolman. Add it exactly as shown, or type it again? Nothing is created yet.")
    if step == "brand":
        return "**Brand** — pick a known brand, type one, or skip. The spool works the same either way."
    if step == "color":
        return f"**Color / finish** — {state.get('material')}: pick one, or Other to type it exactly as labeled."
    if step == "colorcheck":
        from ..core import filament_color
        sanity = filament_color.color_sanity_text(state.get("color"), state.get("material")) or ""
        return (f"**Check that color** — {sanity} If that is exactly what the label says, "
                "confirm it; otherwise type the color again. Nothing is created yet.")
    if step == "swatch":
        return (f"**Color code** — I could not tell the color of “{state.get('color')}” from its name. "
                "Pick the closest color; it sets the preview color and the printer screen swatch, "
                "not how the spool prints.")
    if step == "weight":
        return "**Starting weight** — how many grams is a full spool? Pick one, or Custom to type it."
    if step == "disposition":
        old = state.get("old_spool_id")
        grams = state.get("old_remaining")
        left = f" ({grams:g} g left)" if isinstance(grams, (int, float)) else ""
        recommend = ("\nIt has nothing left, so **Archive as depleted** is the recommended choice."
                     if isinstance(grams, (int, float)) and grams <= 0 else "")
        return (f"Slot {slot} still holds Spool #{old}{left}. What should happen to it "
                f"when the new spool goes in?{recommend}")
    if step == "confirm":
        # Never a number here (#1063): the spool does not exist yet, so
        # its number cannot be named — a stale predicted id in an old
        # prompt's state is ignored on purpose. The completion message
        # announces the actual number the moment creation assigns it.
        fate = {"shelf": f" Spool #{state.get('old_spool_id')} goes back on the shelf.",
                "archive": f" Spool #{state.get('old_spool_id')} will be archived.",
                "depleted": f" Spool #{state.get('old_spool_id')} will be archived as depleted (0 g left).",
                "delete": f" Spool #{state.get('old_spool_id')} will be DELETED from Spoolman."}.get(
                    state.get("disposition") or "", "")
        text = (f"Create a new spool — {_intake_spec_line(state)}, {state.get('grams'):g} g — "
                f"and load it into Slot {slot}?{fate}")
        if state.get("from_photo"):
            source = {"code": "the label's barcode/QR code",
                      "vision": "the label photo, read by the vision endpoint",
                      "ocr": "the label photo, read by local OCR"}.get(
                          state.get("photo_route"), "the label photo")
            text += (f"\nRead from {source} — check every value before you confirm; "
                     "Edit details walks the normal steps instead.")
        temps = []
        if state.get("nozzle_temp") is not None:
            temps.append(f"nozzle {state['nozzle_temp']:g}°C")
        if state.get("bed_temp") is not None:
            temps.append(f"bed {state['bed_temp']:g}°C")
        if temps:
            text += (f"\nLabel print temps ({', '.join(temps)}) will be saved on the filament, "
                     f"so prints use them.")
        return text
    return "New spool"


def intake_primary_options() -> list[dict[str, str]]:
    """The material step's dropdown: primary types only (PLA, PETG, ...).

    A primary with subtypes (PLA -> PLA+, Silk PLA, Matte PLA) is narrowed
    on the next step; Other opens a typed answer that must still name a
    known material.
    """
    from ..core import spool_canon
    options = []
    for primary, subtypes in spool_canon.MATERIAL_TREE.items():
        label = spool_canon.PRIMARY_LABELS.get(primary, primary)
        hint = ", ".join(subtypes[1:])
        options.append({"label": label, "value": primary,
                        **({"description": f"then pick: plain {primary}, {hint}"} if hint else {})})
    options.append({"label": "Other (type it)…", "value": INTAKE_OTHER})
    return options


def intake_subtype_options(primary: Any) -> list[dict[str, str]]:
    from ..core import spool_canon
    return [{"label": s if s != primary else f"{s} (plain)", "value": s}
            for s in spool_canon.material_subtypes(primary)]


def intake_material_components(aid: str, photo: bool = False) -> list[dict[str, Any]]:
    # Material is a dropdown now (primary type first, subtype next). The old
    # mat_N buttons are no longer rendered, but _MATERIAL_ACTIONS still
    # answers them so a prompt posted before this change keeps working.
    rows = _select_components(aid, "Choose the material type", intake_primary_options())
    last = []
    if photo:
        # The photo alternative (#514) rides the first step, and only when
        # the caller knows a vision endpoint is available — with no endpoint
        # the button is never rendered and the walkthrough is unchanged.
        last.append({"type": 2, "style": 1, "label": "Use a photo of the label",
                     "custom_id": f"{INTAKE_PREFIX}:photo:{aid}"})
    last.append({"type": 2, "style": 2, "label": "Cancel", "custom_id": f"{INTAKE_PREFIX}:cancel:{aid}"})
    return rows + [{"type": 1, "components": last}]


def intake_weight_components(aid: str) -> list[dict[str, Any]]:
    return [{"type": 1, "components": [
        *[{"type": 2, "style": 1, "label": f"{grams} g", "custom_id": f"{INTAKE_PREFIX}:w_{grams}:{aid}"}
          for grams in INTAKE_WEIGHTS],
        {"type": 2, "style": 2, "label": "Custom…", "custom_id": f"{INTAKE_PREFIX}:w_custom:{aid}"},
        {"type": 2, "style": 2, "label": "Cancel", "custom_id": f"{INTAKE_PREFIX}:cancel:{aid}"}]}]


def intake_disposition_components(aid: str, old_remaining: Any = None) -> list[dict[str, Any]]:
    """The replaced spool's fate (#512 §3). At 0 g the depleted choice leads
    and says so; Delete is offered but never first and never the default."""
    depleted = {"type": 2, "style": 1, "label": "Archive as depleted",
                "custom_id": f"{INTAKE_PREFIX}:disp_depleted:{aid}"}
    if isinstance(old_remaining, (int, float)) and old_remaining <= 0:
        depleted = {**depleted, "label": "Archive as depleted (recommended)"}
        order = [depleted,
                 {"type": 2, "style": 2, "label": "Move to shelf", "custom_id": f"{INTAKE_PREFIX}:disp_shelf:{aid}"},
                 {"type": 2, "style": 2, "label": "Archive", "custom_id": f"{INTAKE_PREFIX}:disp_archive:{aid}"}]
    else:
        order = [{"type": 2, "style": 1, "label": "Move to shelf", "custom_id": f"{INTAKE_PREFIX}:disp_shelf:{aid}"},
                 {"type": 2, "style": 2, "label": "Archive", "custom_id": f"{INTAKE_PREFIX}:disp_archive:{aid}"},
                 depleted]
    order.append({"type": 2, "style": 4, "label": "Delete", "custom_id": f"{INTAKE_PREFIX}:disp_delete:{aid}"})
    order.append({"type": 2, "style": 2, "label": "Cancel", "custom_id": f"{INTAKE_PREFIX}:cancel:{aid}"})
    return [{"type": 1, "components": order}]


def intake_confirm_components(aid: str, editable: bool = False) -> list[dict[str, Any]]:
    buttons = [{"type": 2, "style": 3, "label": "Create & load", "custom_id": f"{INTAKE_PREFIX}:confirm:{aid}"}]
    if editable:
        # A photo pre-fill (#514) can be walked back through the normal
        # steps instead of confirmed as read.
        buttons.append({"type": 2, "style": 2, "label": "Edit details",
                        "custom_id": f"{INTAKE_PREFIX}:edit:{aid}"})
    buttons.append({"type": 2, "style": 2, "label": "Cancel", "custom_id": f"{INTAKE_PREFIX}:cancel:{aid}"})
    return [{"type": 1, "components": buttons}]


def intake_brand_components(aid: str) -> list[dict[str, Any]]:
    """Brand step when no brand is known yet: type one, or skip it."""
    return [{"type": 1, "components": [
        {"type": 2, "style": 1, "label": "Type the brand…", "custom_id": f"{INTAKE_PREFIX}:brand_type:{aid}"},
        {"type": 2, "style": 2, "label": "Skip brand", "custom_id": f"{INTAKE_PREFIX}:brand_skip:{aid}"},
        {"type": 2, "style": 2, "label": "Cancel", "custom_id": f"{INTAKE_PREFIX}:cancel:{aid}"}]}]


def _select_components(aid: str, placeholder: str, options: list[dict[str, str]]) -> list[dict[str, Any]]:
    return [{"type": 1, "components": [
        {"type": 3, "custom_id": f"{INTAKE_SELECT_PREFIX}:{aid}", "placeholder": placeholder,
         "min_values": 1, "max_values": 1,
         "options": [{"label": o["label"][:100], "value": o["value"][:100],
                      **({"description": o["description"][:100]} if o.get("description") else {})}
                     for o in options[:25]]}]}]


def intake_typed_is_new(field: str, value: Any, state: dict[str, Any]) -> bool:
    """True when a typed brand or color is not one the pickers offered.

    A value the picker already lists is taken as typed; anything else gets
    an explicit "add this new one?" step before it can reach Spoolman.
    """
    text = str(value or "").strip().casefold()
    if not text or field not in ("brand", "color"):
        return False
    if field == "brand":
        offered = [o["value"] for o in intake_brand_options(state.get("types"), state.get("material"))]
    else:
        offered = [o["value"] for o in intake_color_options(state.get("types"), state.get("material"))]
    return text not in {str(o).casefold() for o in offered}


def intake_brand_options(types: list[dict[str, Any]] | None, material: Any) -> list[dict[str, str]]:
    """Known brands for this material first, then every known brand, then skip/type."""
    material = str(material or "").casefold()
    first, rest = [], []
    from ..core import spool_canon
    for entry in types or []:
        brand = str(entry.get("brand") or "").strip()
        if not spool_canon.canonical_brand(brand):  # "Unknown" / "Generic" are not brands to offer
            continue
        if any(brand.casefold() == b.casefold() for b in first + rest):
            continue
        bucket = first if str(entry.get("material") or "").casefold() == material else rest
        if brand not in bucket:
            bucket.append(brand)
    options = [{"label": b, "value": b} for b in (first + rest)[:22]]
    options.append({"label": "Type a brand…", "value": INTAKE_OTHER})
    options.append({"label": "No brand / skip", "value": INTAKE_SKIP})
    return options


def _color_label(color: str, material: str) -> str:
    """'color · material' for display, unless the color already names the material.

    Every option in the color picker carries the same shape (#792 part 2):
    known colors and common colors alike, so picking compares like with
    like instead of mixing bare colors with color + material labels.
    """
    if not material or material.casefold() in color.casefold():
        return color
    return f"{color} · {material}"


def intake_color_options(types: list[dict[str, Any]] | None, material: Any) -> list[dict[str, str]]:
    """Colors already known for this material first, then common colors, then Other."""
    material_text = str(material or "").strip()
    material = material_text.casefold()
    known = []
    shown_material = {}
    for entry in types or []:
        if str(entry.get("material") or "").casefold() != material:
            continue
        color = str(entry.get("color") or "").strip()
        if color and color not in known:
            known.append(color)
            shown_material[color] = str(entry.get("material") or "").strip()
    # The material is only a display hint; the value stays the exact color string so
    # spool_sync matches the existing filament type instead of creating "Black PLA".
    options = [{"label": _color_label(c, shown_material.get(c, "")), "value": c} for c in known[:15]]
    for color in INTAKE_COMMON_COLORS:
        if len(options) >= 23:
            break
        if color not in known:
            options.append({"label": _color_label(color, material_text), "value": color})
    options.append({"label": "Other (type it exactly)…", "value": INTAKE_OTHER})
    return options


def intake_step_components(aid: str, state: dict[str, Any]) -> list[dict[str, Any]]:
    """The controls for the walkthrough step ``state['step']`` is about to ask."""
    step = state.get("step")
    if step == "material":
        return intake_material_components(aid, photo=bool(state.get("photo_offered")))
    if step == "subtype":
        return _select_components(aid, f"Which {state.get('primary')}?",
                                  intake_subtype_options(state.get("primary")))
    if step == "newcheck":
        value = str(state.get("new_value") or "")
        return [{"type": 1, "components": [
            {"type": 2, "style": 3, "label": f"Yes, add “{value}”"[:80],
             "custom_id": f"{INTAKE_PREFIX}:new_ok:{aid}"},
            {"type": 2, "style": 1, "label": "Type it again", "custom_id": f"{INTAKE_PREFIX}:new_fix:{aid}"},
            {"type": 2, "style": 2, "label": "Cancel", "custom_id": f"{INTAKE_PREFIX}:cancel:{aid}"}]}]
    if step == "brand":
        options = intake_brand_options(state.get("types"), state.get("material"))
        if len(options) > 2:  # at least one real brand is known
            return _select_components(aid, "Choose the brand", options)
        return intake_brand_components(aid)
    if step == "color":
        return _select_components(aid, "Choose the color / finish",
                                  intake_color_options(state.get("types"), state.get("material")))
    if step == "colorcheck":
        return [{"type": 1, "components": [
            {"type": 2, "style": 3, "label": "That is exactly as labeled",
             "custom_id": f"{INTAKE_PREFIX}:color_ok:{aid}"},
            {"type": 2, "style": 1, "label": "Type the color again",
             "custom_id": f"{INTAKE_PREFIX}:color_fix:{aid}"},
            {"type": 2, "style": 2, "label": "Cancel", "custom_id": f"{INTAKE_PREFIX}:cancel:{aid}"}]}]
    if step == "swatch":
        from ..core.filament_color import SWATCHES
        return _select_components(aid, "Choose the closest color",
                                  [{"label": f"{label} (#{hx})", "value": hx} for label, hx in SWATCHES])
    if step == "weight":
        return intake_weight_components(aid)
    if step == "disposition":
        return intake_disposition_components(aid, state.get("old_remaining"))
    return intake_confirm_components(aid, editable=bool(state.get("from_photo")))


def bind_insertion_existing(slot: int, spool_id: int, spool_sync,
                            expected_prior_spool_id: int | None = None) -> str:
    """Reuse the one slot-binding path; insertion UI never issues a printer command.

    ``expected_prior_spool_id`` is the displaced spool the bind confirmation
    named (#792): bind_slot re-checks the slot's current mapping against it
    before writing, so a confirmation left open across a rebind cannot move
    a spool it never named onto the shelf (#515's guard).
    """
    result = spool_sync.bind_slot(slot, spool_id, note="Bound from Discord IFS insertion",
                                  push_screen_update=False,
                                  expected_prior_spool_id=expected_prior_spool_id)
    record = result["record"]
    grams = f", {record['remaining_grams']:g} g left" if record.get("remaining_grams") is not None else ""
    return f"Slot {slot} → spool #{spool_id} ({record['name']}{grams}). Inventory updated; printer untouched."


def keep_lane_claim(slot: int, claim: dict[str, Any], spool_sync) -> str:
    """Keep Print Handy's recorded spool for the slot and relink the screen lane to it (#1886)."""
    out = spool_sync.relink_slot_lane(slot, expected_spool_id=claim.get("recorded_spool_id"),
                                      client=spool_sync.spoolman, mr=spool_sync.moonraker)
    return spool_sync.relink_text(out)


def _conflict_printer(conflict: dict[str, Any], spool_sync) -> dict[str, Any]:
    """The printer the slot question was asked for: its id and its own Moonraker."""
    pid = conflict.get("printer_id")
    return {"printer_id": pid, "mr": spool_sync.moonraker_for(pid) if pid else spool_sync.moonraker}


def _conflict_gone(slot: int) -> str:
    return (f"That slot {slot} question was already answered, or the slot changed since it was "
            "asked. Nothing changed. Run `/spool sync` to see what the slot holds now.")


def lane_conflict_refusal(slot: int, conflict: dict[str, Any], spool_sync) -> str | None:
    """Why an answer to the slot question must not write now, or None (#2186).

    Two checks, both before any write: the stored question is still the
    open one for the slot, and the printer's live lane still names the
    question's screen spool (the screen can change after the post).
    """
    where = _conflict_printer(conflict, spool_sync)
    if not spool_sync.lane_conflict_current(where["printer_id"], slot, conflict):
        return _conflict_gone(slot)
    return spool_sync.recheck_lane_conflict(where["printer_id"], slot, conflict,
                                            mr=where["mr"], client=spool_sync.spoolman)


def keep_lane_conflict(slot: int, conflict: dict[str, Any], spool_sync) -> str:
    """The recorded spool is loaded (#2186): relink the screen lane to it, close the question."""
    where = _conflict_printer(conflict, spool_sync)
    pid = where["printer_id"]
    refusal = lane_conflict_refusal(slot, conflict, spool_sync)
    if refusal is not None:
        return refusal
    out = spool_sync.relink_slot_lane(slot, expected_spool_id=conflict.get("recorded_spool_id"),
                                      client=spool_sync.spoolman, **where)
    if out["status"] in ("verified", "repaired", "unsupported", "changed"):
        spool_sync.settle_lane_conflict(pid, slot)
        return spool_sync.relink_text(out) + " The slot question is closed."
    return spool_sync.relink_text(out) + " The slot question stays open."


def bind_lane_conflict(slot: int, spool_id: int, conflict: dict[str, Any], spool_sync) -> str:
    """The screen's spool is loaded (#2186): bind it to the slot everywhere, after the confirmation.

    bind_slot re-checks that the slot still records the spool the question
    named, rewrites the record, the Spoolman claim, the lane and the screen,
    shelves the recorded spool, and closes the question. The live lane is
    read again first: a stale confirmation never binds a spool the screen
    no longer names.
    """
    where = _conflict_printer(conflict, spool_sync)
    refusal = lane_conflict_refusal(slot, conflict, spool_sync)
    if refusal is not None:
        return refusal
    result = spool_sync.bind_slot(slot, int(spool_id), note="Bound from the slot question",
                                  expected_prior_spool_id=conflict.get("recorded_spool_id"),
                                  client=spool_sync.spoolman, **where)
    return spool_sync.bind_text(result) + " The slot question is closed."


def skip_lane_conflict(slot: int, conflict: dict[str, Any], spool_sync) -> str:
    """Skip (#2186): neither side changes; the question stays open and is not posted again."""
    if not spool_sync.skip_lane_conflict(conflict.get("printer_id"), slot, conflict):
        return _conflict_gone(slot)
    return (f"Skipped. Nothing changed for slot {slot}: the record keeps spool "
            f"#{conflict.get('recorded_spool_id')} and the screen lane keeps spool "
            f"#{conflict.get('lane_spool_id')}. `/spool sync` will not relink the lane until "
            f"the slot is answered; it asks again, or use `/spool change {slot} <spool#>`.")


def move_lane_claim(slot: int, claim: dict[str, Any], spool_sync) -> str:
    """Move the spool the screen names into this slot, out of the slot Print Handy has it in (#1886)."""
    expected = {"expected_prior_spool_id": claim.get("recorded_spool_id")}
    if claim.get("target_empty") and claim.get("recorded_spool_id") is None:
        expected["expect_empty"] = True
    result = spool_sync.move_spool(int(claim["other_slot"]), int(slot), int(claim["spool_id"]),
                                   **expected)
    return spool_sync.move_text(result)


def create_and_bind_insertion(slot: int, values: dict[str, Any], spool_sync,
                              prior_disposition: str = "shelf",
                              expected_prior_spool_id: int | None = None) -> str:
    """Create the operator-described spool and bind it in one inventory-only step.

    ``prior_disposition`` is the replaced spool's fate the operator picked in
    the walkthrough (#512 §3); it defaults to the shelf, which is what the
    pre-walkthrough flow silently did. The result names the fate so a silent
    shelf move can never happen again. ``expected_prior_spool_id`` is the
    replaced spool the walkthrough's confirmation named; bind_slot re-checks
    it before writing, so the disposition can only land on that spool (#515).
    """
    spec = spool_sync.parse_new(", ".join(str(values.get(key) or "").strip() for key in ("brand", "material", "color", "grams")))
    spec["lot"] = str(values.get("lot") or "").strip() or None
    # The color code is always recorded: a picked swatch wins,
    # else create_spool derives it from the color name.
    if values.get("hex"):
        spec["hex"] = values["hex"]
    # Label temperatures read from a spool photo (#514) ride along so
    # create_spool records them on a new filament; absent values stay absent.
    for key in ("nozzle_temp", "bed_temp"):
        if values.get(key) is not None:
            spec[key] = values[key]
    if expected_prior_spool_id is not None:
        # Re-check the confirmed mapping BEFORE creating anything (P2-204):
        # bind_slot's own guard runs after creation, so a slot rebound while
        # the confirmation was open would otherwise leave an unaccounted
        # duplicate spool behind when the bind aborted.
        prior_now = ((spool_sync.load_state().get("filament_slots") or {})
                     .get(str(slot)) or {}).get("spoolman_id")
        if int(prior_now or 0) != int(expected_prior_spool_id):
            actual = f"spool #{prior_now}" if prior_now else "no spool"
            raise spool_sync.SpoolError(
                f"slot {slot} no longer holds spool #{expected_prior_spool_id} "
                f"(it now holds {actual}), so that confirmation is stale. "
                "Nothing was created or changed — answer the prompt again.")
    made = spool_sync.create_spool(spec)
    try:
        result = spool_sync.bind_slot(slot, int(made["spool_id"]), note="Created and bound from Discord IFS insertion",
                                      push_screen_update=False, prior_disposition=prior_disposition,
                                      expected_prior_spool_id=expected_prior_spool_id)
    except Exception as exc:
        # The spool exists now; never report a bare failure (P2-204) — name
        # it and where it lives, so the operator loads it instead of
        # retrying into a duplicate.
        raise spool_sync.SpoolError(
            f"spool #{made['spool_id']} was created and is on the shelf, but loading it "
            f"into slot {slot} failed: {exc} The slot was not changed; load spool "
            f"#{made['spool_id']} from the shelf rather than creating another.") from exc
    record = result["record"]
    prior = result.get("prior_spool_id")
    moved = ""
    if prior and int(prior) != int(made["spool_id"]):
        # What happened, not what was asked: a Delete the screen lane blocks
        # becomes an archive and says so (#1885).
        happened = result.get("prior_disposition") or prior_disposition
        moved = {"archive": f" Spool #{prior} was archived.",
                 "depleted": f" Spool #{prior} was archived as depleted (0 g left).",
                 "delete": f" Spool #{prior} was deleted from Spoolman.",
                 }.get(happened, f" Spool #{prior} went back on the shelf.")
        if result.get("prior_disposition_note"):
            moved = f" {result['prior_disposition_note']}"
    return (f"Created spool #{made['spool_id']}; slot {slot} → #{made['spool_id']} "
            f"({record['name']}).{moved} Inventory updated; printer untouched.")


def _owner(printer_id: str | None = None) -> str:
    """The roster id an alert being created belongs to: given, else this process's printer.

    A per-printer listener or monitor process knows its instance printer; a listener with no
    instance is the default printer's. Recording it on every printer alert lets handle_click
    act on the printer that raised the alert, never on whichever is the default. A roster
    that cannot be read raises: an alert is never recorded without its printer.
    """
    if printer_id:
        return str(printer_id)
    from print_handy import listeners
    instance = listeners.instance_printer_id()
    if instance:
        return str(instance)
    from print_handy import settings
    return settings.default_printer_id()


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def alert_fields(connection: str | None = None, printer_id: str | None = None,
                 identity: Any = None, print_duration: Any = None) -> dict[str, Any]:
    """The routing fields an alert record carries, as the button posts record them.

    The family connection (#460), the owning printer (``_owner``), the
    per-print identity (#476), and the snapshot ``print_duration``. Web
    chat (bot/web_feed.py) records its own alert from these, so its
    buttons route a press exactly as a chat button on the same alert does.
    """
    extra: dict[str, Any] = {}
    if connection:
        extra["connection"] = str(connection)
    owner = _owner(printer_id)
    if owner:
        extra["printer_id"] = owner
    if identity:
        extra["identity"] = str(identity)
    duration = _finite_number(print_duration)
    if duration is not None:
        extra["print_duration"] = duration
    return extra


ALERT_PRINTER_UNKNOWN = ("This alert was recorded before alerts named their printer, so I can't tell "
                         "which printer it came from. Nothing sent. Use the printer's own screen or the Web UI.")
ALERT_PRINTER_REMOVED = ("This alert came from printer {printer_id!r}, which is no longer configured. "
                         "Nothing sent. Use the printer's own screen.")


def _alert_printer(alert: dict[str, Any]) -> tuple[str | None, str | None]:
    """(printer_id for the control calls, refusal text) for a button press.

    The alert's recorded printer; None (the configured printer) when that is the
    default printer, so the default keeps its call shape. An alert row with no
    printer_id belongs to the one configured printer. With more than one printer
    that row is refused: it does not say which machine it came from. An alert
    from a printer since removed from the roster is refused by name (#2036).
    """
    pid = alert.get("printer_id") or None
    try:
        from print_handy import settings
        roster = settings.printers()
        default = settings.default_printer_id()
    except Exception:
        logging.getLogger(__name__).warning(
            "could not read the printer roster for an alert button", exc_info=True)
        if not pid:
            return None, ALERT_PRINTER_UNKNOWN
        return str(pid), None
    if not pid:
        if len(roster) > 1:
            return None, ALERT_PRINTER_UNKNOWN
        return None, None
    if pid not in {entry["id"] for entry in roster}:
        # The control call would only fail with a generic chat reply that
        # never says which printer is missing.
        return None, ALERT_PRINTER_REMOVED.format(printer_id=str(pid))
    return (None if pid == default else str(pid)), None


def post_with_buttons(token: str, channel_id: str, content: str, kind: str, filename: str,
                      connection: str | None = None, printer_id: str | None = None,
                      identity: Any = None, mention_user_id: str | None = None,
                      print_duration: Any = None) -> bool:
    """Post the alert with buttons. False means the caller should fall back to plain text.

    ``mention_user_id`` is the one user this alert may ping (the print's
    starter, decided by the starter pings classifier — starter_pings —
    from the post kind and the job, #1095); every other mention in the
    text stays inert.

    A family pause alert (#460) names its connection (and roster printer
    id) so handle_click routes the press to that family's own control;
    Moonraker alerts pass neither and their records are unchanged. A
    visual alert's per-print identity (#476) rides along when given, so
    a re-posted alert's mute button still mutes the same print.
    """
    if not token or not channel_id:
        return False
    extra = alert_fields(connection=connection, printer_id=printer_id,
                         identity=identity, print_duration=print_duration)
    aid = record(kind, filename, **extra)
    content, allowed = rest.starter_mention(content, mention_user_id)
    body = json.dumps({"content": content[:1990], "components": components(aid, kind),
                       "allowed_mentions": allowed}).encode()
    req = urllib.request.Request(f"{rest.API}/channels/{channel_id}/messages", data=body,
                                 method="POST", headers={"Authorization": f"Bot {token}",
                                                         "Content-Type": "application/json",
                                                         "User-Agent": rest.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            ok = 200 <= resp.status < 300
            if ok:
                try:
                    mid = json.loads(resp.read() or b"{}").get("id")
                    if mid:
                        with _LOCK:
                            data = _load()
                            if aid in data:
                                data[aid].update(message_id=str(mid), channel_id=str(channel_id))
                                _save(data)
                except Exception:
                    logging.getLogger(__name__).debug(
                        "could not record the posted alert's message id", exc_info=True)
            return ok
    except Exception:
        take(aid)
        return False


def telegram_keyboard(aid: str, kind: str) -> list[list[dict[str, str]]]:
    """The alert's buttons as a Telegram inline keyboard (#1291).

    Derived from the Discord ``components`` so both platforms offer the
    same actions under the same ``pbalert:<action>:<aid>`` ids; a press
    parses with the same ``parse_custom_id`` and runs the same
    ``handle_click``. The longest id is well inside Telegram's 64-byte
    callback limit.
    """
    return [[{"text": button["label"], "callback_data": button["custom_id"]}
             for button in row["components"]] for row in components(aid, kind)]


def post_telegram_with_buttons(token: str, chat_id: str, content: str, kind: str, filename: str,
                               connection: str | None = None, printer_id: str | None = None,
                               identity: Any = None, print_duration: Any = None) -> bool:
    """Post the alert to a Telegram chat with its buttons as an inline keyboard (#1291).

    The Telegram mirror of ``post_with_buttons``: the same recorded alert
    and the same actions; the press comes back through the Telegram
    adapter's callback polling. The Telegram message/chat ids are stored
    under their own keys — ``retire_alerts`` edits Discord messages by
    ``message_id``/``channel_id`` and must never see Telegram ids there.
    False means the caller should fall back to plain text.
    """
    if not token or not chat_id:
        return False
    extra = alert_fields(connection=connection, printer_id=printer_id,
                         identity=identity, print_duration=print_duration)
    aid = record(kind, filename, **extra)
    from print_handy.bot import telegram_rest
    ok, detail = telegram_rest.send(token, str(chat_id), content,
                                    reply_markup={"inline_keyboard": telegram_keyboard(aid, kind)})
    if not ok:
        take(aid)
        return False
    with _LOCK:
        data = _load()
        if aid in data:
            data[aid].update(telegram_message_id=str(detail), telegram_chat_id=str(chat_id))
            _save(data)
    return True


# ---------------------------------------------------------------------------
# Matrix reaction buttons (#1291 item 15)
#
# Matrix has no inline keyboards; its button equivalent is an m.reaction
# annotation on the alert message. One reaction key per alert action,
# derived from the same ``components`` table Discord and Telegram use, so
# every platform offers the same actions for an alert kind. Clients vary
# in whether they send the U+FE0F variation selector, so lookups strip it.

MATRIX_REACTION_KEYS = {
    "resume": "▶️",
    "cancel": "⏹️",
    "pause": "⏸️",
    "acknowledge": "✅",
    "mute": "🔇",
    "recover": "🔄",
    "ocload": "📥", "ocswitch0": "0️⃣", "ocswitch1": "1️⃣",
    "ocswitch2": "2️⃣", "ocswitch3": "3️⃣", "ocresume": "⏩", "ocdiscard": "🗑️",
}


def _reaction_key(key: Any) -> str:
    return str(key or "").replace("\ufe0f", "").strip()


_MATRIX_REACTION_ACTIONS = {_reaction_key(key): action for action, key in MATRIX_REACTION_KEYS.items()}


def matrix_reaction_choices(kind: str) -> list[tuple[str, str, str]]:
    """(reaction key, action, label) for one alert kind, from the Discord components table."""
    choices = []
    for row in components("matrix", kind):
        for button in row["components"]:
            action = str(button["custom_id"]).split(":")[1]
            choices.append((MATRIX_REACTION_KEYS[action], action, str(button["label"])))
    return choices


def matrix_reaction_action(key: Any) -> str | None:
    """The alert action one reaction key names, or None when it names no action."""
    return _MATRIX_REACTION_ACTIONS.get(_reaction_key(key))


def matrix_alert_text(content: str, kind: str) -> str:
    """The alert text plus its reaction instructions, one key and label per action."""
    named = " · ".join(f"{key} {label}" for key, _action, label in matrix_reaction_choices(kind))
    return f"{content}\n\nReact to act: {named}"


def matrix_alert(event_id: str) -> tuple[str | None, dict[str, Any] | None]:
    """(alert id, alert) for the live alert posted as one Matrix event, else (None, None).

    A reaction carries the message it annotates, not an alert id, so the
    alert is found by the Matrix event id its post stored. Freshness is
    the same TTL ``peek`` enforces.
    """
    if not event_id:
        return None, None
    now = time.time()
    for aid, alert in _load().items():
        if isinstance(alert, dict) and alert.get("matrix_event_id") == str(event_id) and _fresh(alert, now):
            return aid, alert
    return None, None


def post_matrix_with_reactions(homeserver: str, token: str, room_id: str, content: str, kind: str,
                               filename: str, connection: str | None = None,
                               printer_id: str | None = None, identity: Any = None,
                               mention_user_id: str | None = None,
                               print_duration: Any = None) -> bool:
    """Post the alert to a Matrix room with its actions as reactions (#1291).

    The Matrix mirror of ``post_with_buttons``: the same recorded alert
    and the same actions, offered as m.reaction annotations instead of
    buttons. The alert text names each reaction, and the bot seeds one
    reaction per action on its own message, so in a client each action
    is a single tap on the seeded reaction rather than an emoji-picker
    hunt; the press returns through the Matrix adapter's /sync ingest.
    The Matrix event/room ids are stored under their own keys —
    ``retire_alerts`` edits Discord messages by ``message_id``/
    ``channel_id`` and must never see Matrix ids there. False means the
    caller should fall back to plain text.
    """
    if not homeserver or not token or not room_id:
        return False
    extra = alert_fields(connection=connection, printer_id=printer_id,
                         identity=identity, print_duration=print_duration)
    aid = record(kind, filename, **extra)
    from print_handy.bot import matrix_rest
    kwargs = {"mention_user_id": mention_user_id} if mention_user_id else {}
    ok, detail = matrix_rest.send(homeserver, token, str(room_id),
                                  matrix_alert_text(content, kind), **kwargs)
    if not ok or not detail:
        take(aid)
        return False
    event_id = str(detail)
    with _LOCK:
        data = _load()
        if aid in data:
            data[aid].update(matrix_event_id=event_id, matrix_room_id=str(room_id))
            _save(data)
    for key, _action, _label in matrix_reaction_choices(kind):
        try:
            matrix_rest.send_reaction(homeserver, token, str(room_id), event_id, key)
        except Exception:
            logging.getLogger(__name__).debug(
                "could not add a reaction choice to the Matrix alert", exc_info=True)
    return True


def _retired_for(alert: dict[str, Any], printer_id: str | None) -> bool:
    """Whether a scoped retirement includes this alert.

    Unscoped (None) retires every match. A recorded printer_id must be that
    printer. An alert stored before alerts named their printer belongs to the
    default printer, so another printer's retirement leaves it alone.
    """
    if printer_id is None:
        return True
    owner = alert.get("printer_id")
    if owner:
        return owner == printer_id
    try:
        from print_handy import settings
        return str(printer_id) == str(settings.default_printer_id())
    except Exception:
        logging.getLogger(__name__).warning(
            "could not tell which printer an old alert belongs to", exc_info=True)
        return False


def retire_alerts(token: str, filename: str | None, note: str, kinds: tuple[str, ...] = ("shutdown", "error", "pause", "paused"),
                  *, headline: str = "Printer firmware stopped.", printer_id: str | None = None) -> int:
    """Strip the buttons from stale alerts for this job and say why, so a dead Cancel button is not left behind.

    ``printer_id`` scopes the retirement to one printer's alerts
    (P2-176): two printers can pause the same filename in one channel,
    and one printer's print ending must not strip the other's live
    Resume/Cancel buttons. Unscoped (None) retires every match, as
    before; a printer's listener passes its own id (#2036).
    """
    retired = 0
    with _LOCK:
        data = _load()
        stale = {aid: a for aid, a in data.items() if isinstance(a, dict) and a.get("kind") in kinds
                 and (filename is None or a.get("filename") == filename)
                 and _retired_for(a, printer_id)}
        for aid in stale:
            data.pop(aid, None)
        _save(data)
    for alert in stale.values():
        mid, chan = alert.get("message_id"), alert.get("channel_id")
        if not (token and mid and chan):
            continue
        req = urllib.request.Request(
            f"{rest.API}/channels/{chan}/messages/{mid}",
            data=json.dumps({"components": [], "content": f"~~{headline}~~ {note}"[:1990],
                             "allowed_mentions": {"parse": []}}).encode(),
            method="PATCH", headers={"Authorization": f"Bot {token}", "Content-Type": "application/json",
                                     "User-Agent": rest.USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                retired += 200 <= resp.status < 300
        except Exception:
            logging.getLogger(__name__).debug(
                "could not strip the buttons from a stale alert", exc_info=True)
    return retired


def _visual_extra(identity: Any, printer_id: str | None) -> dict[str, Any]:
    """A visual alert record's extra fields: its per-print identity (#476) and its printer."""
    extra: dict[str, Any] = {"identity": str(identity)} if identity else {}
    owner = _owner(printer_id)
    if owner:
        extra["printer_id"] = owner
    return extra


def post_visual_alert(token: str, channel_id: str, content: str, filename: str, image: Path,
                      identity: Any = None, mention_user_id: str | None = None,
                      printer_id: str | None = None) -> bool:
    """Post one camera image and its safe visual-review buttons in a single Discord message.

    ``identity`` is the caller's per-print identity (#476): it rides on the
    alert record so a "Stop asking for this print" press mutes that print,
    not just that filename. ``mention_user_id`` is the one user this
    watchdog alert may ping (the starter, when the classifier decided
    this episode pings — #1095).
    """
    if not token or not channel_id or not image.is_file():
        return False
    aid = record("visual", filename, **_visual_extra(identity, printer_id))
    boundary = f"----print-handy-{secrets.token_hex(12)}"
    content, allowed = rest.starter_mention(content, mention_user_id)
    payload = json.dumps({"content": content[:1990], "components": components(aid, "visual"),
                          "allowed_mentions": allowed}).encode()
    try:
        frame = image.read_bytes()
        if not frame:
            raise ValueError("empty camera frame")
        body = b"".join((
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
            "Content-Type: application/json\r\n\r\n".encode() + payload + b"\r\n",
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[0]\"; filename=\"{image.name}\"\r\n"
            "Content-Type: image/jpeg\r\n\r\n".encode() + frame + b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ))
        req = urllib.request.Request(f"{rest.API}/channels/{channel_id}/messages", data=body,
                                     method="POST", headers={"Authorization": f"Bot {token}",
                                                              "Content-Type": f"multipart/form-data; boundary={boundary}",
                                                              "User-Agent": rest.USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return 200 <= resp.status < 300
    except Exception:
        take(aid)
        return False


def post_visual_text_alert(token: str, channel_id: str, content: str, filename: str,
                           identity: Any = None, mention_user_id: str | None = None,
                           printer_id: str | None = None) -> bool:
    """Post a visual alert with no image: the camera snapshot itself failed.

    post_visual_alert's buttons (Pause / "It's fine" / the per-print mute)
    and its return-bool contract on a plain JSON message — the multipart
    upload needs a frame, and this alert exists precisely because there is
    none. ``identity`` rides on the alert record exactly as in
    post_visual_alert (#476), so the mute silences this print. False means
    the caller should fall back to a plain post.
    """
    if not token or not channel_id:
        return False
    aid = record("visual", filename, **_visual_extra(identity, printer_id))
    content, allowed = rest.starter_mention(content, mention_user_id)
    body = json.dumps({"content": content[:1990], "components": components(aid, "visual"),
                       "allowed_mentions": allowed}).encode()
    req = urllib.request.Request(f"{rest.API}/channels/{channel_id}/messages", data=body,
                                 method="POST", headers={"Authorization": f"Bot {token}",
                                                         "Content-Type": "application/json",
                                                         "User-Agent": rest.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:
        take(aid)
        return False


def post_visual_dark_notice(token: str, channel_id: str, content: str, filename: str,
                            identity: Any = None, printer_id: str | None = None) -> bool:
    """Post the once-per-print dark-camera notice (#476): text plus the mute button only.

    No image (the frame is black; it would only look like a failed upload)
    and no print-action buttons — a dark feed is a camera problem, never a
    print alert. False means the caller should fall back to a plain post.
    """
    if not token or not channel_id:
        return False
    aid = record("visual-dark", filename, **_visual_extra(identity, printer_id))
    body = json.dumps({"content": content[:1990], "components": components(aid, "visual-dark"),
                       "allowed_mentions": {"parse": []}}).encode()
    req = urllib.request.Request(f"{rest.API}/channels/{channel_id}/messages", data=body,
                                 method="POST", headers={"Authorization": f"Bot {token}",
                                                         "Content-Type": "application/json",
                                                         "User-Agent": rest.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:
        take(aid)
        return False

def parse_custom_id(custom_id: str) -> tuple[str, str] | None:
    parts = str(custom_id or "").split(":")
    from ..printers.flashforge_opencreator.alerts import COMMANDS
    if len(parts) == 3 and parts[0] == PREFIX and parts[1] in ("resume", "cancel", "pause", "acknowledge", "mute", "recover", *COMMANDS):
        return parts[1], parts[2]
    return None


# An intake receipt id: the 64-hex SHA-256 every intake gets from jobs.store.intake_id_from_message,
# or the 32-hex form older receipts used. Accepting only 32 left every real intake's Retry
# button undrawn and unparseable (Snapmaker U1, 2026-12-17).
RECEIPT_ID_PATTERN = r"[a-f0-9]{64}|[a-f0-9]{32}"


def valid_receipt_id(aid: str) -> bool:
    """True for an intake receipt id a Retry button may carry."""
    return bool(re.fullmatch(RECEIPT_ID_PATTERN, str(aid or "")))


def retry_custom_id(aid: str) -> str:
    """Return the button ID for one intake receipt."""
    return f"{RETRY_PREFIX}:{aid}"


def retry_components(aid: str) -> list[dict[str, Any]]:
    """Single safe retry action after a confirmed pre-upload refusal."""
    return [{"type": 1, "components": [
        {"type": 2, "style": 1, "label": "Retry", "custom_id": retry_custom_id(aid)},
    ]}]


def parse_retry_custom_id(custom_id: str) -> str | None:
    """Return an intake receipt id only for a well-formed single-use Retry button."""
    parts = str(custom_id or "").split(":")
    if len(parts) == 2 and parts[0] == RETRY_PREFIX and valid_receipt_id(parts[1]):
        return parts[1]
    return None


def parse_insertion_custom_id(custom_id: str) -> tuple[str, str] | None:
    """Return the inventory-only insertion choice and alert id, or None for unrelated controls."""
    parts = str(custom_id or "").split(":")
    if len(parts) == 3 and parts[0] == INSERTION_PREFIX \
            and parts[1] in ("same", "existing", "new", "keep", "move",
                             "record", "screen", "skip") and parts[2]:
        return parts[1], parts[2]
    return None


def parse_spool_question_custom_id(custom_id: str) -> tuple[str, str] | None:
    """Return a paused-spool choice and alert id, or None for unrelated controls."""
    parts = str(custom_id or "").split(":")
    if len(parts) == 3 and parts[0] == SPOOL_QUESTION_PREFIX and parts[1] in ("same", "refeed", "existing", "new", "cancel") and parts[2]:
        return parts[1], parts[2]
    return None


def parse_new_spool_custom_id(custom_id: str) -> tuple[str, str] | None:
    """Return a new-spool choice and alert id, or None for unrelated controls (#483).

    One prefix serves the whole prompt chain; the alert record's kind says
    which step an action belongs to (the prompt itself: load/shelf/dismiss;
    the disposition step: shelf/archive/depleted/cancel; the confirmation
    step: confirm/cancel).
    """
    parts = str(custom_id or "").split(":")
    if len(parts) == 3 and parts[0] == NEW_SPOOL_PREFIX and parts[1] in (
            "load", "shelf", "dismiss", "archive", "depleted", "delete", "confirm", "cancel") and parts[2]:
        return parts[1], parts[2]
    return None


def clear_shutdown(wait_s: float = 60, poll_s: float = 2.0, *, caller=None, reader=None,
                   printer_id: str | None = None) -> tuple[bool, str]:
    """FIRMWARE_RESTART once after an emergency stop, then wait for Klipper ready. No motion, no heat."""
    from . import print_control as pc
    firmware = pc.firmware_name(printer_id)
    if caller is not None:
        call = caller
    elif printer_id:
        call = lambda path, method="GET", timeout=10: _call(path, method, timeout, printer_id=printer_id)
    else:
        call = _call
    read = reader or (lambda: pc.status(printer_id))
    try:
        call("/printer/firmware_restart", method="POST", timeout=15)
    except Exception as exc:
        # The restart drops the connection; the readback below decides.
        logging.getLogger(__name__).info("clear_shutdown firmware_restart ended without a reply: %r", exc)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(poll_s)
        try:
            st = read()
        except Exception:
            continue
        if st.get("klippy") == "ready":
            return True, f"Cleared the emergency stop. {firmware} is ready, heaters off."
    return False, f"Sent a firmware restart, but {firmware} wasn't ready after {wait_s:.0f}s. Check the printer screen. Not retrying."


def _repost_alert(kind: str, filename: str, alert: dict[str, Any], content: str) -> str:
    """Post a fresh alert so its buttons survive an action that did not take (#837).

    The alert being answered was already claimed by ``take()``, so its
    buttons are gone from the original message. When Discord routing
    resolves (bot token + the alert's channel, or the configured chat),
    the replacement goes out as a real button post through
    post_with_buttons (the record() + components() pattern every alert
    is created with). When it does not resolve — an offline check, a
    buttonless platform — a fresh alert is still recorded, so the
    pending action is never silently dropped. Returns the fresh alert
    id when one was recorded locally, "" when a live post carried it.
    """
    connection = alert.get("connection") or None
    printer_id = alert.get("printer_id") or None
    identity = alert.get("identity")
    print_duration = _duration_s(alert)
    token, channel = "", ""
    try:
        token = _config.discord_token()
        channel = str(alert.get("channel_id") or _config.discord_chat_id() or "")
    except Exception:
        logging.getLogger(__name__).debug(
            "could not resolve the Discord routing for the replacement alert", exc_info=True)
    if token and channel and post_with_buttons(token, channel, content, kind, filename,
                                                connection=connection, printer_id=printer_id,
                                                identity=identity, print_duration=print_duration):
        return ""
    extra = alert_fields(connection=connection, printer_id=printer_id,
                         identity=identity, print_duration=print_duration)
    return record(kind, filename, **extra)


# States in which the job is over (or never ran): a pause cannot take
# over this job any more, so polling can stop and the caller must name
# the actual state instead of claiming the printer still prints (#844).
_PAUSE_TERMINAL_STATES = ("complete", "cancelled", "canceled", "error", "standby")


def _poll_for_paused(pc: Any, wait_s: float, poll_s: float,
                     printer_id: str | None = None) -> dict[str, Any] | None:
    """Poll ``pc.status()`` for up to ``wait_s`` for state == "paused" (#837).

    Returns the paused status read as soon as it is seen, and the first
    terminal status read as soon as one is seen. Otherwise returns the
    LAST status observed inside the window — a caller must distinguish
    an actual "printing" readback from a terminal state or an
    "unknown"/unavailable one (#844 review) — or None when no read
    succeeded at all. Read failures are skipped, the same way
    print_control.resume's readback loop treats them.
    """
    last: dict[str, Any] | None = None
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(poll_s)
        try:
            st = pc.status(printer_id) if printer_id else pc.status()
        except Exception:
            continue
        last = st
        if st.get("state") == "paused" or st.get("state") in _PAUSE_TERMINAL_STATES:
            return st
    return last


def recover_from_stop(filename: str, printer_id: str | None = None, *, wait_s: float = 60,
                      poll_s: float = 2.0) -> str:
    """The shutdown stop button: the /print-reboot clear (one firmware restart), then cancel a still-loaded job.

    Reuses clear_shutdown, the implementation /print-reboot runs for an
    emergency stop, and print_stop.cancel for the job. Re-reads state first;
    never retries; no motion, no heat.
    """
    from print_handy import printer_control
    from . import print_control as pc
    from . import print_stop
    control = printer_control.for_printer(printer_id)
    kw = {"printer_id": printer_id} if printer_id else {}
    try:
        st = pc.status(**kw)
    except Exception as exc:
        return f"Not cleared: I could not read the printer ({exc}). Nothing sent."
    lines = []
    if st.get("klippy") == "shutdown":
        ok, msg = control.clear_shutdown(wait_s, poll_s)
        lines.append(msg)
        if not ok:
            return "\n".join(lines)
        try:
            st = pc.status(**kw)
        except Exception as exc:
            lines.append(f"Could not re-read the printer afterwards ({exc}). No cancel sent.")
            return "\n".join(lines)
    elif st.get("klippy") != "ready":
        return f"The printer's controller is {st.get('klippy')}, not in an emergency stop. Nothing sent."
    cleared = False
    if st.get("state") in print_stop.ACTIVE:
        if filename and st.get("filename") and st["filename"] != filename:
            lines.append("A different print is loaded now than the one in this alert. Not cancelling it.")
        else:
            ended, text = control.cancel(st.get("filename") or filename)
            lines.append(text)
            # cancel() returns True when the command was sent, including when the
            # printer is still printing or paused, or the outcome is unknown.
            # Confirm a terminal state by one more read before claiming the job
            # ended (Codex review of #909). A failed re-read keeps the cancel
            # text and withholds the clearance line.
            if ended:
                try:
                    after = pc.status(**kw)
                except Exception:
                    after = None
                cleared = bool(after) and after.get("state") not in print_stop.ACTIVE
            else:
                cleared = False
    else:
        lines.append(f"The stopped job is already gone (printer is {st.get('state')}).")
        cleared = True
    if cleared:
        lines.append(MAINTENANCE_FOLLOW_UP)
    return "\n".join(lines)


def _duration_s(status: dict[str, Any]) -> float | None:
    """print_duration as seconds, or None when the status does not carry one."""
    return _finite_number(status.get("print_duration"))


def _stale_pause_prompt(alert: dict[str, Any], status: dict[str, Any]) -> str | None:
    """Refuse a paused alert's Resume or Cancel when it is no longer that paused job.

    The same filename can be printing again or paused on a later run after
    the prompt's job ended. Validate per-print identity (from the live
    status or the listener's active-print record) and recorded duration so
    the old prompt cannot resume or cancel a later print of the same file.
    Alerts that are not pause prompts are unchanged.
    """
    if alert.get("kind") != "paused":
        return None
    filename = str(alert.get("filename") or "")
    current_name = str(status.get("filename") or "")
    if filename and current_name and current_name != filename:
        return "A different print is loaded now than the one in this alert. Nothing sent."
    state = str(status.get("state") or "unknown")
    if state != "paused":
        return (f"This pause prompt does not match a paused job. "
                f"The printer is {state}. Nothing sent.")
    alert_id = str(alert.get("identity") or "").strip()
    if alert_id:
        status_id = str(status.get("identity") or status.get("job_id") or "").strip()
        if status_id:
            if status_id != alert_id:
                return "This pause prompt is for an earlier print of this file. Nothing sent."
        else:
            tracked, live_id = active_print_identity(alert.get("printer_id"))
            if not tracked:
                # Neither the printer nor the listener can name the current print:
                # a duration match alone cannot tell it from a later same-file print.
                return ("This pause prompt could not confirm it is still the same print. "
                        "Nothing sent.")
            if live_id != alert_id:
                return "This pause prompt is for an earlier print of this file. Nothing sent."
    remembered = _duration_s(alert)
    current = _duration_s(status)
    if remembered is not None:
        if current is None:
            return "This pause prompt could not confirm the paused job's elapsed time. Nothing sent."
        if abs(current - remembered) > 1:
            return "This pause prompt is for an earlier print of this file. Nothing sent."
    if not alert_id:
        # A live identity cannot establish which print produced an old alert
        # that never recorded one, even when filename and duration match.
        return "This pause prompt could not confirm it is still the same print. Nothing sent."
    return None


def handle_click(action: str, alert: dict[str, Any] | None, *,
                 pause_wait_s: float = 15, pause_poll_s: float = 1.0) -> str:
    """Run one button action. Always re-reads state first; never retries."""
    from print_handy import printer_control
    from . import print_control as pc
    from . import print_stop
    if not alert:
        return "That alert is old or was already answered. Nothing sent."
    filename = alert.get("filename") or ""
    if alert.get("kind") in ("visual", "visual-dark"):
        if action == "mute":
            # #476: mute this print's watchdog posts. Records only — the
            # printer is never read or touched for a mute.
            mute_visual(filename, alert.get("identity"), printer_id=alert.get("printer_id") or None)
            return ("Camera checks muted for the rest of this print. You'll get no more "
                    "camera alerts for it; the print itself is untouched.")
        if alert.get("kind") == "visual-dark":
            return "That camera notice action is not recognized. Nothing sent."
        if action == "acknowledge":
            return "Visual check acknowledged. Monitoring continues; nothing sent to the printer."
        if action == "pause":
            pid, refusal = _alert_printer(alert)
            if refusal:
                return refusal
            kw = {"printer_id": pid} if pid else {}
            control = printer_control.for_printer(pid)
            if control.is_bambu_lan():
                # Bambu camera watch (#294): the same button, the Bambu pause —
                # print_stop.pause re-reads the LAN state and checks the file itself.
                return control.pause(filename)[1]
            try:
                st = pc.status(**kw)
            except Exception as exc:
                return f"Pause not confirmed: I could not read the printer ({exc}). Nothing sent."
            if st.get("klippy") != "ready":
                return f"The printer's controller is {st.get('klippy')}. Nothing sent."
            if st.get("state") != "printing":
                return f"Nothing to pause: printer is {st.get('state')}. Nothing sent."
            if filename and st.get("filename") and st.get("filename") != filename:
                return "A different print is loaded now than the one in this alert. Nothing sent."
            # #837: pause used to be the one control with no readback —
            # a macro can refuse PAUSE with an HTTP 200, so "Pause sent"
            # claimed pauses that never happened, and the alert (and its
            # Pause button) was already consumed. Send once, then poll
            # for the paused state; on any failure a fresh visual alert
            # is re-posted so the button survives.
            # #844 review: a lost HTTP response does not prove the pause
            # was rejected — Moonraker may have applied it before the
            # connection dropped. Whatever the send did, confirm by
            # readback (never resending) and let the observed state
            # choose the reply: paused, still printing, a terminal
            # state, or unknown when no usable readback was obtained.
            # A typed /print-pause (#1524 review) carries ``command``: it has
            # no alert message whose buttons need replacing, and a fresh
            # camera alert would land in the home Discord chat, not where
            # the command was typed. Its reply says how to try again instead.
            from_command = bool(alert.get("command"))
            # The reason the printer's own screen shows (helixscreen#2130):
            # the auto-pause names its verdict; a tap or a typed pause says chat.
            from . import pause_reason
            reason = alert.get("pause_reason") or (
                pause_reason.CHAT_REASON if from_command else pause_reason.ALERT_REASON)
            send_error: Exception | None = None
            try:
                control.send_pause(reason)
            except Exception as exc:
                send_error = exc
            again = ("Say /print-pause to try again." if from_command
                     else "A fresh alert with a Pause button is posted above.")
            repost = (lambda *_a, **_k: "") if from_command else _repost_alert
            outcome = _poll_for_paused(pc, pause_wait_s, pause_poll_s, printer_id=pid)
            state = outcome.get("state") if outcome else None
            if state == "paused":
                if send_error is not None:
                    return ("Paused. The pause response was lost, but readback confirms "
                            "the printer now reports paused.")
                return "Paused. Printer now reports paused."
            if state == "printing":
                # Only an actual printing readback earns the definitive
                # "did not pause" wording and the still-printing alert.
                repost("visual", filename, alert,
                       f"Camera check: {print_name.chat_label(None, filename)} is still printing and the pause did not take. "
                       "Tap Pause to try again.")
                if send_error is not None:
                    return (f"Pause not confirmed: sending the pause failed ({send_error}), "
                            "and readback still reports printing. The printer did not pause "
                            f"from this tap. {again} "
                            "Not retrying the send.")
                return (f"Pause sent, but the printer did not pause: it still reports printing "
                        f"after {pause_wait_s:.0f}s. Check the printer screen. "
                        f"{again} Not retrying.")
            if state is None or state == "unknown":
                repost("visual", filename, alert,
                       f"Camera check: the pause for {print_name.chat_label(None, filename)} could not be confirmed — "
                       "the printer's status is unavailable. Check the printer screen; "
                       "tap Pause to try again.")
                if send_error is not None:
                    return (f"Pause outcome unknown: sending the pause failed ({send_error}), "
                            "and the printer's status could not be read afterwards, so I "
                            "can't tell whether it paused. Check the printer screen. "
                            f"{again} "
                            "The pause was not resent.")
                return (f"Pause sent, but it could not be confirmed: the printer's status "
                        f"became unreadable during the {pause_wait_s:.0f}s wait, so I can't "
                        "tell whether it paused. Check the printer screen. "
                        f"{again} Not retrying.")
            # The job ended (or entered an error state) inside the
            # window: name the actual state; there is nothing left to
            # pause, so no replacement Pause alert is posted.
            if send_error is not None:
                return (f"Pause not confirmed: sending the pause failed ({send_error}), and "
                        f"the printer now reports {state}, so there is nothing left to "
                        "pause. Check the printer screen. The pause was not resent.")
            return (f"Pause sent, but the printer now reports {state} instead of paused — "
                    "the print is no longer printing, so there is nothing to pause. "
                    "Check the printer screen. Not retrying.")
        return "That visual alert action is not recognized. Nothing sent."
    # Every printer action below acts on the printer that raised this alert.
    pid, refusal = _alert_printer(alert)
    if refusal:
        return refusal
    kw = {"printer_id": pid} if pid else {}
    from ..printers.flashforge_opencreator import alerts as oc_alerts
    if str(alert.get("kind", "")).startswith("oc-") or action in oc_alerts.COMMANDS:
        from .. import printers, settings
        adapter = printers.get(settings.by_id(pid)["model"], settings.view_for(pid)) if pid else printers.current()
        return oc_alerts.refuse_action(action, alert, adapter)
    control = printer_control.for_printer(pid)
    connection = alert.get("connection")
    # Also validate the service's own preflight, not just this earlier read.
    guard: dict[str, Any] = (
        {"status_guard": lambda status: _stale_pause_prompt(alert, status)}
        if alert.get("kind") == "paused" else {}
    )
    if connection:
        # A non-Moonraker family's pause alert (#460): the press goes to
        # that family's own adapter control (family_control), with its
        # state re-read and filename check — never the Moonraker path
        # below, whose transport only speaks to Moonraker endpoints.
        if not control.accepts_alert(connection):
            return printer_control.FOREIGN_ALERT_TEXT
        if action in ("resume", "cancel") and alert.get("kind") == "paused":
            # Use the service's status reader, not a control driver, to validate
            # a pause prompt before the command service handles the action.
            try:
                live = control.status(alert_connection=connection)
            except Exception as exc:
                return f"Not confirmed: I could not read the printer ({exc}). Nothing sent."
            if not isinstance(live, dict):
                return "Not confirmed: I could not read the printer. Nothing sent."
            stale = _stale_pause_prompt(alert, live)
            if stale:
                return stale
        if action == "resume":
            ok, msg = control.resume(filename, alert_connection=connection, **guard)
            if not ok and "still reports paused" in msg:
                # #837: the claimed alert's buttons are gone; leave a
                # fresh paused alert behind so Resume/Cancel survive.
                _repost_alert("paused", filename, alert,
                              f"Still paused: {print_name.chat_label(None, filename)}. Tap Resume or Cancel below.")
            return msg
        if action == "cancel":
            return control.cancel(filename, alert_connection=connection, **guard)[1]
        return "That alert action is not recognized. Nothing sent."
    if action == "recover":
        if alert.get("kind") != "shutdown":
            return "That alert action is not recognized. Nothing sent."
        return recover_from_stop(filename, pid)
    st = pc.status(**kw)
    if action in ("resume", "cancel"):
        stale = _stale_pause_prompt(alert, st)
        if stale:
            return stale
    if action == "resume":
        ok, msg = control.resume(filename, **guard)
        if not ok and ("still reports paused" in msg or msg == pc.HEAD_EMPTY_TEXT):
            # #837: resume was sent but the printer is still paused, and
            # the claimed alert's buttons are gone — re-post the paused
            # alert so the operator still has Resume/Cancel in chat.
            _repost_alert("paused", filename, alert,
                          f"Still paused: {print_name.chat_label(None, filename)}. Tap Resume or Cancel below.")
        return msg
    # cancel
    notes = []
    if st.get("klippy") == "shutdown":
        # #838: Cancel used to clear the shutdown first, which runs
        # FIRMWARE_RESTART — a Klipper restart as a side effect of a cancel,
        # re-initializing zmod_color/zmod_ifs on HelixScreen, and not what
        # the screenless cancel contract promises. Refuse on this path only
        # and name the deliberate route; clear_shutdown itself and its other
        # callers are unchanged, and a normal (ready) cancel is untouched.
        return ("The printer's controller is in shutdown, so this print cannot be cancelled "
                "from here: clearing a shutdown restarts the controller, and Cancel does not do "
                "that. Use /print-reboot to restart the controller deliberately, then cancel "
                "the print if it is still loaded.")
    if st.get("state") in print_stop.ACTIVE:
        if filename and st.get("filename") and st["filename"] != filename:
            notes.append("A different print is loaded now than the one in this alert. Not cancelling it.")
        else:
            notes.append(control.cancel(st.get("filename") or filename, **guard)[1])
    else:
        notes.append(f"The job is already gone (printer is {st.get('state')}). Nothing to cancel.")
    return "\n".join(notes)
