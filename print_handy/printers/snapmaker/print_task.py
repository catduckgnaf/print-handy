"""What a U1 must be told before a plain Moonraker start (#2328).

``/printer/print/start`` runs ``SDCARD_PRINT_FILE``, which sets nothing in the firmware's print task.
Without the head flags ``SM_PRINT_PREEXTRUDE_FILAMENT`` skips a head, and without bed leveling
``BED_MESH_CALIBRATE`` returns without probing. The firmware clears both when a print ends and refuses
to change them during one, so they are set here, between the upload and the start. Read from
Snapmaker/u1-klipper ec74215dee20 (2.2.0) and 7ac453b50fe6 (2.1.0), not tried on a printer.
"""
import logging

from ..base import StartSetup
from . import startup

logger = logging.getLogger(__name__)

USED_HEADS = "SET_PRINT_USED_EXTRUDERS"
PREFERENCES = "SET_PRINT_PREFERENCES"
UNSUPPORTED_NOTE = ("This printer's firmware has no setting Print Handy knows for priming every toolhead and "
                    "probing the bed, so neither could be confirmed. Watch the first layer.")
NO_HEAD_NOTE = "The file does not name its toolhead, so priming could not be confirmed. Watch the first layer."


def _task(status):
    task = status.get("print_task_config") if isinstance(status, dict) else None
    if not isinstance(task, dict) or not isinstance(task.get("extruders_used"), (list, tuple)) \
            or "auto_bed_leveling" not in task:
        return None
    return task


LEFT_FLAGGED = ("The toolhead flags sent for this print may still be set on the printer; the next print "
                "started through Print Handy sets them again.")


def _flagged(task):
    return [head for head, used in enumerate(task["extruders_used"]) if used]


def _named(tools):
    return ", ".join(str(tool + 1) for tool in tools) or "none"


def prepare(text, count, query, run_gcode):
    """Flag the heads ``text`` selects and turn the bed mesh on, then read both back.

    Returns a StartSetup: a note for the chat when the firmware cannot be told, and the undo for a start
    that is refused later, once head flags were written. Raises RuntimeError when
    the printer has the settings but does not report them as asked, or when a request fails after the
    head flags were written. The firmware has no command that clears the flags alone
    (``RESET_PRINT_TASK_CONFIG`` also clears the filament settings), so then the flags it had before are
    sent again when there were any, and the refusal says that flags may remain.
    """
    heads = startup.used_heads(text, count)
    status = query("gcode=commands&print_task_config")
    known = (status.get("gcode") or {}).get("commands") or {}
    before = _task(status)
    if before is None or USED_HEADS not in known or PREFERENCES not in known:
        return StartSetup(UNSUPPORTED_NOTE)
    if not heads:
        return StartSetup(_finish(heads, query, run_gcode))
    was = _flagged(before)
    try:
        # Inside the guard: a reply lost after the firmware applied the flags must reach the same recovery.
        _flag(heads, run_gcode)
        return StartSetup(_finish(heads, query, run_gcode), lambda: _undo(was, heads, query, run_gcode))
    except Exception as exc:
        reason = (" ".join(str(exc).split()) if isinstance(exc, RuntimeError)
                  else f"the request failed: {type(exc).__name__}")
        if was and was != heads:
            try:
                _flag(was, run_gcode)
            except Exception as again:  # the refusal below already says flags may remain
                logger.warning("could not send the earlier toolhead flags again: %r", again)
        raise RuntimeError(f"{reason}. {LEFT_FLAGGED}") from exc


def _flag(heads, run_gcode):
    run_gcode(f"{USED_HEADS} EXTRUDERS={','.join(str(head) for head in heads)}")


def _undo(was, heads, query, run_gcode):
    """Send the flags ``was`` again after a start with ``heads`` was refused; LEFT_FLAGGED if ours may remain.

    Only flags that still read as this start wrote them are replaced: a print run from the screen since
    then has cleared or replaced them, and those are not ours to change. Never raises.
    """
    if was == heads:
        return None
    try:
        if _flagged(_task(query("print_task_config"))) != heads:
            return None
        if was:
            _flag(was, run_gcode)
            if _flagged(_task(query("print_task_config"))) == was:
                return None
    except Exception as exc:  # unreadable, unreachable or refused by the firmware: the caller's refusal stands
        logger.warning("could not put the earlier toolhead flags back: %r", exc)
    return LEFT_FLAGGED


def _finish(heads, query, run_gcode):
    """Turn the bed mesh on and read the print task back against ``heads``."""
    run_gcode(f"{PREFERENCES} BED_LEVEL=1")
    task = _task(query("print_task_config"))
    if task is None:
        raise RuntimeError("its print settings could not be read back")
    flagged = _flagged(task)
    if heads and flagged != heads:
        raise RuntimeError(f"it reports toolheads {_named(flagged)} in use, but this print needs {_named(heads)}")
    if not heads and flagged:
        # The command takes at least one head, so flags an unsent start left behind cannot be cleared here.
        raise RuntimeError(f"it still has toolheads {_named(flagged)} flagged from an earlier start, and this "
                           "file names no toolhead to replace them with")
    if task["auto_bed_leveling"] is not True:
        raise RuntimeError("it did not turn the bed mesh on")
    return None if heads else NO_HEAD_NOTE
