"""Per-printer readiness levels for setup, Discord and the Web UI (#2117, phase 1, slice 2).

One read-only view of what Print Handy knows about a printer, built on
:func:`print_handy.core.hardware_repair.readiness`. It keeps the levels apart instead of
folding them into one "ready":

1. registered: the printer is in the roster
2. connection: an address is configured (reachability is not probed here)
3. hardware record: absent, unreadable, interrupted, incomplete or complete
4. slice ready: every mandatory slice fact is recorded
5. live start ready: not checked here (the launch gates decide at start), except for one
   thing this install already knows: a start that was sent and never confirmed, which
   holds the printer and refuses every later start until it is settled (#2234)
6. confirmed execution: not checked here (no print is claimed from this view)

Levels 5 and 6 are listed as unknown on purpose: this view never touches a printer and never
claims what it did not observe. A held start is the exception, read from this install's own
launch database: it is reported as waiting while the listener can still settle it, and as
needing attention once it has outlived the start claim that the listener watches. Each missing
fact carries the one command that supplies it (a preview; add ``--apply`` to write). Nothing
here writes, so setup, Discord and the Web UI can call it freely and share the same words.

Operator command::

    python3 -m print_handy.core.printer_state readiness [--printer ID]
"""
from __future__ import annotations

import logging
import shlex

from . import hardware_repair as hr
from . import printer_state
from .nozzle import CANONICAL_NOZZLE_TYPES

logger = logging.getLogger(__name__)

OK = "ok"
MISSING = "missing"
UNKNOWN = "unknown"

_ADDRESS_KEYS = ("moonraker_url", "octoprint_url", "lan_host", "link_host", "host")
_VIEW_ADDRESS_KEYS = (("services", "moonraker_url"), ("services", "octoprint_url"),
                      ("bambu", "lan_host"), ("prusa", "link_host"),
                      ("elegoo_sdcp", "host"), ("flashforge_stock", "host"))
_MARKS = {OK: "✓", MISSING: "✗", UNKNOWN: "–"}
_LABELS = {
    "nozzle.diameter_mm": "Nozzle diameter",
    "nozzle.type": "Nozzle type",
    "bed_mm": "Bed size",
    "max_print_height_mm": "Max print height",
    "moonraker_url": "Moonraker URL",
    "axis_limits_mm": "Klipper axis limits",
}
_REPAIR = "python3 -m print_handy.core.printer_state repair"


def _command(printer_id, args, *, unreadable=False):
    parts = [_REPAIR, "--printer", shlex.quote(str(printer_id))]
    if unreadable:
        parts.append("--accept-unreadable")
    parts.append(args)
    return " ".join(parts)


def recovery_command(printer_id, key, *, has_moonraker=False, unreadable=False):
    """The one repair preview that supplies ``key`` for ``printer_id``. Add ``--apply`` to write."""
    if key == "nozzle.diameter_mm":
        args = "--from-printer" if has_moonraker else "--nozzle <mm>"
    elif key == "nozzle.type":
        args = "--nozzle-type <type>"
    elif key == "bed_mm":
        args = "--bed <x> <y>"
    elif key == "max_print_height_mm":
        args = "--height <mm>"
    elif key == "moonraker_url":
        args = ""
    elif key == "axis_limits_mm":
        args = "--from-printer"
    else:
        raise KeyError(key)
    return _command(printer_id, args, unreadable=unreadable).rstrip()


def _value_text(key, value):
    try:
        if key == "nozzle.diameter_mm":
            return f"{float(value):g} mm"
        if key == "bed_mm":
            return " x ".join(f"{float(v):g}" for v in value[:2]) + " mm"
        if key == "max_print_height_mm":
            return f"{float(value):g} mm"
        if key == "axis_limits_mm":
            return ", ".join(f"{axis.upper()} {float(value[axis][0]):g}..{float(value[axis][1]):g} mm"
                             for axis in ("x", "y", "z"))
        if key == "moonraker_url":
            return "configured"
    except (TypeError, ValueError):
        return str(value)
    return str(value)


def _level(key, label, status, detail, recovery=None):
    return {"key": key, "label": label, "status": status, "detail": detail, "recovery": recovery}


