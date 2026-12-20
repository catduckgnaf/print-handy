"""Full Klipper report for a cancelled print, posted to #3d-printer.

Read only: Moonraker object queries, the console history (gcode_store), and the tail of klippy.log.
Nothing here sends a command to the printer.
"""
from __future__ import annotations

import json
import re
import time
import urllib.request  # noqa: F401  (tests patch urllib.request.urlopen through this module)
from pathlib import Path
from typing import Any

from . import _config, state_file

BASE = _config.moonraker_url()
BOT_CANCEL = _config.state_file("PRINT_BOT_CANCEL_MARKER", "last_bot_cancel.json")
BOT_WINDOW_S = 120
QUERY = ("/printer/objects/query?webhooks&print_stats&virtual_sdcard=progress&extruder=temperature,target"
         "&heater_bed=temperature,target&toolhead=position,homed_axes&gcode_move=gcode_position")
NOISE = re.compile(r"^(ok|B:|T:|// Klipper state: Ready|echo:)", re.I)
# UI prompt traffic, not diagnostics (2026-11-05): ZMod/Klipper action prompts,
# RESPOND TYPE=command relays and the color-prompt macros a cancel replays.
PROMPT_NOISE = re.compile(
    r"action:prompt_|RESPOND\s+TYPE=command|\bMSG=\"?action:|\b(?:RUN_ZCOLOR|CHANGE_ZCOLOR|ZCOLOR\w*)\b"
    r"|^Reset colors\b|^echo\b|^M117\b", re.I)
# Lines that are really a warning or an error. Startup chatter (ADC_MAX, BUS_PINS_*, heater
# checks, remote method registration) never matches, so it is never shown as a warning.
ALARM = re.compile(r"^!!|\b(?:error|warning|exception|traceback)\b|shutdown|must home|timer too close|"
                   r"lost communication|nozzle hit|part detachment|thermal runaway|not heating at expected rate|"
                   r"adc out of range|heater \w+ not heating|move out of range|runout|"
                   r"\bfailed\b|\babort", re.I)
# A Klipper restart starts a new log session; what follows is the new boot's config dump.
RESTART = re.compile(r"^(?:Start printer at|Starting Klippy|=+ Config file =+|Restarting printer|"
                     r"Klippy logging started|Args: \[)", re.I)
STOP_MARK = re.compile(r"Transition to shutdown state|^!!|Exiting SD card print|cancel_print|CANCEL_PRINT", re.I)


def is_stop_mark(line: str) -> bool:
    """True if line records a genuine runtime stop event, excluding config declarations."""
    if line.startswith((" ", "\t")):
        return False
    s = line.strip()
    if not s or STARTUP.match(s) or s.startswith(("[", "#", ";")):
        return False
    if re.match(r"^[a-zA-Z0-9_]+\s*[:=]", s):
        return False
    return bool(STOP_MARK.search(s))
# The boot-time config dump and registration chatter: never a warning, whatever words it holds.
STARTUP = re.compile(r"^(?:MCU '[^']*' config:|Loaded MCU|Configured MCU|Starting heater checks|"
                     r"webhooks: registering|\[[^\]]+\]$|(?-i:[a-z_0-9]+ = )|#|Stats |Receive:|Sent |"
                     r"BUS_PINS_|Extruder max_extrude_ratio|mcu_awake)", re.I)
NO_WARNINGS = "No printer warnings recorded before the stop."


def _url(path: str) -> str:
    return _config.require(BASE, "services.moonraker_url") + path


def _get(path: str, timeout: float = 10) -> Any:
    from .. import moonraker
    with moonraker.open_url(_url(path), timeout=timeout, moonraker=True) as resp:
        raw = resp.read()
    return (json.loads(raw) if path.startswith(("/printer", "/server/gcode", "/server/history"))
            else raw.decode("utf-8", "replace"))


