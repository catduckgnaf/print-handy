"""Adding a second printer: channel choice, activation, optional slot intake.

``roster_write`` saves the settings. This module is what setup shows around
that save. It never heats, homes, or starts a job, and it never creates a
chat channel or changes who may approve a print.

Activation is three different facts, kept separate:

- saved: the roster file was written
- restart required: the running process is still the old roster
- ready: every saved printer has a listener heartbeat

A failed activation puts the backed-up files back. That restore is not a
firmware update.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from . import roster_write

_CHANNEL = re.compile(r"[A-Za-z0-9_!:.@+-]{1,80}")
ACTIVATION_NAME = "printer-activation.json"
SLOT_CHOICES = ("existing", "new", "empty", "unknown")


def route_entry(entry, choice, channel, *, home_channel="", claimed=()):
    """Copy ``entry`` with the channel choice applied, or ``(None, refusal)``.

    ``shared`` leaves the new printer on the install's existing channel.
    ``dedicated`` stores an id the operator already has. Neither choice
    creates a channel or rewrites another printer's claim.
    """
    entry = dict(entry)
    if choice == "shared":
        entry.pop("chat_id", None)
        return entry, None
    if choice != "dedicated":
        return None, ("Choose one shared channel or a dedicated channel per printer. "
                      "Nothing was written.")
    token = str(channel or "").strip()
    if not _CHANNEL.fullmatch(token):
        return None, ("A dedicated channel needs the id of a channel that already exists. "
                      "Print Handy will not create one. Nothing was written.")
    if token == str(home_channel or "") or token in {str(item) for item in claimed if item}:
        return None, ("That channel is already claimed on this install. Choose shared to use it "
                      "together, or name a different existing channel. Nothing was written. "
                      "No channel was created.")
    entry["chat_id"] = token
    return entry, None


def route_from_settings(entry, choice, channel, current):
    """Check both the install-level channels and all existing printer claims."""
    claimed = [(item or {}).get("chat_id") for item in current.get("printers") or []]
    claimed.extend((current.get(section) or {}).get(key) for section, key in (
        ("discord", "chat_id"), ("telegram", "chat_id"), ("matrix", "room_id")))
    return route_entry(entry, choice, channel, claimed=claimed)


def routing_effect(choice, rows):
    """One sentence for the preview: who claims the channel, and what a new job does."""
    groups = {}
    for row in rows or []:
        groups.setdefault(row.get("channel") or "(no channel)", []).append(row.get("id"))
    shared = [(channel, ids) for channel, ids in groups.items() if len(ids) > 1]
    if choice == "shared" and shared:
        # The new printer is the last row: name the channel it joins, not
        # whichever shared channel the file happens to list first.
        new_id = (rows or [{}])[-1].get("id")
        channel, ids = next((group for group in shared if new_id in group[1]), shared[0])
        return (f"Channel {channel} will be claimed by {', '.join(ids)}. A new job in that "
                "channel asks which printer. An existing job stays on the printer it already "
                "belongs to.")
    if choice == "dedicated":
        return ("The new printer claims only the channel you named. A new job in that channel "
                "uses that printer. Every other printer keeps its channel. Approvers are not "
                "changed, and no channel is created.")
    if shared:
        channel, ids = shared[0]
        return (f"Channel {channel} will be claimed by {', '.join(ids)}. A new job there asks "
                "which printer.")
    return ("Each printer keeps its own channel. A new job uses the printer that claims the "
            "channel it was started in.")


def preview_text(result, *, choice="shared"):
    """Before/after ids, order, endpoints and routing. Layer keys, never their values."""
    if not result or not result.get("before"):
        return result.get("message") if isinstance(result, dict) else ""
    lines = ["Nothing has been written yet." if not result.get("applied") else "Saved."]
    for label, key in (("Before", "before"), ("After", "after")):
        lines.append(f"{label}:")
        for row in result.get(key) or []:
            lines.append(f"  {row['order']}. {row['id']} — {row['endpoint']} — channel {row['channel']}")
    if result.get("stripped_keys"):
        layer = (result.get("layers") or ["the user settings file"])[0]
        lines.append("Will remove " + ", ".join(result["stripped_keys"])
                     + f" from the {layer}. Values are not shown.")
    lines.append(routing_effect(choice, result.get("after")))
    lines.append("Approvers are not changed. No channel is created. "
                 "Nothing is heated, moved, rebooted, or started.")
    return "\n".join(lines)


def plan(entry, *, config_path=None, home=None, environ=None, choice="shared"):
    """The migration preview. Writes nothing."""
    try:
        result = roster_write.add_printer(
            entry, config_path=config_path, home=home, environ=environ, apply=False)
    except roster_write.RosterWriteError as exc:
        return {"ok": False, "outcome": exc.outcome, "message": str(exc), "applied": False}
    result = dict(result)
    result["ok"] = True
    result["outcome"] = "preview"
    result["message"] = preview_text(result, choice=choice)
    return result


def activation_path(settings_path):
    return Path(settings_path).with_name(ACTIVATION_NAME)


def roster_backups(result):
    backups = [{"path": str(result["path"]), "backup": str(result["backup"])}]
    if result.get("user_path") and result.get("user_backup"):
        backups.append({"path": str(result["user_path"]), "backup": str(result["user_backup"])})
    return backups


def record_activation(result, *, before_ids, choice):
    """Remember a save so a later check can tell restart-required from ready."""
    record = {
        "phase": "saved_restart_required",
        "before_ids": list(before_ids),
        "after_ids": list(result.get("printer_ids") or []),
        "choice": choice,
        "restart_requested": False,
        "checked": False,
        "backups": roster_backups(result),
    }
    from .setup_wizard import _atomic_write
    _atomic_write(activation_path(result["path"]), json.dumps(record, indent=2) + "\n", 0o600)
    return record


def load_activation(settings_path):
    path = activation_path(settings_path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def phase(record, connected_ids):
    """``saved_restart_required``, ``reconnecting``, ``ready``, or ``action_needed``."""
    if not record:
        return None
    expected = set(record.get("after_ids") or [])
    connected = {str(item) for item in (connected_ids or [])}
    if expected and expected <= connected:
        return "ready"
    if record.get("restart_requested"):
        return "action_needed" if record.get("checked") else "reconnecting"
    return "saved_restart_required"


def note_restart_requested(settings_path):
    record = load_activation(settings_path)
    if not record:
        return None
    record["restart_requested"] = True
    record["checked"] = True
    record["phase"] = "reconnecting"
    activation_path(settings_path).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record


def restore(record):
    """Put the backed-up roster and routing files back.

    Copies files only. It does not restart the printer, update firmware,
    or send a movement or temperature command.
    """
    backups = (record or {}).get("backups") or []
    if not backups:
        raise RuntimeError("there is no activation backup to restore")
    restored = restore_roster_files(backups)
    marker = activation_path(backups[0]["path"])
    if marker.is_file():
        marker.unlink()
    return {"restored": restored, "before_ids": list(record.get("before_ids") or [])}


def restore_roster_files(backups):
    """Restore settings files without modifying any previous activation marker."""
    for item in backups:
        src = Path(item["backup"])
        if not src.is_file():
            raise RuntimeError(f"the backup {src.name} is missing, so nothing was restored")
    restored = []
    for item in backups:
        dest = Path(item["path"])
        shutil.copyfile(item["backup"], dest)
        restored.append(dest.name)
    return restored


def rollback_save(backups):
    """Try every changed file even if one cannot be restored. Keep the prior marker."""
    failures = []
    for item in backups:
        try:
            shutil.copyfile(item["backup"], item["path"])
        except OSError:
            failures.append(item)
    return failures


def fail_activation(settings_path):
    """A failed activation restores the previous roster and routing."""
    record = load_activation(settings_path)
    if record is None:
        raise RuntimeError("there is no activation to restore")
    record["phase"] = "action_needed"
    return restore(record)


def pre_restart_report(entries, *, health=None, jobs=None, prompts=None):
    """Health, active job and open prompt for each printer, from facts the caller already read.

    This function does not contact a printer.
    """
    health = health or {}
    jobs = jobs or {}
    prompts = prompts or {}
    report = []
    for entry in entries or []:
        pid = str(entry.get("id") or "")
        report.append({
            "id": pid,
            "health": health.get(pid, "not checked"),
            "job": jobs.get(pid),
            "prompt": prompts.get(pid),
        })
    return report


def pre_restart_text(report):
    if not report:
        return "No printers to check before restart."
    lines = ["Before restart (read only; this is not a firmware update):"]
    for row in report:
        job = row["job"] or "none"
        prompt = row["prompt"] or "none"
        lines.append(f"  {row['id']}: health {row['health']}; active job {job}; open prompt {prompt}")
    return "\n".join(lines)


def slot_intake(decisions, *, known=None, bindings=None, spoolman_ok=True):
    """Optional per-slot choice after a printer is saved.

    Choices are only the ones the operator marked: existing spool, new spool,
    empty, or unknown. A label on the slot is not a choice. Replacing a
    binding waits for ``confirmed``. The same spool on two printers is a
    conflict and is not applied. Stock is never reduced. A Spoolman outage
    warns and does not block printer registration.
    """
    result = {
        "ok": True,
        "warning": None,
        "changes": [],
        "conflicts": [],
        "needs_confirmation": [],
        "shown": [],
        "decremented": False,
        "blocked_registration": False,
    }
    if not spoolman_ok:
        result["warning"] = ("Spoolman is not reachable. Printer registration is not blocked. "
                             "No spool was changed and stock was not reduced.")
        return result
    known_ids = {}
    for item in known or []:
        if item.get("id") is None:
            continue
        known_ids[str(item["id"])] = item
    bindings = dict(bindings or {})
    seen = {}
    for decision in decisions or []:
        choice = str(decision.get("choice") or "").strip().lower()
        if choice not in SLOT_CHOICES:
            continue
        printer_id = str(decision.get("printer_id") or "")
        slot = str(decision.get("slot") or "")
        spool_id = str(decision.get("spool_id") or "")
        current = bindings.get((printer_id, slot))
        if choice == "existing":
            spool = known_ids.get(spool_id)
            if spool is None:
                result["conflicts"].append(f"spool {spool_id} is not a known spool")
                continue
            result["shown"].append({
                "id": spool_id,
                "material": spool.get("material"),
                "colors": list(spool.get("colors") or []),
                "weight_g": spool.get("weight_g"),
                "printer_id": spool.get("printer_id"),
                "slot": spool.get("slot"),
            })
            owner = (str(spool.get("printer_id") or ""), str(spool.get("slot") or ""))
            if owner[0] and owner != (printer_id, slot):
                result["conflicts"].append(
                    f"spool {spool_id} is already on {owner[0]} slot {owner[1]}")
                continue
            if spool_id in seen:
                result["conflicts"].append(f"spool {spool_id} was chosen for two slots")
                continue
            seen[spool_id] = (printer_id, slot)
            if current and str(current) != spool_id and not decision.get("confirmed"):
                result["needs_confirmation"].append(
                    {"printer_id": printer_id, "slot": slot, "replaces": str(current)})
                continue
            result["changes"].append({"printer_id": printer_id, "slot": slot,
                                     "choice": "existing", "spool_id": spool_id})
        elif choice == "new":
            result["changes"].append({"printer_id": printer_id, "slot": slot, "choice": "new"})
        else:
            if current and not decision.get("confirmed"):
                result["needs_confirmation"].append(
                    {"printer_id": printer_id, "slot": slot, "replaces": str(current)})
                continue
            result["changes"].append({"printer_id": printer_id, "slot": slot, "choice": choice})
    result["ok"] = not result["conflicts"] and not result["needs_confirmation"]
    return result