def _address(entry, view):
    """True when the printer has a configured address of any kind its connection uses.

    Checks the roster entry (the resolved entry carries the vendor keys flat: ``lan_host``,
    ``link_host``, ``host``) and the per-printer view's own sections, where the same address
    lives for Moonraker, OctoPrint, Bambu Lab, PrusaLink, Elegoo SDCP and stock FlashForge.
    """
    view = view or {}
    if any(entry.get(k) for k in _ADDRESS_KEYS):
        return True
    return any(_text((view.get(section) or {}).get(key)) for section, key in _VIEW_ADDRESS_KEYS)


def _text(value):
    return str(value or "").strip()


_RECONCILE = "python3 -m print_handy.core.model_job reconcile-launch"
# A held start is watched through its start claim, which the listener forgets after
# listener.start_claim_ttl_s. The listener's own orphaned-lease release waits at least this
# long as well (moonraker_event_listener.ORPHANED_LEASE_MIN_AGE_S), so the two agree on "stale".
_HELD_START_FLOOR_S = 600.0
_NOT_CHECKED = "not checked here; the start gates decide when a print is launched"


def _claim_window_s(view, data):
    from .. import settings
    for source in (view, data):
        try:
            return max(float(source["listener"]["start_claim_ttl_s"]), _HELD_START_FLOOR_S)
        except (KeyError, TypeError, ValueError):
            continue
    try:
        return max(float(settings.current()["listener"]["start_claim_ttl_s"]), _HELD_START_FLOOR_S)
    except (KeyError, TypeError, ValueError):
        return 1800.0


def _age_text(seconds):
    seconds = max(0, int(seconds))
    if seconds >= 2 * 86400:
        return f"{seconds // 86400} days"
    if seconds >= 2 * 3600:
        return f"{seconds // 3600} hours"
    return f"{max(1, seconds // 60)} min"


def held_start(printer_id, *, view=None, data=None, now=None):
    """A sent-but-unconfirmed start that holds this printer, or None. Read-only.

    ``{"file", "phase", "since", "age_s", "stale"}``. ``stale`` is True once the row has
    outlived the listener's start claim (or its age cannot be read): nothing may be watching
    it any more, and every later start is refused until it is settled. A ``leased`` row is a
    launch still deciding (nothing was sent) and is not reported. Never raises.
    """
    from . import launch_state
    try:
        row = launch_state.peek(printer_id, data)
    except Exception as exc:  # a view must not fail on an unreadable launch database
        logger.debug("readiness could not read the launch state of %s (%s: %s)",
                     printer_id, type(exc).__name__, exc)
        return None
    if not row or row.get("phase") not in ("submitting", "uncertain"):
        return None
    age = launch_state.lease_age_s(row, now)
    return {"file": _text(row.get("remote")) or "an unnamed file", "phase": row["phase"],
            "since": _text(row.get("updated_at") or row.get("leased_at")) or "an unknown time",
            "age_s": age, "stale": age is None or age >= _claim_window_s(view, data)}


def _live_start_level(printer_id, held):
    if not held:
        return _level("live_start", "Live start ready", UNKNOWN, _NOT_CHECKED)
    since = held["since"] if held["age_s"] is None else f"{held['since']}, {_age_text(held['age_s'])} ago"
    settle = f"{_RECONCILE} --printer {shlex.quote(str(printer_id))}"
    if held["stale"]:
        return _level(
            "live_start", "Live start ready", MISSING,
            f"a start of {held['file']} was sent and never confirmed ({since}); it holds this "
            "printer, so every new start is refused until it is settled",
            f"check the printer, then run `{settle} --started` or `{settle} --not-started`")
    return _level("live_start", "Live start ready", UNKNOWN,
                  f"a start of {held['file']} is waiting for the printer to confirm it ({since}); "
                  "it settles on its own when the printer shows that file or gives up on it")