def _job_for(filename: str, job: dict[str, Any] | None) -> dict[str, Any] | None:
    """The finished history job for this print, or None.

    Moonraker writes the history record from print_stats as they were before
    the cancel macro reset them, so it keeps the real durations and filament
    after ZMod's cancel has zeroed the live print_stats and parked the head.
    A job still in progress, or one for a different file, is not this print.
    """
    if not isinstance(job, dict) or job.get("status") in (None, "in_progress"):
        return None
    name = str(job.get("filename") or "")
    want = str(filename or "")
    if want and name and name.rsplit("/", 1)[-1] != want.rsplit("/", 1)[-1]:
        return None
    return job


# Moonraker stamps the history job's end_time and the console store from the
# same host clock; the error that stops a print is logged before the job ends.
# One second absorbs rounding between the two records.
JOB_END_GRACE = 1.0


def _job_time(job: dict[str, Any] | None, key: str) -> float | None:
    """A history job's epoch timestamp (``start_time``/``end_time``), or None."""
    value = (job or {}).get(key)
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def mark_bot_cancel(now: float | None = None, printer_id: str | None = None) -> None:
    """Called by print_stop.cancel so the report can say who cancelled.

    The marker names the printer it was sent to (#1373 review): one install can
    run several printers, and a screen cancel on printer B within the window
    must not read as the bot's cancel of printer A.

    Each printer also keeps its own time under "printers" (#2036): with one
    slot, a second printer's cancel inside the window overwrote the first's,
    and the first printer's listener then force restarted it as a screen cancel.
    """
    at = time.time() if now is None else now
    if not printer_id:
        # The default printer's cancel arrives unnamed; unnamed counts for every printer.
        try:
            from .. import settings
            printer_id = settings.default_printer_id()
        except Exception:
            __import__("logging").getLogger(__name__).warning(
                "could not name the default printer for the bot cancel marker", exc_info=True)
    # Two printers cancelled at once must not each write a marker holding only their own
    # time, so the read, merge and write run under the shared state-file lock. A lock that
    # cannot be had in time still writes: a lost marker force restarts a printer the bot
    # cancelled. The write is atomic, so cancelled_by_bot reads without the lock.
    try:
        with state_file.locked(BOT_CANCEL):
            try:
                old = json.loads(BOT_CANCEL.read_text())
            except (OSError, ValueError):
                old = {}
            times = old.get("printers") if isinstance(old, dict) else None
            times = {pid: t for pid, t in (times if isinstance(times, dict) else {}).items()
                     if isinstance(t, (int, float)) and at - t < BOT_WINDOW_S}
            if printer_id:
                times[str(printer_id)] = at
            state_file.write_atomic(BOT_CANCEL, {"at": at, "printer_id": printer_id, "printers": times},
                                    indent=None)
    except OSError:
        __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)


def cancelled_by_bot(now: float | None = None) -> bool:
    now = time.time() if now is None else now
    try:
        marker = json.loads(BOT_CANCEL.read_text())
        if not now - float(marker.get("at", 0)) < BOT_WINDOW_S:
            return False
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    from .. import instance
    mine, theirs = instance.printer_id(), marker.get("printer_id")
    times = marker.get("printers")
    if mine and isinstance(times, dict) and isinstance(times.get(str(mine)), (int, float)):
        return now - times[str(mine)] < BOT_WINDOW_S
    # A marker for another printer is not this listener's cancel; an unnamed one
    # (a single-printer install, or an older marker) still counts.
    return not (mine and theirs and str(mine) != str(theirs))


def _hm(seconds: Any) -> str:
    try:
        s = int(float(seconds))
    except (TypeError, ValueError):
        return "unknown"
    return f"{s // 3600}h {s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m {s % 60:02d}s"


def _temp(obj: dict[str, Any]) -> str:
    t, tgt = obj.get("temperature"), obj.get("target")
    if t is None:
        return "unknown"
    return f"{t:.0f}°C" + (f" (target {tgt:.0f}°C)" if tgt else " (off)")


