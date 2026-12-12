"""Offer the next plate when the empty-bed check says the bed is clear (#621).

The offer does not start a print. On Discord it carries the existing
next-plate confirm button (``pbplate:go``), and that button runs
``print_next.start``. Dismiss (``pbplate:drop``) leaves the queue alone.
Telegram and Matrix have no buttons, so the offer names ``/print-next``,
which still asks before it starts. One offer per plate, and one "not clear"
note per plate. No camera verdict means no message.
"""
from __future__ import annotations

import json
import logging
import time

from . import _config

CHECK_S = 300


def confirm_components(aid: str, *, confirm_label: str, cancel_label: str) -> list[dict]:
    """The existing next-plate confirm, plus a dismiss that does not start."""
    return [{"type": 1, "components": [
        {"type": 2, "style": 3, "label": str(confirm_label)[:80],
         "custom_id": f"pbplate:go:{aid}"},
        {"type": 2, "style": 2, "label": str(cancel_label)[:80],
         "custom_id": f"pbplate:drop:{aid}"},
    ]}]


def _state_path():
    return _config.state_file("PRINT_HANDY_NEXT_PLATE_OFFER", "next_plate_offer.json")


def decide(label, verdict, *, said, plan_id) -> dict:
    """What to say for one observation. ``said`` is a set of actions already posted.

    ``verdict`` None means there is no camera result. That is not an empty bed.
    """
    if not label:
        return {"action": "none", "text": ""}
    if verdict is None:
        return {"action": "none", "text": ""}
    if verdict == "empty_idle":
        if "offer" in said:
            return {"action": "none", "text": ""}
        return {
            "action": "offer",
            "text": (f"Bed looks clear. Send {label}?\n"
                     f"Use `/print-next {plan_id}` to start it. Nothing starts until you confirm. "
                     "Ignore this to leave the queue alone."),
        }
    if "not_clear" in said:
        return {"action": "none", "text": ""}
    return {
        "action": "not_clear",
        "text": ("The bed does not look clear, so the next plate is not offered. "
                 f"Use `/print-next {plan_id}` when it is clear."),
    }


# Each printer keeps its own offer (#2036): {"printers": {printer_id: offer}}.
# Every printer's listener looks at its own bed, so a plate one printer
# finished is offered only on that printer's camera verdict, in its channel.
# A file written before this (one offer at the top level) is the default
# printer's: one store served the whole install then, read by every listener.
_BY_PRINTER = "printers"
_FIELDS = ("plan_id", "said", "checked_at")


def _default_id():
    """The default printer's id, or None (logged) when no roster resolves."""
    from .. import settings
    try:
        return str(settings.default_printer_id())
    except Exception:
        logging.getLogger(__name__).warning("next-plate offer: no default printer", exc_info=True)
        return None


def _owner(printer_id=None):
    """The printer an offer belongs to: the given one, this process's, else the default."""
    if printer_id:
        return str(printer_id)
    from .. import instance
    own = instance.printer_id()
    if own:
        return str(own)
    return _default_id()


def _is_default(owner):
    default = _default_id()
    return default is None or owner == default


def _load_all() -> dict:
    try:
        data = json.loads(_state_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _load(printer_id=None) -> dict:
    """One printer's offer record ({} when it has none)."""
    data = _load_all()
    owner = _owner(printer_id)
    named = data.get(_BY_PRINTER)
    if owner and isinstance(named, dict) and isinstance(named.get(owner), dict):
        return dict(named[owner])
    if (not owner or _is_default(owner)) and data.get("plan_id"):
        return {key: data[key] for key in _FIELDS if key in data}
    return {}


def _save(record: dict, printer_id=None) -> None:
    """Write one printer's offer record; other printers' records are kept."""
    from . import state_file
    path = _state_path()
    owner = _owner(printer_id)
    with state_file.locked(path):
        data = _load_all()
        named = data.get(_BY_PRINTER)
        named = dict(named) if isinstance(named, dict) else {}
        if not owner or _is_default(owner):
            # The top-level offer is the default printer's: this write replaces it.
            for key in _FIELDS:
                data.pop(key, None)
        if owner:
            if record:
                named[owner] = record
            else:
                named.pop(owner, None)
            data[_BY_PRINTER] = named
        else:
            data.update(record)
        path.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_atomic(path, data)


def remember(plan_id: str, printer_id=None) -> None:
    """A multi-plate job finished a plate and still has another queued.

    Every finished plate starts a fresh look, so each plate gets its own offer.
    The offer is this printer's (``printer_id``, else this process's printer).
    """
    _save({"plan_id": plan_id, "said": [], "checked_at": 0}, printer_id)


def clear(plan_id=None, printer_id=None) -> None:
    """Stop looking for the bed. Dismissing an offer ends the checks for this plate.

    With ``plan_id``, every printer's offer for that plan ends and other
    plans' offers stay (the bot, which serves no printer, dismisses by plan).
    Otherwise the given printer's offer, else this process's printer's.
    """
    if not plan_id:
        _save({}, printer_id)
        return
    owners = []
    data = _load_all()
    named = data.get(_BY_PRINTER)
    if isinstance(named, dict):
        owners = [owner for owner, row in named.items()
                  if isinstance(row, dict) and str(row.get("plan_id") or "") == str(plan_id)]
    if str(data.get("plan_id") or "") == str(plan_id):
        owners.append(_default_id())
    for owner in dict.fromkeys(owners):
        _save({}, owner)


def due(now=None, printer_id=None) -> bool:
    data = _load(printer_id)
    if not data.get("plan_id"):
        return False
    now = time.time() if now is None else now
    return now - float(data.get("checked_at") or 0) >= CHECK_S


def observe(verdict, now=None, printer_id=None) -> dict:
    """Apply one camera verdict to this printer's offer. Returns the offer choice. Starts nothing."""
    data = _load(printer_id)
    plan_id = data.get("plan_id")
    now = time.time() if now is None else now
    empty = {"action": "none", "text": "", "plan_id": "", "part_id": ""}
    if not plan_id:
        return empty
    data["checked_at"] = now
    label = ""
    part_id = ""
    try:
        from . import print_next
        from .print_records import remaining_plate_choices
        plan = print_next.load_plan(plan_id)
        parts = remaining_plate_choices(plan)
        if parts:
            part_id = str(parts[0]["id"])
            label = print_next.plate_choice_label(parts[0])
        else:
            data["plan_id"] = ""
    except Exception:
        label = ""
    said = set(data.get("said") or [])
    choice = decide(label, verdict, said=said, plan_id=str(plan_id))
    choice = {**choice, "plan_id": str(plan_id), "part_id": part_id}
    if choice["action"] != "none":
        said.add(choice["action"])
        data["said"] = sorted(said)
    _save(data, printer_id)
    return choice
