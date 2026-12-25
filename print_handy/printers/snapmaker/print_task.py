"""What a U1 must be told before a plain Moonraker start (#2328).

``/printer/print/start`` runs ``SDCARD_PRINT_FILE``, which sets nothing in the firmware's print task.
Without the head flags ``SM_PRINT_PREEXTRUDE_FILAMENT`` skips a head, and without bed leveling
``BED_MESH_CALIBRATE`` returns without probing. The firmware clears both when a print ends and refuses
to change them during one, so they are set here, between the upload and the start. Read from
Snapmaker/u1-klipper ec74215dee20 (2.2.0) and 7ac453b50fe6 (2.1.0), not tried on a printer.
"""
from . import startup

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


def prepare(text, count, query, run_gcode):
    """Flag the heads ``text`` selects and turn the bed mesh on, then read both back.

    Returns a note for the chat when the firmware cannot be told, else None. Raises RuntimeError when
    the printer has the settings but does not report them as asked.
    """
    heads = startup.used_heads(text, count)
    status = query("gcode=commands&print_task_config")
    known = (status.get("gcode") or {}).get("commands") or {}
    if _task(status) is None or USED_HEADS not in known or PREFERENCES not in known:
        return UNSUPPORTED_NOTE
    if heads:
        run_gcode(f"{USED_HEADS} EXTRUDERS={','.join(str(head) for head in heads)}")
    run_gcode(f"{PREFERENCES} BED_LEVEL=1")
    task = _task(query("print_task_config"))
    if task is None:
        raise RuntimeError("its print settings could not be read back")
    flagged = [head for head, used in enumerate(task["extruders_used"]) if used]

    def named(tools):
        return ", ".join(str(tool + 1) for tool in tools) or "none"
    if heads and flagged != heads:
        raise RuntimeError(f"it reports toolheads {named(flagged)} in use, but this print needs {named(heads)}")
    if not heads and flagged:
        # The command takes at least one head, so flags an unsent start left behind cannot be cleared here.
        raise RuntimeError(f"it still has toolheads {named(flagged)} flagged from an earlier start, and this "
                           "file names no toolhead to replace them with")
    if task["auto_bed_leveling"] is not True:
        raise RuntimeError("it did not turn the bed mesh on")
    return None if heads else NO_HEAD_NOTE