class ActionPrompt:
    """Incremental reader for Moonraker's action prompt response protocol.

    Only actual response lines count, never echoed RESPOND commands. A new
    prompt or prompt_end invalidates every previous choice.
    """

    def __init__(self):
        self.title = None
        self.commands = []
        self.shown = False

    def feed(self, response: str) -> list[str] | None:
        result = None
        for line in str(response).splitlines():
            line = line.removeprefix("// ").strip()
            if line.startswith("action:prompt_begin "):
                self.title = line[len("action:prompt_begin "):]
                self.commands = []
                self.shown = False
            elif line == "action:prompt_end":
                self.__init__()
                result = None
            elif self.title is not None:
                if line.startswith(("action:prompt_button ", "action:prompt_footer_button ")):
                    fields = line.split(" ", 1)[1].split("|")
                    if len(fields) >= 2:
                        self.commands.append(fields[1].strip())
                elif line == "action:prompt_show" and not self.shown:
                    self.shown = True
                    result = list(self.commands)
        return result


def prompt_noise(line: str) -> bool:
    """UI prompt traffic or echo chatter that says nothing about why a print stopped."""
    return bool(PROMPT_NOISE.search(line))


def console_lines(store: list[dict[str, Any]], since: float, limit: int = 8) -> list[str]:
    """Distinct, meaningful console lines since `since` (epoch), newest last.

    Drops the ok/temperature echo and UI prompt traffic (action:prompt_*, RESPOND
    TYPE=command relays, the ZMod color-prompt macros); keeps errors and real responses.
    """
    return [line for line, _ in console_entries(store, since, limit)]


def console_entries(store: list[dict[str, Any]], since: float, limit: int = 8,
                    until: float | None = None) -> list[tuple[str, bool]]:
    """``console_lines`` with Klipper's severity kept: ``(text, is_error)``, newest last.

    Klipper prefixes error responses with ``!!`` and informational ones with
    ``//``. The text is returned without that marker, so the flag is the only
    record of it; a line seen both ways counts as an error. ``until`` drops
    entries recorded after that time.
    """
    out: dict[str, bool] = {}
    for entry in store:
        stamp = float(entry.get("time") or 0)
        if stamp < since or (until is not None and stamp > until):
            continue
        for raw in str(entry.get("message") or "").splitlines():
            line = raw.lstrip("/! ").strip()
            if not line or NOISE.match(line) or prompt_noise(line):
                continue
            out[line] = out.get(line, False) or raw.lstrip().startswith("!!")
    return list(out.items())[-limit:]


def log_sessions(text: str) -> list[list[str]]:
    """The klippy.log tail split at each Klipper restart, oldest first."""
    sessions: list[list[str]] = [[]]
    for line in text.splitlines()[1:]:  # first line of a ranged read is usually partial
        line = line.rstrip()
        if RESTART.match(line.strip()) and sessions[-1]:
            sessions.append([])
        sessions[-1].append(line)
    return [s for s in sessions if s]


def stop_session(text: str) -> list[str]:
    """Lines of the log session the stop happened in, cut at the stop line.

    A printer restarted after the stop has a newer session holding only its startup
    config dump: the newest session with a stop marker wins, else the newest session.
    """
    sessions = log_sessions(text)
    if not sessions:
        return []
    chosen = next((s for s in reversed(sessions) if any(is_stop_mark(x) for x in s)), None)
    if chosen is None:
        # No stop in the tail. A tail that is one fresh boot (the printer restarted and the log
        # rolled over) has nothing from before the stop.
        if RESTART.match(sessions[-1][0].strip()):
            return []
        chosen = sessions[-1]
    last = max((i for i, x in enumerate(chosen) if is_stop_mark(x)), default=len(chosen) - 1)
    # Klipper prints its shutdown dump right after the transition line; keep a few lines of it.
    return chosen[: last + 4]


def log_alarms(text: str, limit: int = 6) -> list[str]:
    """Real warning or error lines from before the stop, deduplicated, newest last."""
    seen: list[str] = []
    for line in stop_session(text):
        line = line.strip()
        if line and ALARM.search(line) and not prompt_noise(line) and not STARTUP.match(line):
            line = line[:220]
            if line in seen:
                seen.remove(line)
            seen.append(line)
    return seen[-limit:]