def report(printer_id, *, data=None):
    """The readiness of one printer. Never raises and never writes."""
    from .. import printers, settings
    pid = str(printer_id)
    try:
        entry = settings.by_id(pid, data)
    except settings.SettingsError:  # an unknown id is a level, not a traceback
        return {"printer_id": pid, "name": pid, "model": None, "state": "unregistered",
                "slice_ready": False, "held_start": None, "facts": [], "calibration": None,
                "calibration_requirements": [], "next": [],
                "levels": [_level("registered", "Registered", MISSING,
                                  f"no printer with id {pid!r} is in the roster",
                                  "add it with `/print-handy add-printer` or the Printers page"),
                           _level("connection", "Connection", UNKNOWN, "not configured"),
                           _level("hardware", "Hardware record", UNKNOWN, "not read"),
                           _level("slice", "Slice ready", MISSING, "the printer is not registered"),
                           _level("live_start", "Live start ready", UNKNOWN, "not checked here"),
                           _level("execution", "Confirmed execution", UNKNOWN, "not checked here")]}
    model_key = entry.get("model")
    name = entry.get("name") or pid
    view = adapter = None
    try:
        view = settings.view_for(pid, data)
        adapter = printers.get(model_key, view)
    except Exception as exc:  # a calibration line is optional; the facts do not need an adapter
        logger.debug("readiness for %s has no adapter (%s: %s)", pid, type(exc).__name__, exc)
        adapter = None
    has_moonraker = bool(((view or {}).get("services") or {}).get("moonraker_url")
                         or entry.get("moonraker_url"))

    record_path = printer_state.state_path(pid, data=data)
    journal = record_path.with_name(record_path.name + ".repair-journal")
    state, note, record = hr.ABSENT, "", {}
    try:
        printer_state.refuse_stranded_record(record_path, data=data)
        read, _raw = hr._read(record_path)
        if read == hr.ABSENT:
            state = hr.ABSENT
        elif read == hr.CORRUPT:
            state = hr.CORRUPT
        else:
            record = read
            state = hr.READY if hr.classify(record_path, adapter=adapter) == hr.READY else hr.INCOMPLETE
    except Exception as exc:  # a stranded or unreadable location is reported, not raised
        state, note = hr.CORRUPT, f"the record could not be read ({type(exc).__name__}: {exc})"
    interrupted = journal.exists()
    if interrupted:
        state = hr.INTERRUPTED if state in (hr.READY, hr.INCOMPLETE) else state
    unreadable = state == hr.CORRUPT

    base = hr.readiness(record, adapter=adapter)
    facts, nexts = [], []
    for key, fact in base["facts"].items():
        row = {"key": key, "label": _LABELS[key], "status": fact["status"],
               "source": fact["source"], "recorded_at": fact["recorded_at"]}
        if fact["status"] == "missing":
            row["problem"] = fact["problem"]
            row["command"] = recovery_command(pid, key, has_moonraker=has_moonraker,
                                              unreadable=unreadable)
            nexts.append(row["command"])
        else:
            row["value"] = _value_text(key, fact["value"])
        facts.append(row)
    missing = [f for f in facts if f["status"] == "missing"]

    if interrupted:
        resume = _command(pid, "--rollback")
        hardware = _level("hardware", "Hardware record", MISSING,
                          "a previous repair did not finish",
                          f"run `{resume}` to restore the saved record, or repeat the same repair")
        nexts.insert(0, resume)
    elif state == hr.ABSENT:
        hardware = _level("hardware", "Hardware record", MISSING,
                          "no record yet; the first repair creates it and keeps nothing else")
    elif state == hr.CORRUPT:
        hardware = _level("hardware", "Hardware record", MISSING,
                          note or "the record is not readable JSON; the original is kept as a backup",
                          "repeat a repair with `--accept-unreadable` (commands below)")
    elif missing:
        hardware = _level("hardware", "Hardware record", MISSING,
                          f"incomplete: {len(missing)} of {len(facts)} facts missing")
    else:
        hardware = _level("hardware", "Hardware record", OK, "every mandatory fact is recorded")

    slice_ready = base["slice_ready"] and not interrupted and state not in (hr.ABSENT, hr.CORRUPT)
    if slice_ready:
        slicing = _level("slice", "Slice ready", OK, "every mandatory slice fact is recorded")
    else:
        why = ", ".join(f["key"] for f in missing) or hardware["detail"]
        slicing = _level("slice", "Slice ready", MISSING, f"blocked by: {why}")

    connection = (_level("connection", "Connection", UNKNOWN,
                         "address configured; reachability is not probed here")
                  if _address(entry, view) else
                  _level("connection", "Connection", MISSING, "no address is configured",
                         "set it on the Printers page or in the roster"))
    held = held_start(pid, view=view, data=data)
    levels = [_level("registered", "Registered", OK, f"in the roster as {model_key}"),
              connection, hardware, slicing, _live_start_level(pid, held),
              _level("execution", "Confirmed execution", UNKNOWN,
                     "not checked here; this view claims no print")]
    return {"printer_id": pid, "name": name, "model": model_key, "state": state,
            "slice_ready": slice_ready, "held_start": held, "levels": levels, "facts": facts,
            "calibration": base["calibration"],
            "calibration_requirements": base["calibration_requirements"], "next": nexts}


def for_roster(*, data=None):
    """One report per roster printer, in roster order."""
    from .. import settings
    return [report(entry["id"], data=data) for entry in settings.printers(data)]


def format_text(rep):
    """The report as plain text for chat and the terminal (the same words everywhere)."""
    head = rep["printer_id"] if rep["name"] == rep["printer_id"] else f"{rep['name']} ({rep['printer_id']})"
    lines = [f"Printer {head}"]
    for level in rep["levels"]:
        line = f"  {_MARKS[level['status']]} {level['label']}: {level['detail']}"
        if level["recovery"]:
            line += f" ({level['recovery']})"
        lines.append(line)
    for fact in rep["facts"]:
        if fact["status"] == "ok":
            lines.append(f"    {fact['label']}: {fact['value']} (source {fact['source']})")
        else:
            lines.append(f"    {fact['label']}: missing ({fact['problem']})")
            lines.append(f"      fix: `{fact['command']}`")
    for calibration in hr.calibration_requirements_of(rep):
        lines.append(f"    Calibration: {hr.calibration_text(calibration)}")
    return "\n".join(lines)


_FOOTER = ("Read-only: nothing was changed. Each fix command is a preview; add `--apply` to write it "
           f"(nozzle types: {', '.join(CANONICAL_NOZZLE_TYPES)}). Slot assignments are always kept.")


def text(reports):
    """Several reports with the one footer."""
    return "\n\n".join(format_text(r) for r in reports) + "\n\n" + _FOOTER


def reply(arg="", *, data=None):
    """The ``/print-handy readiness [printer]`` answer: every roster printer, or the one named."""
    from .. import settings
    ids = [entry["id"] for entry in settings.printers(data)]
    want = str(arg or "").strip()
    if want:
        match = [i for i in ids if i.casefold() == want.casefold()]
        if not match:
            return f"No printer with id `{want}`. Configured printers: {', '.join(ids) or 'none'}."
        ids = match
    return text([report(i, data=data) for i in ids])


def setup_next_steps(printer_ids=()):
    """What to check after setup writes the roster, as plain text (wizard and Discord setup).

    Setup writes configuration, not a hardware record, so there is nothing to read yet; this
    names the read-only check and the repair that supplies the nozzle, which comes from the
    printer (Moonraker) or from you, and whose type only ever comes from you. Nothing is guessed.
    """
    ids = [str(i) for i in printer_ids if i] or [None]
    lines = ["Next: see what each printer still needs before it can slice, then supply it "
             "(each repair is a preview; add --apply to write):"]
    for pid in ids:
        who = f" --printer {shlex.quote(pid)}" if pid else ""
        lines.append(f"  check:  python3 -m print_handy.core.printer_state readiness{who}")
        lines.append(f"  nozzle: {_REPAIR}{who} --nozzle <mm> --nozzle-type <type>")
        lines.append(f"          (on a Moonraker printer: {_REPAIR}{who} --from-printer --nozzle-type <type>)")
    lines.append("The same answer is in chat as `/print-handy readiness` and on the Printers page.")
    return "\n".join(lines)


def after_add_text(printer_id, *, data=None):
    """The readiness of a just-added printer, computed from its record (never assumed)."""
    rep = report(printer_id, data=data)
    return ("Readiness now:\n" + format_text(rep) + "\n" + _FOOTER)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="printer_state readiness",
                                 description="Show each printer's readiness levels and the command "
                                             "that supplies each missing fact. Read-only.")
    ap.add_argument("--printer", help="roster id (default: every printer)")
    a = ap.parse_args(argv)
    reports = [report(a.printer)] if a.printer else for_roster()
    print(text(reports))
    return 0 if reports and all(r["slice_ready"] for r in reports) else 2


__all__ = ["report", "for_roster", "format_text", "text", "reply", "recovery_command", "main",
           "held_start",
           "setup_next_steps", "after_add_text", "OK", "MISSING", "UNKNOWN"]