# OpenCreator's print start refuses by cancelling after print_stats already
# reads printing, with info lines (not `!!` errors) on the console (findings
# comment on #1490, source-verified; the exact live text is a hardware check).
OPENCREATOR_START_REFUSALS = (
    ("Cancelling print: no filament detected in selected",
     "the printer refused the start: a tool the start checks had no filament"),
    ("Cancelling print: build plate not detected",
     "the printer refused the start: the build plate was not detected"),
    ("Print cancelled during print start",
     "the print was cancelled while the printer was still preparing it"),
)


def start_refusal(store: list[dict[str, Any]], since: float) -> str:
    """The OpenCreator start-phase refusal in the console since ``since``, or "".

    Read from the same console store the report reads. The line itself is
    kept, so a tool number the printer names stays visible.
    """
    for entry in reversed(store or []):
        if not isinstance(entry, dict) or float(entry.get("time") or 0) < since:
            continue
        for line in reversed(str(entry.get("message") or "").splitlines()):
            text = line.lstrip("/! ").strip()
            for prefix, meaning in OPENCREATOR_START_REFUSALS:
                if text.startswith(prefix):
                    return f"{meaning} (printer: {text[:160]})"
    return ""


def build(filename: str, status: dict[str, Any], store: list[dict[str, Any]], log_tail: str,
          *, by_bot: bool, now: float | None = None, job: dict[str, Any] | None = None,
          stop_reason: str = "", paused_first: bool = False) -> str:
    """The cancel report text.

    ``paused_first`` is True when the job sat paused when the cancel came. A
    fault that paused it (a filament jam, a runout) did not end it: the cancel
    did, so the headline says cancelled and the fault is named as the pause.
    """
    from . import print_alert_buttons as pab
    from .. import printers
    now = time.time() if now is None else now
    live_ps = status.get("print_stats") or {}
    job = _job_for(filename, job)
    # After a macro reset (state "standby") the live counters read zero and the
    # toolhead sits at the park position, so neither describes the cancelled print.
    reset = live_ps.get("state") == "standby"
    ps = dict(live_ps)
    if job:
        for key in ("print_duration", "total_duration", "filament_used"):
            if job.get(key) is not None:
                ps[key] = job[key]
    wh = status.get("webhooks") or {}
    info = ps.get("info") or {}
    who = "by the print bot (/print-stop or a button)" if by_bot else "from the printer screen or another client"
    since = now - max(float(ps.get("total_duration") or 0), 600) - 60
    # The matching Moonraker history job's start_time ties console entries to
    # this print, including a zero-duration failed start. With it, nothing from
    # before the job is shown or classified: an alarm from an earlier job or
    # idle activity says nothing about this stop. Without a job, the broad
    # window is kept for diagnostic display only and never classifies the stop.
    job_started = _job_time(job, "start_time")
    window = max(since, job_started) if job_started is not None else since
    entries = console_entries(store, window, limit=50)
    # Diagnostic context keeps the broad ALARM match, warnings included.
    console_errors = [line for line, _ in entries if ALARM.search(line)][-6:]
    # Only a Klipper error-level (`!!`) line from the current job establishes
    # that the printer stopped it; warnings and info text never do. An error
    # recorded after the job's end_time (another client, after the cancel)
    # came later than the stop and cannot have caused it.
    current_print_errors: list[str] = []
    if job_started is not None:
        job_ended = _job_time(job, "end_time")
        until = job_ended + JOB_END_GRACE if job_ended is not None else None
        current_print_errors = [line for line, is_error in console_entries(store, window, limit=50, until=until)
                                if is_error]
    printer_error = bool(current_print_errors) and not by_bot and not paused_first
    if printer_error:
        lines = ["**Stopped by a printer error.** " + printers.current().display_name + " report:"]
        lines.append("**Stop reason:** " + current_print_errors[-1])
    else:
        lines = [f"**Print cancelled {who}.** {printers.current().display_name} report:"]
        pause_cause = (current_print_errors[-1] if current_print_errors else stop_reason) if paused_first else ""
        if pause_cause:
            lines.append("**Paused earlier by the printer:** " + pause_cause)
        elif stop_reason:
            lines.append("**Stop reason:** " + stop_reason)
    where = []
    if info.get("current_layer") and info.get("total_layer"):
        where.append(f"layer {info['current_layer']}/{info['total_layer']}")
    prog = (status.get("virtual_sdcard") or {}).get("progress")
    if isinstance(prog, (int, float)) and prog:
        where.append(f"{prog * 100:.0f}% of the file")
    planned = ((job or {}).get("metadata") or {}).get("filament_total")
    if not where and isinstance(planned, (int, float)) and planned > 0 and ps.get("filament_used"):
        where.append(f"about {min(float(ps['filament_used']) / planned, 1) * 100:.0f}% of the planned filament")
    pos = (status.get("gcode_move") or {}).get("gcode_position") or (status.get("toolhead") or {}).get("position")
    if pos and len(pos) >= 3 and not reset:
        where.append(f"nozzle at Z={pos[2]:.2f} mm")
    lines.append("Stopped at: " + (", ".join(where) or "position unknown"))
    lines.append(f"Printed for {_hm(ps.get('print_duration'))} (job open {_hm(ps.get('total_duration'))}), "
                 f"{(ps.get('filament_used') or 0) / 1000:.2f} m filament used")
    lines.append(f"Nozzle {_temp(status.get('extruder') or {})}, bed {_temp(status.get('heater_bed') or {})}")
    klippy = wh.get("state") or "unknown"
    lines.append(f"{printers.current().firmware_name}: {klippy}" + (f", Moonraker job message: {ps['message']}" if ps.get("message") else ""))
    if klippy in ("shutdown", "error"):
        lines.append("**Why it stopped:** " + pab.explain(wh.get("state_message") or stop_reason or ""))
        lines.append(f"{printers.current().firmware_name} is still in an emergency stop. It needs one firmware restart (/print-reboot) "
                     "before it will accept anything else.")
    refusal = start_refusal(store, since)
    if refusal and not stop_reason:
        lines.insert(1, "**Stop reason:** " + refusal)
        stop_reason = refusal
    # The raw console tail is macro noise in a cancel post (#1648: SET_LED,
    # HYPERLAPSE, "Work completed"). Only console lines that read as errors
    # are shown; start-refusal detection above still reads the whole store.
    if console_errors:
        lines.append("Printer errors before the stop (console):\n```\n" + "\n".join(console_errors) + "\n```")
    alarms = log_alarms(log_tail)
    if alarms:
        lines.append("Printer warnings before the stop (klippy.log):\n```\n" + "\n".join(alarms) + "\n```")
    elif klippy == "ready" and not stop_reason and not console_errors:
        lines.append("No errors in the console or klippy.log. Looks like a plain manual cancel.")
    else:
        lines.append(NO_WARNINGS)
    text = "\n".join(lines)
    return text if len(text) <= 1990 else text[:1950].rsplit("\n", 1)[0] + "\n(report trimmed)\n```"


def report(filename: str, stop_reason: str = "", *, paused_first: bool = False) -> str:
    """Collect everything live and build the text. Each source fails independently."""
    status: dict[str, Any] = {}
    store: list[dict[str, Any]] = []
    tail = ""
    try:
        status = (_get(QUERY).get("result") or {}).get("status") or {}
    except Exception:
        __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    job: dict[str, Any] | None = None
    try:
        jobs = (_get("/server/history/list?limit=1&order=desc").get("result") or {}).get("jobs") or []
        job = jobs[0] if jobs else None
    except Exception:
        __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    try:
        store = (_get("/server/gcode_store?count=100").get("result") or {}).get("gcode_store") or []
    except Exception:
        __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    try:
        from .. import moonraker
        with moonraker.open_url(_url("/server/files/klippy.log"), timeout=15, moonraker=True,
                                headers={"Range": "bytes=-20000"}) as resp:
            tail = resp.read().decode("utf-8", "replace")
    except Exception:
        __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    text = build(filename, status, store, tail, by_bot=cancelled_by_bot(), job=job, stop_reason=stop_reason,
                 paused_first=paused_first)
    if not status:
        text += "\n(Couldn't read live printer state; report is partial.)"
    return text
