"""Printer control for Discord: resume a paused print, print the last job again, force restart.

Backs the ``/print-resume``, ``/print-again`` and ``/print-reboot`` chat commands.
Rules learned the hard way (2026-10-10 desk stand):

* A Moonraker resume only works while Klipper is ready and the job is paused.
  After an emergency stop Klipper is shut down; the only live recovery is the
  Resume offer on the AD5X screen. Restarting firmware or rebooting wipes it,
  so nothing here restarts anything as part of a resume.
* "Print it again" means the exact archived job, resolved from local launch
  records. It never downloads from the printer and never re-slices.
* Every start goes through ``print_handy.core.model_job print-now`` via ``print_next.start``.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import secrets
import threading
import subprocess
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

from .. import moonraker, settings
from ..core import fuzzy, print_name, projects
from . import _config
from . import state_file
from ._suppress import repeated_failure

BASE = _config.moonraker_url()
ARCHIVE = _config.archive_dir()
PRINT_NUMBERS = _config.state_file("PRINT_NUMBERS_STATE", "print_numbers.json")
REPRINT_QUEUE_ENV = "REPRINT_QUEUE_STATE"
MAX_COPIES = 20

RESUME_LABEL = "Resume print now"
KEEP_LABEL = "Keep paused"
AGAIN_LABEL = "Print again · bed is clear"
AGAIN_CANCEL_LABEL = "Cancel"
# Beside the exact reprint: prepare the job's saved model again, choosing
# the printer and colors in the normal intake.
AGAIN_RESLICE_LABEL = "Re-slice · pick printer and colors"
REBOOT_LABEL = "Force restart printer now"
CANCEL_REBOOT_LABEL = "Cancel restart"


def _lock_for(printer_id: str | None = None):
    """The interprocess control lock for one printer (P1-33).

    Shared with every other process acting on the same printer — the
    standalone ph-purge / ph-load-slot CLIs, the nozzle-change flow and
    model_job.print_now — through a flock file in the printer's state dir
    (print_handy.core.control_lock). The state dir and the default
    printer's identity resolve through _config, like every other path
    here, so an override install and the live install agree on the file.
    """
    from .. import settings
    from ..core import control_lock as _cl

    key = printer_id or settings.default_printer_id(_config.cfg())
    return _cl.control_lock(key, state_dir=_config.state_dir())


_CONTROL_LOCK = _lock_for()
# Profile name -> (hot C, cold C), from [cold_pull] in the home configuration.
COLD_PULL_PROFILES = {name: (int(pair[0]), int(pair[1])) for name, pair in _config.cfg()["cold_pull"].items()}


def _adapter_for(printer_id: str | None):
    """The configured printer's adapter, or one roster entry's adapter bound to its own view (#335)."""
    from print_handy import printers
    if not printer_id:
        return printers.current()
    from print_handy import settings
    return printers.get(settings.by_id(printer_id)["model"], settings.view_for(printer_id))


def _base_for(printer_id: str | None) -> str:
    """The Moonraker base URL for a roster printer (#335); the configured one when printer_id is None."""
    if not printer_id:
        return BASE
    from print_handy import settings
    return str(settings.view_for(printer_id)["services"]["moonraker_url"])


def native_detail(printer_id: str | None = None) -> dict[str, Any]:
    """One printer's native-screen status, read as that printer (#2230).

    The native read resolves its adapter, credentials file and status port
    through printers.current() and settings.current(), which name the default
    printer outside a scope. A routed restart therefore asked the routed
    printer's host with the default printer's native code and credentials,
    and a routed native printer behind a default one without a native screen
    could never be read at all. Inside the routed printer's scope both reads
    are its own; a printer with no native screen raises, as it does when it
    is the only printer. No id is the default printer, unchanged.
    """
    from print_handy.core import printer_state
    from ..jobs.filament import read_stock_detail
    with settings.printer_scope(printer_id):
        return read_stock_detail(printer_state.load(printer_id))


def firmware_name(printer_id: str | None = None) -> str:
    """Configured firmware name for short user-facing status messages."""
    return _adapter_for(printer_id).firmware_name


def display_name(printer_id: str | None = None) -> str:
    """Configured printer name for short user-facing status messages."""
    return _adapter_for(printer_id).display_name


def cold_pull_allowed(temp: int, cold: int) -> bool:
    """A configured (hot, cold) pair, or the one-time PLA retry at cold + 5 C."""
    allowed = set(COLD_PULL_PROFILES.values())
    if 'pla_trial' in COLD_PULL_PROFILES:
        hot, base_cold = COLD_PULL_PROFILES['pla_trial']
        allowed.add((hot, base_cold + 5))
    return (temp, cold) in allowed


def coldpull(temp: int, cold: int, *, confirmed_at: float, gcode_sender=None, reader=None,
             printer_id: str | None = None) -> tuple[bool, str]:
    """Run one operator-confirmed cold pull, fail-closed on fresh state and readback."""
    if not cold_pull_allowed(temp, cold):
        return False, 'Refused: unsupported cold-pull temperatures.'
    if time.time() - float(confirmed_at) > 300 or float(confirmed_at) > time.time() + 2:
        return False, 'Refused: confirmation expired. Nothing sent.'
    lock = _lock_for(printer_id)
    if not lock.acquire(blocking=False):
        return False, 'Refused: another printer control action is in flight. Nothing sent.'
    try:
        if reader:
            st = reader()
        else:
            data = _send('/printer/objects/query?print_stats&filament_switch_sensor%20head_switch_sensor&extruder',
                         printer_id=printer_id)
            st = ((data.get('result') or {}).get('status') or {})
        job_state = ((st.get('print_stats') or {}).get('state') or 'unknown').casefold()
        sensor = (st.get('filament_switch_sensor head_switch_sensor') or {}).get('filament_detected')
        if job_state in {'printing', 'paused'}:
            return False, f'Refused: printer is {job_state}. Nothing sent.'
        if job_state not in {'standby', 'complete', 'cancelled', 'error'}:
            return False, f'Refused: printer state is {job_state}. Nothing sent.'
        if sensor is not True:
            return False, 'Refused: no filament at the head sensor. Load filament on the screen first. Nothing sent.'
        script = f'_COLDPULL_LOAD_MATERIAL T=0 TEMP={int(temp)} COLD={int(cold)}'
        if gcode_sender:
            gcode_sender(script)
            after = reader() if reader else {}
        else:
            _send('/printer/gcode/script', method='POST', data={'script': script}, timeout=600,
                  printer_id=printer_id)
            after = ((_send('/printer/objects/query?extruder', printer_id=printer_id).get('result') or {}).get('status') or {})
        extruder = after.get('extruder') or {}
        target = extruder.get('target')
        if target != 0:
            return False, f'Cold pull command returned, but heater target readback is {target!r}, not 0. Check the printer; do not retry.'
        return True, 'Cold pull finished; heater target is 0.'
    finally:
        lock.release()


INTERRUPTED_HINT = ("If the printer screen offers Resume, tap it there. Don't restart the printer first: "
                    "a restart wipes the screen's resume. To start over from the beginning instead, "
                    "clear the bed and type /print-again.")


def _call(path: str, method: str = "GET", data: dict[str, Any] | None = None, timeout: float = 10,
          base: str | None = None) -> dict[str, Any]:
    body = data
    if body is None and method == "POST":
        body = b""
    return moonraker.moonraker_json(
        _config.require(BASE if base is None else base, "services.moonraker_url"),
        path, method=method, data=body, timeout=timeout)


def _send(path: str, method: str = "GET", data: dict[str, Any] | None = None, timeout: float = 10,
          printer_id: str | None = None) -> dict[str, Any]:
    """_call against one printer's Moonraker; the no-printer call shape is unchanged."""
    if printer_id:
        return _call(path, method=method, data=data, timeout=timeout, base=_base_for(printer_id))
    if data is None:
        return _call(path, method=method, timeout=timeout)
    return _call(path, method=method, data=data, timeout=timeout)


def print_hours(printer_id: str | None = None) -> float:
    """One printer's lifetime print time in hours, from Moonraker's history totals.

    Moonraker nests the totals under ``job_totals`` and reports seconds
    (``total_print_time`` is time spent printing, ``total_time`` includes
    pauses). Every reader used to look one level too high, so the hours were
    always missing: maintenance logging raised and the reminder loop saw 0.
    A flat result is still read. Raises when no total is reported, so a
    caller can say the hours are unknown instead of showing zero.
    """
    path = "/server/history/totals"
    payload = _send(path, printer_id=printer_id) if printer_id else _call(path)
    result = payload.get("result") or {}
    totals = result.get("job_totals") if isinstance(result.get("job_totals"), dict) else result
    for key in ("total_print_time", "total_time", "print_time"):
        if totals.get(key) is not None:
            return float(totals[key]) / 3600.0
    raise RuntimeError("Moonraker history totals reported no print time")


def status(printer_id: str | None = None) -> dict[str, Any]:
    """Moonraker job state plus Klipper host state (ready, shutdown, error, startup).

    An auth failure is the caller's to handle (``resume`` refuses on it),
    so it is re-raised, never masked as an unknown state (#1587). When
    the job query fails for another reason, the /server/info fallback
    still reports the Klipper host state. ``unreachable`` — a state
    distinct from ``unknown`` — is returned only when the fallback also
    fails to connect; a fallback that Moonraker answers with an HTTP
    error, or that fails any other way, surfaces that error instead of
    being masked as a connection failure.
    """
    try:
        data = _send("/printer/objects/query?print_stats&virtual_sdcard=progress&webhooks",
                     printer_id=printer_id)
    except moonraker.MoonrakerAuthError:
        raise
    except Exception:
        try:
            info = (_send("/server/info", printer_id=printer_id).get("result") or {})
        except moonraker.MoonrakerAuthError:
            raise
        except urllib.error.HTTPError:
            raise  # Moonraker answered with an error: surface it, never mask it
        except (urllib.error.URLError, OSError, TimeoutError):
            return {"state": "unreachable", "klippy": "unknown", "filename": "",
                    "layer": None, "total_layer": None, "progress": None, "print_duration": None}
        return {"state": "unknown", "klippy": str(info.get("klippy_state") or "unknown"), "filename": "",
                "layer": None, "total_layer": None, "progress": None, "print_duration": None}
    s = (data.get("result") or {}).get("status") or {}
    ps = s.get("print_stats") or {}
    info = ps.get("info") or {}
    return {
        "state": str(ps.get("state") or "unknown"),
        "klippy": str((s.get("webhooks") or {}).get("state") or "unknown"),
        "filename": ps.get("filename") or "",
        "layer": info.get("current_layer"),
        "total_layer": info.get("total_layer"),
        "progress": (s.get("virtual_sdcard") or {}).get("progress"),
        "print_duration": ps.get("print_duration"),
    }


def where_text(st: dict[str, Any]) -> str:
    bits = []
    if st.get("layer") and st.get("total_layer"):
        bits.append(f"layer {st['layer']}/{st['total_layer']}")
    if isinstance(st.get("progress"), (int, float)) and st["progress"]:
        bits.append(f"{st['progress'] * 100:.0f}% done")
    return ", ".join(bits)


def resumable(st: dict[str, Any]) -> bool:
    return st.get("klippy") == "ready" and st.get("state") == "paused"


def not_resumable_text(st: dict[str, Any]) -> str:
    """Plain answer when Discord cannot resume. Never suggests a restart."""
    if st.get("state") == "printing":
        return "Nothing to resume: it's already printing. Nothing sent."
    if st.get("klippy") != "ready":
        return f"The printer's controller is {st.get('klippy')}, so I can't resume from here. Nothing sent.\n{INTERRUPTED_HINT}"
    return f"Nothing paused to resume (printer is {st.get('state')}). Nothing sent.\n{INTERRUPTED_HINT}"


HEAD_EMPTY_TEXT = (
    "The toolhead filament sensor still reads empty, so filament has not reached the head. "
    "Resuming now would only pause again. Feed the filament at the printer until it reaches "
    "the toolhead, then tap Resume. Nothing sent."
)


def head_switch_sensors(objects: Any) -> list[str]:
    """Switch sensors that sit at the toolhead: named ``head`` when any are, else all on a one-extruder printer.

    Motion sensors are left out: they read empty whenever filament is not
    moving, which is always the case while paused.
    """
    if not isinstance(objects, list):
        return []
    switches = [o for o in objects if isinstance(o, str) and o.startswith("filament_switch_sensor ")]
    head = [o for o in switches if "head" in o.split(" ", 1)[1].lower()]
    if head:
        return head
    multi = any(isinstance(o, str) and re.fullmatch(r"extruder\d+", o) for o in objects)
    return [] if multi else switches


def active_head_sensors(names: list[str], active: Any) -> list[str]:
    """The head sensors that belong to the active extruder on a multi-extruder printer.

    A sensor belongs to a tool when the extruder name is a whole token of its
    suffix ("head_extruder1" -> extruder1), so "extruder1" never matches the
    "extruder" tool. An idle tool's empty sensor must not block a resume
    (review of #878; same rule as moonraker_event_listener.head_sensor_from_status).
    """
    if not isinstance(active, str) or not active:
        return []
    def tokens(name: str) -> set[str]:
        return {t for t in re.split(r"[^0-9A-Za-z]+", name.split(" ", 1)[-1].replace("head", " ")) if t}
    return [n for n in names if active in tokens(n)]


def _adapter_head_sensors(printer_id: str | None, objects: Any) -> dict[str, list[str]] | None:
    """{extruder: sensor names that exist} from an adapter that names its own, else None.

    OpenCreator (#1490) names each toolhead's sensor itself. Other adapters
    define no ``head_filament_sensors`` and keep the name-based selection.
    """
    try:
        adapter = _adapter_for(printer_id)
    except Exception as exc:
        # No adapter: the name-based selection decides, as before this existed.
        __import__("logging").getLogger(__name__).warning(
            "resume guard: printer adapter unavailable, using sensor names: %r", exc)
        return None
    named = getattr(adapter, "head_filament_sensors", None)
    if not callable(named) or not isinstance(objects, list):
        return None
    listed = set(o for o in objects if isinstance(o, str))
    return {tool: [n for n in names if n in listed] for tool, names in named().items()}


def head_filament_loaded(printer_id: str | None = None) -> bool | None:
    """False when an enabled toolhead switch sensor reads empty; True when all read loaded; None when unknown.

    Read only. 2026-11-04: three resumes were sent while the head sensor
    still read empty after a runout, and each one paused again at once.
    """
    try:
        listing = _send("/printer/objects/list", printer_id=printer_id)
        objects = (listing.get("result") or {}).get("objects")
        by_tool = _adapter_head_sensors(printer_id, objects)
        names = (sorted({n for found in by_tool.values() for n in found}) if by_tool is not None
                 else head_switch_sensors(objects))
        if not names:
            return None
        multi = isinstance(objects, list) and any(
            isinstance(o, str) and re.fullmatch(r"extruder\d+", o) for o in objects)
        query = "&".join(urllib.parse.quote(n, safe="") for n in names + (["toolhead"] if multi else []))
        data = _send(f"/printer/objects/query?{query}", printer_id=printer_id)
        st = (data.get("result") or {}).get("status") or {}
    except Exception:
        return None
    if multi:
        active = (st.get("toolhead") or {}).get("extruder")
        names = ((by_tool.get(active) or []) if by_tool is not None and isinstance(active, str)
                 else [] if by_tool is not None else active_head_sensors(names, active))
        if not names:
            return None  # the active tool's sensor is unknown: do not block on another tool's
    readings = [s.get("filament_detected") for s in (st.get(n) for n in names)
                if isinstance(s, dict) and s.get("enabled") is True
                and isinstance(s.get("filament_detected"), bool)]
    if not readings:
        return None
    return all(readings)


def resume(expected_filename: str = "", wait_s: float = 20, poll_s: float = 1.0,
           printer_id: str | None = None, *, status_guard=None) -> tuple[bool, str]:
    """One Moonraker resume for the confirmed paused file, then read back. Never retried.

    Refused without sending when the toolhead filament sensor reads empty.
    An unreadable sensor does not block the resume.
    """
    try:
        before = status(printer_id)
    except moonraker.MoonrakerAuthError as exc:
        return False, f"{exc} Nothing sent."
    if not resumable(before):
        return False, not_resumable_text(before)
    if expected_filename and before["filename"] and before["filename"] != expected_filename:
        return False, "A different print is paused than the one you confirmed. Nothing sent."
    if status_guard and (refusal := status_guard(before)):
        return False, refusal
    if head_filament_loaded(printer_id) is False:
        return False, HEAD_EMPTY_TEXT
    from .print_stop import NO_REPLY_WAIT_S, post_print_command, send_once_and_read_back
    replied = [True]

    def _send_resume():
        replied[0] = post_print_command(_send, "/printer/print/resume", printer_id=printer_id)
        return replied[0]

    try:
        _took, after = send_once_and_read_back(
            _send_resume, lambda: status(printer_id), "printing", wait_s, poll_s)
    except moonraker.MoonrakerAuthError as exc:
        return False, f"{exc} The resume was not sent."
    replied = replied[0]
    if not replied:
        wait_s = max(wait_s, NO_REPLY_WAIT_S)
    after = after or before
    if after["state"] == "printing":
        where = where_text(after)
        return True, f"Resumed. Printer now reports printing{', ' + where if where else ''}."
    # #837: the resume was sent but never took, so this is not a success —
    # callers that trust the boolean (alert buttons, /print-resume) must
    # not report a resumed print while the printer still reports paused.
    if not replied:
        return False, (f"Resume sent. The printer has not answered and still reports {after['state']} "
                       f"after {wait_s:.0f}s. Check the printer screen. Not retrying.")
    return False, f"Resume sent, but the printer still reports {after['state']} after {wait_s:.0f}s. Check the printer screen. Not retrying."


def _artifact_for(record: Path) -> Path:
    """plate_1.launch.json / plate_1.upload.json -> plate_1.gcode in the same folder."""
    return record.with_name(record.name.split(".", 1)[0] + ".gcode")


def _job_for(artifact: Path, archive: Path) -> Path | None:
    for parent in artifact.parents:
        if parent == archive or not parent.is_relative_to(archive):
            return None
        if (parent / "JOB.json").is_file():
            return parent / "JOB.json"
    return None


def _current_artifacts(job: dict[str, Any]) -> set[Path]:
    known = {Path(str(job["gcode"])).resolve()} if job.get("gcode") else set()
    known |= {Path(str(r["gcode"])).resolve() for r in job.get("derived_plates") or []
              if isinstance(r, dict) and r.get("gcode")}
    return known


AGAIN_LIST_LIMIT = 10


def _launch_records(archive: Path) -> list[Path]:
    records = [p for pat in ("*/sliced/*/*/*.launch.json", "*/sliced/*/*/*.upload.json") for p in archive.glob(pat)]
    return sorted(records, key=lambda p: p.stat().st_mtime, reverse=True)


def printed_jobs(archive: Path | None = None, numbers_path: Path | None = None) -> list[dict[str, Any]]:
    # Refusing this list loses nothing: a launch it has not numbered yet is numbered by the next one.
    with _RegistryLock(numbers_path, limit_thread_wait=True):
        return _printed_jobs_locked(archive, numbers_path)


def _printed_jobs_locked(archive: Path | None = None, numbers_path: Path | None = None) -> list[dict[str, Any]]:
    """Archived prints that were actually sent to the printer, most recent first.

    One row per PRINT (launch), not per job: printing the same job again is a
    new print with its own permanent number. Numbers are assigned oldest
    launch first and never reused or renumbered. A job's first print keeps
    the number the pre-launch-numbering registry gave it, so old numbers and
    'print 84' lookups keep resolving to the same job. Only writes the number
    registry, and only when a launch is seen for the first time.
    """
    archive = (archive or ARCHIVE).resolve()
    # Group the launch records by artifact: a launch and its upload record are
    # two files for one print, while a later reprint of the same artifact
    # rewrites those same files (only its newest launch survives on disk —
    # earlier launches of it survive as registry launch entries, below).
    groups: dict[str, dict[str, Any]] = {}
    for record in _launch_records(archive):
        artifact = _artifact_for(record).resolve()
        job_path = _job_for(artifact, archive)
        if job_path is None:
            continue
        mtime = record.stat().st_mtime
        group = groups.get(str(artifact))
        if group is None:
            groups[str(artifact)] = {"job_json": job_path, "record": record,
                                     "launched_at": mtime, "artifact": str(artifact)}
        else:
            group["launched_at"] = max(group["launched_at"], mtime)
            if mtime >= group["record"].stat().st_mtime:
                group["record"] = record
    if not groups:
        return []
    registry = _load_number_registry(numbers_path)
    launches: list[dict[str, Any]] = registry["launches"]
    dirty = False
    # A number converted from the old first-print map has no artifact and no
    # time: it belongs to the job's earliest surviving launch group.
    for entry in launches:
        if entry["artifact"] or entry["at"]:
            continue
        job_groups = sorted((g for g in groups.values() if str(g["job_json"]) == entry["job"]),
                            key=lambda g: (g["launched_at"], g["artifact"]))
        if not job_groups:
            continue
        first = job_groups[0]
        entry["artifact"], entry["at"] = first["artifact"], first["launched_at"]
        dirty = True
    # Number every surviving launch group, oldest first. A group matches the
    # newest launch entry for its artifact when the entry was minted around
    # the launch (minting happens seconds before or after the record lands);
    # a group newer than every entry for its artifact is a launch nobody
    # minted (printer screen, family path) and gets the next number.
    next_number = max((e["number"] for e in launches), default=0) + 1
    group_number: dict[str, int] = {}
    used_entries: set[int] = set()
    for group in sorted(groups.values(), key=lambda g: (g["launched_at"], g["artifact"])):
        # An entry names this group when it was minted for the same artifact,
        # or — for mints that did not record an artifact — for the same job at
        # the same time. Each entry can name only one group.
        entries = sorted((e for e in launches
                          if e["number"] not in used_entries
                          and (e.get("artifact") == group["artifact"]
                               or (not e.get("artifact") and e.get("job") == str(group["job_json"])))),
                         key=lambda e: e["at"])
        matched = entries[-1] if entries and entries[-1]["at"] >= group["launched_at"] - LAUNCH_MATCH_WINDOW_S else None
        if matched is not None:
            group_number[group["artifact"]] = matched["number"]
            used_entries.add(matched["number"])
            continue
        entry = {"number": next_number, "job": str(group["job_json"]),
                 "artifact": group["artifact"], "at": group["launched_at"],
                 # Discovered, not minted: nobody hashed its bytes when it ran, and a file
                 # time cannot prove they are unchanged, so it is never repeated as exact.
                 "gcode_sha256": GCODE_HASH_UNAVAILABLE}
        discovered_printer = _discovered_printer(group)
        if discovered_printer:
            entry["printer_id"] = discovered_printer
        next_number += 1
        launches.append(entry)
        group_number[group["artifact"]] = entry["number"]
        dirty = True
    if dirty:
        _save_number_registry(registry, numbers_path)

    def title_of(job_path: Path) -> str:
        try:
            job = json.loads(job_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            job = None
        title = job.get("title") if isinstance(job, dict) else None
        return str(title or job_path.parent.name)

    by_number = {e["number"]: e for e in launches}

    def facts_of(number: int, artifact: str) -> dict[str, Any]:
        # The print's own artifact, printer and hash, as recorded for it.
        entry = by_number.get(number) or {}
        return {"artifact": entry.get("artifact") or artifact,
                "printer_id": entry.get("printer_id"),
                "gcode_sha256": entry.get("gcode_sha256")}

    rows: list[dict[str, Any]] = []
    matched_numbers: set[int] = set()
    for group in groups.values():
        number = group_number[group["artifact"]]
        matched_numbers.add(number)
        rows.append({"title": title_of(group["job_json"]), "job_json": group["job_json"],
                     "record": group["record"], "launched_at": group["launched_at"],
                     "index": number, **facts_of(number, group["artifact"])})
    # Earlier launches of an artifact whose record file was later rewritten
    # by a reprint: still real prints with their own numbers. Their reprint
    # target is the same job/artifact, reached through its surviving record.
    for entry in launches:
        if entry["number"] in matched_numbers:
            continue
        group = groups.get(str(entry.get("artifact") or ""))
        job_path = Path(str(entry.get("job") or ""))
        if group is None and job_path:
            job_groups = [g for g in groups.values() if str(g["job_json"]) == str(job_path)]
            group = max(job_groups, key=lambda g: g["launched_at"]) if job_groups else None
        if group is None or not job_path.is_file():
            continue
        matched_numbers.add(entry["number"])
        rows.append({"title": title_of(job_path), "job_json": job_path,
                     "record": group["record"], "launched_at": float(entry["at"]),
                     "index": entry["number"], **facts_of(entry["number"], group["artifact"])})
    rows.sort(key=lambda r: (-r["launched_at"], -r["index"]))
    return rows


def _discovered_printer(group: dict[str, Any]) -> str | None:
    """The printer of a launch nobody minted, when it can still be known.

    Only while the launched artifact is still its job's current slice: then
    the job's printer is the printer that slice was made for. After a
    re-slice the job may name another printer, so nothing is recorded.
    """
    try:
        job = json.loads(Path(group["job_json"]).read_text(encoding="utf-8"))
        if not isinstance(job, dict) or Path(group["artifact"]).resolve() not in _current_artifacts(job):
            return None
    except Exception as exc:
        __import__("logging").getLogger(__name__).debug("discovered launch printer unknown: %s", exc)
        return None
    return _job_printer_of(group["job_json"])


# A launch entry minted at start time and the launch record file for the same
# print land seconds apart (the record is written just before the mint on the
# generic path, just after it on the mapped path). An entry this close to a
# surviving record group is that group's launch; anything older is history.
LAUNCH_MATCH_WINDOW_S = 3600.0


class _RegistryLock:
    """Serialize every read-modify-write of the print-number registry.

    Each printer starts prints from its own print-now process, and the bot
    renders /print-again lists in another: without a lock two starts at once
    can mint the same number, and a list written over a start drops that
    start's launch entry. The shared state-file lock (#1585,
    ``state_file.locked``) provides the O_EXCL lock file (cross-process)
    plus the thread lock, re-entrant per thread, since printed_jobs() calls
    assign_print_numbers() while holding it. A lock file older than a minute
    belongs to a crashed holder and is broken; a lock that cannot be had in
    ``wait_s`` raises TimeoutError, as this lock always has. Only a reader sets
    ``limit_thread_wait`` (state_file.py): a start whose mint is refused goes
    out without its print number, so a mint waits its turn.
    """

    def __init__(self, numbers_path: Path | None = None, wait_s: float = 10.0, stale_s: float = 60.0,
                 limit_thread_wait: bool = False):
        self._path = Path(numbers_path or PRINT_NUMBERS)
        self.lock = self._path.with_suffix(self._path.suffix + ".lock")
        self.key = str(self.lock.resolve())
        self.wait_s, self.stale_s = wait_s, stale_s
        self.limit_thread_wait = limit_thread_wait
        self._stack: list = []

    def __enter__(self):
        cm = state_file.locked(self._path, lock_path=self.lock, wait_s=self.wait_s,
                               stale_s=self.stale_s, raise_on_timeout=True,
                               limit_thread_wait=self.limit_thread_wait)
        cm.__enter__()
        self._stack.append(cm)
        return self

    def __exit__(self, *exc):
        self._stack.pop().__exit__(*exc)
        return False


def _load_number_registry(numbers_path: Path | None = None) -> dict[str, Any]:
    """The print-number registry: {'launches': [...]}, one entry per launch.

    Files written before per-launch numbering also hold a 'numbers' map (a
    job's FIRST print number). Each of its numbers that no launch entry
    holds is converted here into a launch entry with no artifact and no time
    (``at`` 0), so no number is ever issued twice; the next save drops the
    map.
    """
    path = Path(numbers_path or PRINT_NUMBERS)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    launches: list[dict[str, Any]] = []
    for entry in data.get("launches") or []:
        if not isinstance(entry, dict):
            continue
        number = entry.get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            continue
        try:
            at = float(entry.get("at") or 0)
        except (TypeError, ValueError):
            at = 0.0
        kept = {"number": number, "job": str(entry.get("job") or ""),
                "artifact": str(entry.get("artifact") or ""), "at": at}
        # The printer and G-code hash a launch ran with (recorded at mint
        # time since 2.3.9). Entries written before that have neither.
        for field in ("printer_id", "gcode_sha256"):
            value = entry.get(field)
            if isinstance(value, str) and value:
                kept[field] = value
        launches.append(kept)
    held = {e["number"] for e in launches}
    first_prints = data.get("numbers")
    for job, number in (first_prints.items() if isinstance(first_prints, dict) else ()):
        if isinstance(number, int) and not isinstance(number, bool) and number > 0 and number not in held:
            launches.append({"number": number, "job": str(job), "artifact": "", "at": 0.0})
            held.add(number)
    launches.sort(key=lambda e: (e["number"]))
    return {"launches": launches}


def _job_json_key(job_path: Path | str) -> str:
    """The registry key for a job: its resolved JOB.json (a job folder works too)."""
    path = Path(job_path)
    if path.name != "JOB.json":
        path = path / "JOB.json"
    return str(path.resolve())


def latest_number_for_job(job_path: Path | str, numbers_path: Path | None = None) -> int | None:
    """The number of a job's NEWEST print (the one running or just finished).

    A job printed three times has three numbers; a reader that only knows the
    job (a listener render with no start-record context) means its latest
    print, never its first. Read-only.
    """
    key = _job_json_key(job_path)
    registry = _load_number_registry(numbers_path)
    own = [e["number"] for e in registry["launches"] if e.get("job") == key]
    return max(own) if own else None


def number_for_launch(job_path: Path | str, at: float, numbers_path: Path | None = None,
                      exclude: set[int] | frozenset[int] = frozenset()) -> int | None:
    """The number minted for the launch of ``job_path`` nearest ``at``, or None.

    For a record that lost its own number: matches the job's launch entry
    closest in time (within LAUNCH_MATCH_WINDOW_S), skipping ``exclude``.
    A job with launch entries but none near ``at`` gets None — never another
    print's number. A job whose only entry has no time (a first-print number
    converted from the old map) keeps that number. Read-only.
    """
    key = _job_json_key(job_path)
    registry = _load_number_registry(numbers_path)
    own = [e for e in registry["launches"] if e.get("job") == key]
    if not own:
        return None
    if len(own) == 1 and not own[0]["at"]:
        return own[0]["number"] if own[0]["number"] not in exclude else None
    near = [e for e in own if e["number"] not in exclude
            and abs(float(e.get("at") or 0) - at) <= LAUNCH_MATCH_WINDOW_S]
    return min(near, key=lambda e: abs(float(e.get("at") or 0) - at))["number"] if near else None


def _save_number_registry(registry: dict[str, Any], numbers_path: Path | None = None) -> None:
    path = Path(numbers_path or PRINT_NUMBERS)
    payload = {"launches": sorted(registry["launches"], key=lambda e: e["number"])}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _job_printer_of(job_path: Path | str) -> str | None:
    """The roster printer a JOB.json belongs to right now, or None when unreadable."""
    try:
        job = json.loads(Path(job_path).read_text(encoding="utf-8"))
        from ..jobs import store as jobs_store

        return str(jobs_store._job_printer_id(job)) if isinstance(job, dict) else None
    except Exception as exc:
        __import__("logging").getLogger(__name__).debug("job printer unreadable for %s: %s", job_path, exc)
        return None


# Recorded in place of a hash when the launched G-code could not be read at mint time.
GCODE_HASH_UNAVAILABLE = "unavailable"


def _launch_facts(job_path: Path, artifact: Any, gcode_sha256: str | None = None) -> dict[str, str]:
    """What one launch ran: its job's printer and its G-code's hash, when knowable.

    Read at mint time, when the job's printer is the printer the launch went
    to (the launch path resolves the printer from this same JOB.json). A
    fact that cannot be read is left out, never guessed.
    """
    facts: dict[str, str] = {}
    printer_id = _job_printer_of(job_path)
    if printer_id:
        facts["printer_id"] = printer_id
    if not artifact:
        return facts
    if gcode_sha256:
        # The launch's own hash of the bytes it uploaded: never re-read from a
        # file that may have changed between the upload and this mint.
        facts["gcode_sha256"] = str(gcode_sha256)
        return facts
    try:
        digest = hashlib.sha256()
        with Path(str(artifact)).open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        facts["gcode_sha256"] = digest.hexdigest()
    except OSError as exc:
        # A launch whose bytes could not be fingerprinted is never repeated as exact:
        # the marker sends "print N" to the re-slice offer (an entry from before hashes
        # were recorded has no field at all and goes to the re-slice too).
        facts["gcode_sha256"] = GCODE_HASH_UNAVAILABLE
        __import__("logging").getLogger(__name__).warning("launch G-code not hashed for %s: %s", artifact, exc)
    return facts


def mint_launch_number(job_path: Path, at: float | None = None, artifact: Any = None,
                       numbers_path: Path | None = None, gcode_sha256: str | None = None) -> int:
    facts = _launch_facts(job_path, artifact, gcode_sha256)  # hashing stays outside the registry lock
    with _RegistryLock(numbers_path):
        return _mint_launch_number_locked(job_path, at, artifact, numbers_path, facts)


def _mint_launch_number_locked(job_path: Path, at: float | None = None, artifact: Any = None,
                       numbers_path: Path | None = None,
                       facts: dict[str, str] | None = None) -> int:
    """Mint the next permanent print number for ONE launch of a job.

    Every launch mints its own number, including a reprint of a job that
    already has one. The entry records the printer and G-code hash the
    launch ran with, so "print N" can repeat exactly that print later.
    """
    registry = _load_number_registry(numbers_path)
    launches = registry["launches"]
    number = max((e["number"] for e in launches), default=0) + 1
    key = str(Path(job_path))
    launches.append({"number": number, "job": key,
                     "artifact": str(artifact) if artifact else "", "at": float(at or time.time()),
                     **(facts or {})})
    _save_number_registry(registry, numbers_path)
    return number


def _fold(text: str) -> str:
    """The shared fold — ``core.fuzzy.norm`` is the one implementation.

    Title matching therefore folds the same way everywhere: diacritics
    fold to their base letters and CJK titles stay matchable by name
    instead of folding away to nothing.
    """
    return fuzzy.norm(text)


def match_printed(query: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Case and punctuation insensitive title match. An exact title beats substring hits."""
    q = _fold(query)
    if not q:
        return []
    exact = [r for r in rows if _fold(r["title"]) == q]
    if exact:
        return exact
    words = q.split()
    return [r for r in rows if all(w in _fold(r["title"]) for w in words)]


FUZZY_SCAN_LIMIT = 500


def fuzzy_printed(query: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """#468 stage 2: typo-tolerant near matches over printed titles, best score first.

    Suggestion-only by construction: resolve_print turns these into a
    numbered pick-list and still refuses — a fuzzy hit is never resolved to
    a target, not even a single high-confidence one, and print numbers never
    reach here (the bare-integer path in resolve_print stays exact, #436).
    Scores come from core.fuzzy (floor 65, windowed for long titles); ties
    keep the rows' newest-first order. Only the newest ``FUZZY_SCAN_LIMIT``
    rows are fuzzy-scored — the archive grows unbounded and the windowed
    scorer is the expensive pass; exact and substring matching above still
    scan every row, so an old print remains findable by its real name.
    """
    scored = [(fuzzy.windowed_fuzzy_score(query, r["title"]), pos, r)
              for pos, r in enumerate(rows[:FUZZY_SCAN_LIMIT])]
    scored = [entry for entry in scored if entry[0]]
    scored.sort(key=lambda entry: (-entry[0], entry[1]))
    return [row for _score_value, _pos, row in scored]


def _shown(title: Any, *, print_number: int | None = None) -> str:
    """Display-only chat-safe label; never used for lookup, matching, or identity."""
    return print_name.chat_label(title, print_number=print_number)


def _shown_ref(ref: Any) -> str:
    """Display-only plate ref: flattened to one line and made inert for chat.

    A plate ref comes from a plan, so it is never trusted. Lookup keeps the raw
    value; only what is shown goes through here.
    """
    return print_name.chat_safe(" ".join(str(ref or "").split()))


def printed_list_text(rows: list[dict[str, Any]], limit: int = AGAIN_LIST_LIMIT,
                      plans_dir: Path | None = None) -> str:
    """The /print-again list, newest first, with project plates grouped (#1008 item 6).

    A standalone print is one line, exactly as before. The prints of one
    multi-plate project are listed together under one project line, at the
    position of the project's newest print, each child naming its exact
    plate alias (82B) so it can be reprinted directly. ``limit`` counts the
    top-level entries (a standalone print or a project), so grouping never
    pushes a standalone print out of the list it would otherwise be on.
    """
    if not rows:
        return "No archived print has been started yet."
    entries: list[dict[str, Any]] = []
    by_job: dict[str, dict[str, Any]] = {}
    infos: dict[str, dict[str, Any] | None] = {}
    for row in rows:
        job_key = str(Path(str(row["job_json"])).resolve())
        if job_key not in infos:
            try:
                infos[job_key] = project_for_job(Path(job_key), plans_dir=plans_dir, _rows=rows)
            except Exception:
                infos[job_key] = None  # an unreadable job lists as a standalone print
        info = infos[job_key]
        if info is None:
            entries.append({"row": row})
            continue
        group = by_job.get(job_key)
        if group is None:
            group = by_job[job_key] = {"info": info, "children": []}
            entries.append(group)
        group["children"].append(row)
    lines: list[str] = []
    for entry in entries[:limit]:
        if "row" in entry:
            r = entry["row"]
            lines.append(f"{r['index']}. {_shown(r['title'], print_number=r['index'])} ({_et(r['launched_at'])})")
            continue
        info = entry["info"]
        plates = info["plates"]
        done = sum(1 for p in plates if p["completed_quantity"] >= p["quantity"])
        head = f"Project {info['project_number']}" if info["project_number"] else "Project"
        lines.append(f"{head}: {_shown(info['title'])}, {len(plates)} plates, {done} of {len(plates)} finished")
        for r in entry["children"]:
            plate = None
            try:
                launched = str(_artifact_for(Path(str(r["record"]))).resolve())
                plate = next((p for p in plates if p.get("gcode")
                              and str(Path(str(p["gcode"])).resolve()) == launched), None)
            except Exception:
                plate = None
            ref = (plate or {}).get("ref") or (plate or {}).get("suffix")
            label = (f"plate {_shown_ref(ref)} ({print_name.chat_safe(plate['label'])})"
                     if plate and ref else _shown(r["title"], print_number=r["index"]))
            lines.append(f"  {r['index']}. {label} ({_et(r['launched_at'])})")
    more = (f"\n…and {len(entries) - limit} older. Search by name: /print-again <name>"
            if len(entries) > limit else "")
    tail = "\nReprint one with /print-again <number> or /print-again <name>."
    if by_job:
        tail += " Reprint one project plate with its alias, for example /print-again 82B."
    return "Printed before, newest first:\n" + "\n".join(lines) + more + tail


def _et(ts: float) -> str:
    from datetime import datetime
    local = datetime.fromtimestamp(ts, _config.tz())
    return local.strftime("%b %-d, %-I:%M %p ") + _config.tz_label(local)


def resolve_print(query: str = "", archive: Path | None = None) -> dict[str, Any]:
    """Resolve '/print-again [N | name]' to one exact target. Never guesses between several.

    Empty query -> the last print. A bare integer -> that row of printed_jobs().
    Anything else -> case insensitive title match; several matches raise with a
    numbered list so the operator can pick by number. When nothing matches
    exactly, typo-close titles (#468 stage 2) raise the same kind of numbered
    list as a "Did you mean" pick-list — a fuzzy hit never resolves directly.
    """
    from .print_next import NextPlateError

    archive = (archive or ARCHIVE).resolve()
    query = str(query or "").strip()
    if not query:
        return resolve_last_print(archive)
    rows = printed_jobs(archive)
    if not rows:
        raise NextPlateError("no archived print has been started yet")
    if re.fullmatch(r"#?\d+", query):
        n = int(query.lstrip("#"))
        hit = next((r for r in rows if r["index"] == n), None)
        if hit is None:
            raise NextPlateError(f"there is no print #{n}. Type /print-again list")
        return _exact_print_target(hit, archive)
    if parse_plate_ref(query):
        # An exact plate alias (82A) targets that plate (#1008). When no
        # project plate carries the alias, fall through to the title paths —
        # a model can legitimately be named like one.
        try:
            return resolve_plate_ref(query, archive)
        except NextPlateError as exc:
            # Expected fall-through, not a fault (duckcatgnaf #1432).
            __import__("logging").getLogger(__name__).debug(
                "no project plate carries alias %r, trying titles: %s", query, exc)
    hits = match_printed(query, rows)
    if not hits:
        near = fuzzy_printed(query, rows)
        if near:
            options = "\n".join(
                f"{r['index']}. {_shown(r['title'], print_number=r['index'])} ({_et(r['launched_at'])})"
                for r in near[:AGAIN_LIST_LIMIT])
            raise NextPlateError(
                f"no printed job matches \"{query}\" exactly. Did you mean one of these?\n{options}\n"
                "Pick one with /print-again <number>")
        raise NextPlateError(f"no printed job matches \"{query}\". Type /print-again list")
    if len(hits) > 1:
        options = "\n".join(
            f"{r['index']}. {_shown(r['title'], print_number=r['index'])} ({_et(r['launched_at'])})"
            for r in hits[:AGAIN_LIST_LIMIT])
        raise NextPlateError(f"\"{query}\" matches {len(hits)} printed jobs:\n{options}\nPick one with /print-again <number>")
    return _target_from_record(hits[0]["record"], archive)


_PLATE_REF = re.compile(r"#?(\d+)([A-Za-z]+)")


def parse_plate_ref(query: str) -> tuple[int, str] | None:
    """'82A' / '#82aa' -> (82, 'AA'); anything else -> None. Read only."""
    m = _PLATE_REF.fullmatch(str(query or "").strip())
    if not m:
        return None
    return int(m.group(1)), m.group(2).upper()


def _project_number_of(job_path: Path, rows: list[dict[str, Any]]) -> int | None:
    """A job's registry number: its earliest launch's row index.

    The project number anchors on the job's own permanent number (the first
    plate launched claims it for the project; see print_records), which is
    exactly the earliest printed_jobs row for this job.
    """
    mine = [r for r in rows if Path(r["job_json"]).resolve() == job_path.resolve()]
    if not mine:
        return None
    return int(min(mine, key=lambda r: r["launched_at"])["index"])


def project_for_job(job_path: Path, archive: Path | None = None,
                    numbers_path: Path | None = None, plans_dir: Path | None = None,
                    _rows: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """The multi-plate project an archived job belongs to, or None.

    Plates and component labels come from the JOB.json's embedded
    multipart_plan (slice-time structure); completion counts are refreshed
    from the live plan file when one exists, because the embedded copy is
    never updated after slicing. The project number comes from the plan
    state when a launch claimed one, else from the job's registry number —
    never invented (core.projects.project_ref refuses unknown numbers).
    """
    job_path = Path(job_path)
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    plan = job.get("multipart_plan")
    if not job.get("project_id") or not isinstance(plan, dict):
        return None
    parts = [p for p in plan.get("parts") or [] if isinstance(p, dict)]
    if len(parts) < 2:
        return None
    live: dict[str, Any] = {}
    if plan.get("plan_id"):
        try:
            from .print_next import load_plan

            live = load_plan(str(plan["plan_id"]), plans_dir) or {}
        except Exception:
            live = {}
    live_parts = {str(p.get("id")): p for p in live.get("parts") or [] if isinstance(p, dict)}
    number: int | None = None
    for source in (live, plan):
        n = source.get("project_number")
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            number = n
            break
    if number is None:
        rows = _rows if _rows is not None else printed_jobs(archive, numbers_path)
        number = _project_number_of(job_path, rows)
    plates: list[dict[str, Any]] = []
    for pos, part in enumerate(parts):
        suffix = part.get("project_plate_suffix")
        if not isinstance(suffix, str) or not re.fullmatch(r"[A-Z]+", suffix):
            suffix = projects.plate_suffix(pos)
        live_part = live_parts.get(str(part.get("id")), {})

        def _count(key: str, default: int) -> int:
            for source in (live_part, part):
                value = source.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    return value
            return default

        quantity = _count("quantity", 1) or 1
        plates.append({
            "part_id": part.get("id"), "suffix": suffix,
            "ref": projects.project_ref(number, suffix),
            "label": str(part.get("label") or part.get("id") or f"plate {pos + 1}"),
            "gcode": part.get("gcode_path"),
            "quantity": quantity,
            "completed_quantity": min(_count("completed_quantity", 0), quantity),
        })
    return {"project_id": str(job["project_id"]),
            "project_number": number,
            "title": str(plan.get("title") or job.get("title") or job_path.parent.name),
            "plan_id": plan.get("plan_id"),
            "job_json": str(job_path),
            "plates": plates}


def target_project_info(target: dict[str, Any], archive: Path | None = None,
                        numbers_path: Path | None = None,
                        plans_dir: Path | None = None) -> dict[str, Any] | None:
    """The project a resolved /print-again target belongs to, or None."""
    if not target.get("job_json"):
        return None
    return project_for_job(Path(str(target["job_json"])), archive, numbers_path, plans_dir)


def project_plate_for_target(info: dict[str, Any],
                             target: dict[str, Any]) -> dict[str, Any] | None:
    """The plate of ``info`` whose G-code the resolved target would print."""
    gcode = str(Path(str(target.get("gcode") or "")).resolve())
    for plate in info["plates"]:
        if plate.get("gcode") and str(Path(str(plate["gcode"])).resolve()) == gcode:
            return plate
    return None


def _launch_record_for(gcode: Path) -> Path | None:
    stem = gcode.name.split(".", 1)[0]
    for suffix in (".launch.json", ".upload.json"):
        candidate = gcode.with_name(stem + suffix)
        if candidate.is_file():
            return candidate
    return None


def _plate_target(plate: dict[str, Any], info: dict[str, Any],
                  archive: Path) -> dict[str, Any]:
    """A start target for one project plate, from its own launch record.

    Only plates that were actually launched can be reprinted this way; a
    plate that never printed has no verified G-code launch to repeat and
    stays on the normal /print-next path.
    """
    from .print_next import NextPlateError

    if not plate.get("gcode"):
        raise NextPlateError(f"plate {plate['suffix']} has no recorded G-code")
    record = _launch_record_for(Path(str(plate["gcode"])).resolve())
    if record is None:
        raise NextPlateError(
            f"plate {plate['ref'] or plate['suffix']} was never printed; "
            "it cannot be reprinted with /print-again")
    target = _target_from_record(record, archive)
    target.update({"project_id": info["project_id"],
                   "project_number": info["project_number"],
                   "project_title": info["title"],
                   "project_plate_ref": plate["ref"],
                   "project_plate_suffix": plate["suffix"]})
    return target


def resolve_plate_ref(query: str, archive: Path | None = None,
                      numbers_path: Path | None = None,
                      plans_dir: Path | None = None) -> dict[str, Any]:
    """Resolve an exact plate alias ('82A') to that plate's reprint target.

    Exact by construction: the number must be a project's anchored number
    and the suffix one of its plates. Anything else raises — an alias never
    falls back to a fuzzy or title guess.
    """
    from .print_next import NextPlateError

    parsed = parse_plate_ref(query)
    if parsed is None:
        raise NextPlateError(f"\"{query}\" is not a plate reference like 82A")
    number, suffix = parsed
    archive = (archive or ARCHIVE).resolve()
    rows = printed_jobs(archive, numbers_path)
    seen: set[str] = set()
    for row in rows:
        job_key = str(Path(row["job_json"]).resolve())
        if job_key in seen:
            continue
        seen.add(job_key)
        info = project_for_job(Path(job_key), archive, numbers_path, plans_dir, _rows=rows)
        if info is None or info["project_number"] != number:
            continue
        for plate in info["plates"]:
            if plate["suffix"] == suffix:
                return _plate_target(plate, info, archive)
        raise NextPlateError(
            f"project {number} has no plate {number}{suffix}; its plates are "
            + ", ".join(p["ref"] or p["suffix"] for p in info["plates"]))
    raise NextPlateError(f"there is no project print {number}{suffix}. Type /print-again list")


def project_scope_targets(target: dict[str, Any], scope: str,
                          archive: Path | None = None,
                          numbers_path: Path | None = None,
                          plans_dir: Path | None = None) -> list[dict[str, Any]]:
    """Ordered reprint targets for a project scope ('entire' or 'remaining').

    'remaining' keeps only plates whose live plan counts are unfinished.
    Plates that were never launched are skipped with the rest — reprinting
    repeats verified launches; unprinted plates belong to /print-next.
    Every target is annotated with its scope note for the confirmations.
    """
    from .print_next import NextPlateError

    archive = (archive or ARCHIVE).resolve()
    info = target_project_info(target, archive, numbers_path, plans_dir)
    if info is None:
        raise NextPlateError("that print is not part of a multi-plate project")
    plates = info["plates"]
    if scope == "remaining":
        plates = [p for p in plates if p["completed_quantity"] < p["quantity"]]
        if not plates:
            raise NextPlateError(
                f"every plate of project {info['project_number']} is already printed; "
                "nothing remains. Pick 'Entire project' to print it all again")
    elif scope != "entire":
        raise NextPlateError(f"unknown reprint scope \"{scope}\"")
    targets: list[dict[str, Any]] = []
    for plate in plates:
        try:
            targets.append(_plate_target(plate, info, archive))
        except NextPlateError:
            continue
    if not targets:
        raise NextPlateError("none of those plates has a verified earlier print to repeat")
    # An entire-project reprint is one new logical run (#1008 acceptance
    # item 5): every plate of it carries the same fresh run id, never
    # 'original', so the original project's counters cannot move. The
    # remaining scope finishes the ORIGINAL run (its unfinished plates
    # still count toward it), so it stays on that run.
    run_id = mint_project_run_id() if scope == "entire" else "original"
    for t in targets:
        t["project_run_id"] = run_id
    label = (f"entire project {info['project_number']}" if scope == "entire"
             else f"the remaining plates of project {info['project_number']}")
    for pos, t in enumerate(targets):
        ref = _shown_ref(t.get("project_plate_ref") or t.get("project_plate_suffix"))
        t["scope_note"] = (f"Scope: {label} — {len(targets)} "
                           f"{'plate' if len(targets) == 1 else 'plates'}. "
                           f"This is plate {ref}, {pos + 1} of {len(targets)}; "
                           "each following plate asks for its own bed-clear confirmation.")
    return targets


def scope_question(target: dict[str, Any], info: dict[str, Any]) -> str:
    """The /print-again scope question for a project plate (#1008).

    A choice, never an authorization: whichever scope is picked, the first
    plate still goes through the normal bed-clear confirmation, and every
    later plate asks again via /print-again next.
    """
    plate = project_plate_for_target(info, target)
    ref = _shown_ref((plate or {}).get("ref") or (plate or {}).get("suffix")) or "one plate"
    number = info["project_number"]
    head = f"Project {number} — {_shown(info['title'])}" if number else f"Project — {_shown(info['title'])}"
    return (f"{head} has {len(info['plates'])} plates, and you picked plate {ref}. "
            "Print just this plate, the entire project, or only the plates that are not finished yet?")


def project_plate_list_text(info: dict[str, Any]) -> str:
    """The 'Choose a plate' answer: every plate with its exact alias."""
    number = info["project_number"]
    head = f"Project {number} — {_shown(info['title'])}:" if number else f"Project — {_shown(info['title'])}:"
    lines = [head]
    for plate in info["plates"]:
        state = ("printed" if plate["completed_quantity"] >= plate["quantity"]
                 else "not finished")
        ref = plate["ref"]
        # The ref is normally built as <number><A-Z suffix>, but this function
        # takes a plain dict, so never trust it: only a well-formed alias goes
        # into the command hint, and whatever is displayed is escaped and
        # flattened so it cannot mention anyone or inject extra lines.
        safe_ref = ref if isinstance(ref, str) and re.fullmatch(r"\d+[A-Z]+", ref) else None
        pick = f"/print-again {safe_ref}" if safe_ref else "its print number from /print-again list"
        shown_ref = _shown_ref(ref or plate["suffix"])
        lines.append(f"{shown_ref}: {print_name.chat_safe(plate['label'])} — {state}. Reprint it with {pick}.")
    lines.append("Nothing started.")
    return "\n".join(lines)


def _record_printer_id(record: Path, archive: Path) -> str | None:
    """The roster printer a launch record's job belongs to (its JOB.json's
    recorded printer_id, else the default printer), or None when unreadable."""
    job_path = _job_for(_artifact_for(record).resolve(), archive)
    if job_path is None:
        return None
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    from ..jobs import store as jobs_store

    return str(jobs_store._job_printer_id(job))


def resolve_last_print(archive: Path | None = None, printer_id: str | None = None) -> dict[str, Any]:
    """Exact target for 'print the last one again', from local launch records only. Read only.

    With printer_id, only that printer's launches count, so a routed channel
    gets its own printer's last print instead of a refusal when another
    printer printed more recently (#979).
    """
    from .print_next import NextPlateError

    archive = (archive or ARCHIVE).resolve()
    records = _launch_records(archive)
    if printer_id is not None:
        records = [r for r in records if _record_printer_id(r, archive) == str(printer_id)]
    if not records:
        raise NextPlateError("no archived print has been started yet")
    return _target_from_record(records[0], archive)


def _printer_configured(printer_id: str) -> bool:
    """True unless the roster can be read and does not hold ``printer_id``.

    The same roster view the launch path resolves the printer from.
    """
    try:
        ids = {str(entry.get("id")) for entry in settings.printers()}
    except Exception as exc:
        # Roster unreadable here; the start path checks the printer again.
        __import__("logging").getLogger(__name__).debug("roster unreadable for the reprint check: %s", exc)
        return True
    return str(printer_id) in ids


def _several_printers() -> bool:
    try:
        return len(settings.printers()) > 1
    except Exception as exc:
        __import__("logging").getLogger(__name__).debug("roster unreadable for the question: %s", exc)
        return False


def _exact_print_target(row: dict[str, Any], archive: Path) -> dict[str, Any]:
    """"Print N": exactly what print N ran, on the printer it ran on. Read only.

    The target is print N's own G-code artifact, hashed now and checked
    against the hash recorded when N was numbered, on N's recorded printer.
    Nothing is ever substituted: when that exact print cannot be repeated
    (its file is gone or changed, the job was re-sliced since, or its
    printer moved or left the roster) this raises ReprintNeedsReslice with
    the reason, and chat offers a re-slice instead. Only a print whose bytes
    were hashed when it was numbered can repeat exactly: one numbered before
    hashes were kept, or discovered later, always goes to the re-slice.
    Entries numbered before printers were recorded fall back to the job's
    current printer.
    """
    from .print_next import ReprintNeedsReslice, _printer_name, _sha256

    number = int(row["index"])
    title = str(row.get("title") or "")
    launched = Path(str(row.get("artifact") or _artifact_for(Path(str(row["record"]))))).resolve()
    job_path = _job_for(launched, archive) or Path(str(row["job_json"]))
    recorded = str(row["printer_id"]) if row.get("printer_id") else None
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        job = None
    if not isinstance(job, dict):
        # Gone, unparsable, or valid JSON that is not an object: all unreadable as a job record.
        raise ReprintNeedsReslice(number, title, str(job_path), "its job record can no longer be read",
                                  printer_id=recorded)
    title = str(job.get("title") or title or job_path.parent.name)
    current_printer = _job_printer_of(job_path)
    ran_on = recorded or current_printer

    def blocked(reason: str) -> ReprintNeedsReslice:
        return ReprintNeedsReslice(number, title, str(job_path), reason, printer_id=ran_on)

    if ran_on and not _printer_configured(ran_on):
        raise blocked(f"it ran on {print_name.chat_safe(_printer_name(ran_on))}, which is no longer set up")
    if recorded and current_printer and recorded != current_printer:
        raise blocked(f"it ran on {print_name.chat_safe(_printer_name(recorded))}, and the job has since been "
                      f"prepared for {print_name.chat_safe(_printer_name(current_printer))}")
    if not launched.is_file():
        raise blocked("its G-code file is gone")
    if not row.get("gcode_sha256"):
        raise blocked("it was numbered before Print Handy kept a fingerprint of each print's G-code")
    if row["gcode_sha256"] == GCODE_HASH_UNAVAILABLE:
        raise blocked("its G-code was not fingerprinted when it ran, so it cannot be repeated as exact")
    try:
        sha = _sha256(launched)
    except OSError:
        # Gone or unreadable between the check above and this read: still a re-slice, never a failure.
        raise blocked("its G-code file can no longer be read") from None
    if sha != row["gcode_sha256"]:
        raise blocked("its G-code file has changed since it ran")
    if launched not in _current_artifacts(job):
        raise blocked("the job was re-sliced after it, so its G-code is no longer the job's current slice")
    return {"plan_id": "print-again", "part_id": job_path.parent.name[:60], "label": title, "where": "",
            "title": title, "copy": int(time.time()), "quantity": 1, "reprint": True, "resliced": False,
            "job_json": str(job_path), "gcode": str(launched), "gcode_sha256": sha,
            "index": number, "printer_id": ran_on}


def _target_from_record(record: Path, archive: Path) -> dict[str, Any]:
    from .print_next import NextPlateError, _sha256

    launched = _artifact_for(record).resolve()
    job_path = _job_for(launched, archive)
    if job_path is None:
        raise NextPlateError(f"the launch record {record} has no archived JOB.json")
    job = json.loads(job_path.read_text(encoding="utf-8"))
    current = _current_artifacts(job)
    if launched in current and launched.is_file():
        gcode, resliced = launched, False
    elif job.get("gcode") and not job.get("derived_plates") and Path(job["gcode"]).is_file():
        gcode, resliced = Path(job["gcode"]).resolve(), True
    else:
        raise NextPlateError("the last print's slice is no longer current and the job has several plates; re-slice it first")
    title = job.get("title") or job_path.parent.name
    return {"plan_id": "print-again", "part_id": job_path.parent.name[:60], "label": title, "where": "",
            "title": title, "copy": int(time.time()), "quantity": 1, "reprint": True, "resliced": resliced,
            "job_json": str(job_path), "gcode": str(gcode), "gcode_sha256": _sha256(gcode),
            "printer_id": _job_printer_of(job_path)}


REPRINT_RUNS = _config.state_file("REPRINT_RUNS_STATE", "reprint_runs.json")
# An armed run waits for its own start record; a start that never happened
# leaves a stale entry, which is ignored after this long.
REPRINT_RUN_TTL_S = 1800.0


def mint_project_run_id() -> str:
    """A new logical reprint run id (#1008 acceptance item 5). Never 'original'."""
    return "run-" + secrets.token_hex(6)


def _read_runs(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_runs(value: dict[str, Any], path: Path) -> None:
    if not value:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _job_is_project(job_json: Any) -> bool:
    try:
        job = json.loads(Path(str(job_json)).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    return isinstance(job, dict) and bool(job.get("project_id")
                                          or (job.get("multipart_plan") or {}).get("project_id")
                                          or (job.get("project") or {}).get("project_id"))


def arm_reprint_run(target: dict[str, Any], path: Path | None = None) -> str | None:
    """Name the project reprint run the next start of ``target`` belongs to.

    Called right before a /print-again start of a project job. A reprint is
    a new logical run: its start record gets this run id instead of the
    original run's, and its completion never credits the original plan's
    counters (print_records.update_multipart_plan). Keeps the target's own
    run id (every plate of one scoped run shares one), else mints a new one
    and stores it on the target. A non-project job arms nothing and returns
    None. This is bookkeeping only: it starts nothing and approves nothing.
    """
    if not target.get("gcode") or not _job_is_project(target.get("job_json")):
        return None
    run_id = target.get("project_run_id")
    if run_id == "original":
        # The remaining-plates scope resumes the original run: nothing armed.
        return None
    if not isinstance(run_id, str) or not run_id.startswith("run-"):
        run_id = mint_project_run_id()
    target["project_run_id"] = run_id
    runs_path = Path(path or REPRINT_RUNS)
    key = str(Path(str(target["gcode"])).resolve())
    with _RegistryLock(runs_path):
        runs = _read_runs(runs_path)
        runs[key] = {"project_run_id": run_id, "armed_at": time.time()}
        _write_runs(runs, runs_path)
    return run_id


def disarm_reprint_run(target: dict[str, Any], path: Path | None = None) -> None:
    """Drop the armed run for ``target`` (its start did not happen)."""
    if not target.get("gcode"):
        return
    runs_path = Path(path or REPRINT_RUNS)
    if not runs_path.exists():
        return
    key = str(Path(str(target["gcode"])).resolve())
    with _RegistryLock(runs_path):
        runs = _read_runs(runs_path)
        if runs.pop(key, None) is not None:
            _write_runs(runs, runs_path)


def take_reprint_run(gcode: Any, path: Path | None = None, now: float | None = None) -> str | None:
    """Consume the run armed for ``gcode``: its id once, then None.

    The start record calls this; a second start of the same G-code (a later
    /print-next, or a duplicate record) finds nothing and stays on its own
    run. A stale entry is dropped and returns None.
    """
    if not gcode:
        return None
    runs_path = Path(path or REPRINT_RUNS)
    if not runs_path.exists():
        return None
    key = str(Path(str(gcode)).resolve())
    now = time.time() if now is None else now
    with _RegistryLock(runs_path):
        runs = _read_runs(runs_path)
        entry = runs.pop(key, None)
        stale = [k for k, v in runs.items()
                 if not isinstance(v, dict) or now - float(v.get("armed_at") or 0) > REPRINT_RUN_TTL_S]
        for k in stale:
            runs.pop(k, None)
        _write_runs(runs, runs_path)
    if not isinstance(entry, dict) or now - float(entry.get("armed_at") or 0) > REPRINT_RUN_TTL_S:
        return None
    run_id = entry.get("project_run_id")
    return run_id if isinstance(run_id, str) and run_id.startswith("run-") else None


def _summary():
    from . import discord_print_summary
    return discord_print_summary


def _copy_figures(gcode) -> tuple[float | None, float | None]:
    """(printing seconds, filament grams) for ONE copy of a reprint G-code; (None, None) when unknown."""
    try:
        return _summary().gcode_metadata(gcode)
    except Exception:
        return None, None


def _known(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _totals_clause(seconds, grams, count: int, label: str) -> str:
    """'all 3 copies: ~3h 0m printing (plus ~5m warmup per copy), ~36 g filament'; '' when nothing is known."""
    summary = _summary()
    bits = []
    if _known(seconds):
        bits.append(f"~{summary.human(seconds * count)} printing "
                    f"(plus ~{summary.human(summary.WARMUP_S)} warmup per copy)")
    if _known(grams):
        bits.append(f"~{grams * count:g} g filament")
    return f"{label}: " + ", ".join(bits) if bits else ""


def _per_copy_clause(seconds, grams) -> str:
    """'~1h 0m printing, ~12 g filament' for one copy; '' when nothing is known."""
    summary = _summary()
    bits = []
    if _known(seconds):
        bits.append(f"~{summary.human(seconds)} printing")
    if _known(grams):
        bits.append(f"~{grams:g} g filament")
    return ", ".join(bits)


def again_question(target: dict[str, Any]) -> str:
    note = " It was re-sliced since the last run, so this uses the current slice." if target.get("resliced") else ""
    if target.get("scope_note"):
        note += f" {target['scope_note']}"
    copies = int(target.get("copies") or 1)
    many = (f" Copy 1 of {copies}; after each one finishes I'll ask you to clear the bed for the next."
            if copies > 1 else "")
    figures = ""
    if copies > 1:
        # Sequential copies (#438): quote this copy's figures and the all-copies
        # totals, never one copy's numbers as the job's. Unknown stays absent.
        seconds, grams = _copy_figures(target.get("gcode"))
        per, totals = _per_copy_clause(seconds, grams), _totals_clause(seconds, grams, copies, f"All {copies} copies")
        if per and totals:
            figures = f" Each copy: {per}. {totals}."
    on = ""
    if target.get("printer_id") and _several_printers():
        # "print N" repeats N on the printer N ran on: name it, so the bed to
        # clear is never a guess when there is more than one printer.
        from .print_next import _printer_name

        on = f" on {print_name.chat_safe(_printer_name(target['printer_id']))}"
    return (f"Print {_shown(target['title'], print_number=target.get('index'))} again from the start{on}?"
            f"{note}{many}{figures}{_targets_clause(target)}\nConfirm the bed is clear.")


def _targets_clause(target: dict[str, Any]) -> str:
    """The target temperatures on their own line of a start confirmation, or ''."""
    line = target_temperatures_line(target.get("gcode"))
    return f"\n{line}." if line else ""


def next_copy_question(target: dict[str, Any]) -> str:
    """Confirmation for `/print-again next`: this copy's figures plus the remaining totals (#438)."""
    if target.get("project_sequence"):
        ref = target.get("project_plate_ref") or target.get("project_plate_suffix") or "next"
        question = (f"Print plate {_shown_ref(ref)} ({_shown(target['title'])}) of project "
                    f"{target.get('project_number')}?")
        per = _per_copy_clause(*_copy_figures(target.get("gcode")))
        if per:
            question += f"\nThis plate: {per}."
        return question + _targets_clause(target) + "\nConfirm the bed is clear."
    n, total = int(target["copy_number"]), int(target["copies"])
    question = f"Print copy {n} of {total} of {_shown(target['title'])}?"
    seconds, grams = _copy_figures(target.get("gcode"))
    left = total - n + 1
    sentences = []
    per = _per_copy_clause(seconds, grams)
    if per:
        sentences.append(f"This copy: {per}.")
    if left > 1:
        totals = _totals_clause(seconds, grams, left, f"All {left} remaining copies")
        if totals:
            sentences.append(totals + ".")
    if sentences:
        question += "\n" + " ".join(sentences)
    return question + _targets_clause(target) + "\nConfirm the bed is clear."


# The G-code read for the target temperatures: the start sequence at the top, and the slicer's own
# settings, which OrcaSlicer writes after the last command (Bambu Studio at the top).
START_LINES = 4000
_CONFIG_TAIL_BYTES = 256 * 1024
_FIRST_LAYER = re.compile(r";\s*(?:LAYER_CHANGE|CHANGE_LAYER|BEFORE_LAYER_CHANGE|LAYER:0)\b")
# First-layer nozzle targets, one per filament: OrcaSlicer and Bambu Studio, then PrusaSlicer.
_NOZZLE_SETTINGS = ("nozzle_temperature_initial_layer", "nozzle_temperature",
                    "first_layer_temperature", "temperature")


def _setting_numbers(text: str, key: str, separator: str = ",") -> list[float]:
    """The numbers of the slicer's own ``; key = 220,215`` line, or [] when absent or not numbers."""
    match = re.search(rf"^; {re.escape(key)} = (.+)$", text, re.M)
    try:
        return [float(piece) for piece in match.group(1).split(separator)] if match else []
    except ValueError:
        return []


def _sliced_nozzle_targets(text: str) -> list[float]:
    """The first-layer nozzle targets of the filaments this file prints with, in tool order."""
    listed = next((values for key in _NOZZLE_SETTINGS if (values := _setting_numbers(text, key))), [])
    if len(listed) > 1:
        grams = _setting_numbers(text, "filament used [g]")
        used = {i for i, value in enumerate(grams) if value > 0} if len(grams) == len(listed) else set()
        used = used or {int(n) for n in re.findall(r"^[ \t]*T(\d+)\b", text, re.M)}
        listed = [value for i, value in enumerate(listed) if i in used] or listed
    return list(dict.fromkeys(value for value in listed if value > 0))


def gcode_nozzle_targets(text: str) -> list[float]:
    """The nozzle temperatures the first layer prints at, read from the G-code; [] when it sets none.

    Never the first heater command: a start sequence can warm the nozzle in steps before it prints. The
    Snapmaker U1's begins with ``M104 S140``, and "Nozzle 140 °C" was posted for prints at 220 °C.
    START_PRINT/PRINT_START arguments win. Otherwise the slicer's own first-layer targets are used, when
    the start sequence really sets one of them, else the last target set before the first layer.
    """
    commanded: list[float] = []
    for line in str(text or "").splitlines()[:START_LINES]:
        if _FIRST_LAYER.match(line):
            break
        line = line.split(";", 1)[0].strip()
        if not line:
            continue
        word = line.split()[0].upper()
        if word in ("START_PRINT", "PRINT_START"):
            for name in ("EXTRUDER_TEMP", "HOTEND", "EXTRUDER"):
                m = re.search(rf"\b{name}=(\d+(?:\.\d+)?)", line, re.I)
                if m and float(m.group(1)) > 0:
                    return [float(m.group(1))]
        elif word in ("M104", "M109"):
            m = re.search(r"\b[SR](\d+(?:\.\d+)?)", line)
            if m and float(m.group(1)) > 0:
                commanded.append(float(m.group(1)))
    sliced = _sliced_nozzle_targets(str(text or ""))
    if sliced and (not commanded or set(sliced) & set(commanded)):
        return sliced
    return commanded[-1:]


def gcode_start_targets(text: str) -> dict[str, float]:
    """Nozzle and bed targets of the G-code's first layer, read from the file that is uploaded.

    The nozzle is the first of ``gcode_nozzle_targets``. For the bed, START_PRINT/PRINT_START arguments
    win; otherwise the first M140/M190 S value. Missing values are left out, never guessed.
    """
    targets: dict[str, float] = {}
    nozzles = gcode_nozzle_targets(text)
    if nozzles:
        targets["nozzle"] = nozzles[0]
    heated = False
    for line in str(text or "").splitlines()[:START_LINES]:
        line = line.split(";", 1)[0].strip()
        if not line:
            continue
        word = line.split()[0].upper()
        if word in ("START_PRINT", "PRINT_START"):
            heated = heated or bool(re.search(r"\b(?:EXTRUDER_TEMP|HOTEND|EXTRUDER)=\d*[1-9]", line, re.I))
            for name in ("BED_TEMP", "BED"):
                m = re.search(rf"\b{name}=(\d+(?:\.\d+)?)", line, re.I)
                if m and float(m.group(1)) > 0:
                    targets["bed"] = float(m.group(1))
                    return targets
        elif word in ("M104", "M109", "M140", "M190"):
            m = re.search(r"\bS(\d+(?:\.\d+)?)", line)
            if m and float(m.group(1)) > 0:
                heated = True
                if word in ("M140", "M190"):
                    targets.setdefault("bed", float(m.group(1)))
        elif word.startswith("G1") and heated:
            break
    return targets


def start_targets_text(text: str) -> str:
    """'nozzle 220 °C, bed 60 °C' for G-code text, or '' when the file sets neither.

    Tools that print at different temperatures are all named: 'nozzle 220 / 250 °C, bed 60 °C'.
    """
    nozzles, bed = gcode_nozzle_targets(text), gcode_start_targets(text).get("bed")
    parts = [f"nozzle {' / '.join(f'{value:g}' for value in nozzles)} °C"] if nozzles else []
    return ", ".join(parts + ([f"bed {bed:g} °C"] if bed is not None else []))


def file_targets_text(gcode: Any) -> str:
    """``start_targets_text`` of a G-code file, from its top and its end only; '' when unreadable."""
    try:
        with open(gcode, "rb") as handle:
            head = b"".join(itertools.islice(handle, START_LINES))
            at = handle.tell()
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(at, size - _CONFIG_TAIL_BYTES))
            tail = handle.read()
    except (OSError, TypeError, ValueError):
        return ""
    return start_targets_text((head + b"\n" + tail).decode("utf-8", "replace"))


def target_temperatures_line(gcodes: Any) -> str:
    """'Target temperatures: nozzle 220 °C, bed 60 °C' for the file or files a confirmation starts.

    Plates sliced at different temperatures are listed per plate; '' when no file names a target.
    """
    paths = [gcodes] if isinstance(gcodes, (str, Path)) else [p for p in gcodes or () if isinstance(p, (str, Path))]
    plates: dict[str, list[int]] = {}
    for number, path in enumerate(paths, 1):
        text = file_targets_text(path)
        if text:
            plates.setdefault(text, []).append(number)
    if not plates:
        return ""
    if len(plates) == 1 and len(next(iter(plates.values()))) == len(paths):
        return f"Target temperatures: {next(iter(plates))}"
    return "Target temperatures: " + "; ".join(
        f"{'plate' if len(numbers) == 1 else 'plates'} {', '.join(map(str, numbers))}: {text}"
        for text, numbers in plates.items())


def start_estimate_text(target: dict[str, Any], seconds, grams) -> str:
    """The estimate clause of the 'Preparing to start' post for a (re)print.

    One copy keeps the historical wording exactly. Sequential copies (#438)
    label the figures as this copy's and add the remaining-copies totals, so
    one copy's time is never presented as the whole job's.
    """
    summary = _summary()
    if _known(seconds):
        base = (f"estimated print time ~{summary.human(seconds)}, "
                f"~{summary.human(seconds + summary.WARMUP_S)} total including warmup")
    else:
        base = "estimated print time unknown"
    copies = int(target.get("copies") or 1)
    if copies <= 1:
        return base
    left = max(1, copies - int(target.get("copy_number") or 1) + 1)
    if left <= 1:
        return base
    label = f"all {copies} copies" if int(target.get("copy_number") or 1) == 1 else f"all {left} remaining copies"
    totals = _totals_clause(seconds, grams, left, label)
    if not totals:
        return base
    return f"{base}{' for this copy' if _known(seconds) else ''}; {totals}"


def split_count(query: str) -> tuple[str, int]:
    """'12 x3', 'shelf x 3', '12 3 copies', 'x2' -> (query, copies). Bare numbers are never counts."""
    q = str(query or "").strip()
    m = re.fullmatch(r"(.*?)\s*(?:\bx\s*(\d+)|\b(\d+)\s+(?:copies|copy|times))", q, flags=re.I)
    if m:
        copies = int(m.group(2) or m.group(3))
        if not 1 <= copies <= MAX_COPIES:
            from .print_next import NextPlateError
            raise NextPlateError(f"copies must be 1-{MAX_COPIES}")
        return m.group(1).strip(), copies
    return q, 1


def _queue_path(path: Path | None = None, printer_id: str | None = None) -> Path:
    """The reprint queue file for one printer (P2-135).

    Pending copies are per printer: one global file let printer B's
    /print-again delete or replace printer A's remaining copies. Every
    printer, the default included (#1817), gets
    <state>/printers/<id>/reprint_queue.json, the #334 layout; no printer
    named is the default printer. An explicit path, then
    $REPRINT_QUEUE_STATE, wins.
    """
    if path is not None:
        return Path(path)
    if os.environ.get(REPRINT_QUEUE_ENV):
        return Path(os.environ[REPRINT_QUEUE_ENV])
    return settings.printer_state_dir(str(printer_id) if printer_id else None, _config.cfg()) / "reprint_queue.json"


def _read_queue(path: Path | None = None, printer_id: str | None = None) -> dict[str, Any]:
    try:
        value = json.loads(_queue_path(path, printer_id).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_queue(value: dict[str, Any] | None, path: Path | None = None,
                 printer_id: str | None = None) -> None:
    target = _queue_path(path, printer_id)
    if not value:
        target.unlink(missing_ok=True)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def queue_copies(target: dict[str, Any], path: Path | None = None,
                 printer_id: str | None = None) -> None:
    """Remember the remaining copies of a multi-copy reprint. Starts nothing."""
    copies = int(target.get("copies") or 1)
    if copies <= 1:
        _write_queue(None, path, printer_id)
        return
    _write_queue({"job_json": target["job_json"], "gcode": target["gcode"], "title": target["title"],
                  "gcode_sha256": target["gcode_sha256"], "total": copies, "started": 1,
                  "queued_at": time.time(), "claim_nonce": secrets.randbits(60) + 1}, path, printer_id)


def queue_project_sequence(targets: list[dict[str, Any]], path: Path | None = None,
                           printer_id: str | None = None) -> None:
    """Remember the plates of a project-scope reprint not yet started (#1008).

    Written after the first plate starts, mirroring queue_copies: ``started``
    counts the plates already started, and /print-again next walks the rest
    in order, each behind its own bed-clear confirmation. Starts nothing.
    A fresh run's plates are a new logical run — the original project's plan
    counters are never touched by reprints.
    """
    if len(targets) <= 1:
        _write_queue(None, path, printer_id)
        return
    first = targets[0]
    _write_queue({"kind": "project_sequence",
                  "project_id": first.get("project_id"),
                  "project_number": first.get("project_number"),
                  "project_run_id": first.get("project_run_id"),
                  "title": first.get("project_title") or first["title"],
                  "entries": [{"job_json": t["job_json"], "gcode": t["gcode"],
                               "title": t["title"], "gcode_sha256": t["gcode_sha256"],
                               "plate_ref": t.get("project_plate_ref"),
                               "plate_suffix": t.get("project_plate_suffix")}
                              for t in targets],
                  "total": len(targets), "started": 1,
                  "queued_at": time.time(), "claim_nonce": secrets.randbits(60) + 1}, path, printer_id)


def pending_copy(path: Path | None = None, printer_id: str | None = None) -> dict[str, Any] | None:
    q = _read_queue(path, printer_id)
    return q if q and int(q.get("started", 0)) < int(q.get("total", 0)) else None


def _queued_claim_copy(queue: dict[str, Any], index: int) -> int:
    """Stable per-queued-entry claim identity, including older saved queues.

    A queue written before claim_nonce existed still has one stable identity:
    a hash of the saved queue, so a repeated tap on the same entry is the
    same claim and a missing fingerprint is still refused separately.
    """
    nonce = queue.get("claim_nonce")
    if type(nonce) is not int or nonce <= 0:
        packed = json.dumps(queue, sort_keys=True, separators=(",", ":")).encode("utf-8")
        nonce = int.from_bytes(hashlib.sha256(packed).digest()[:8], "big") >> 4
    return nonce + index


def _queued_gcode_hash(gcode: Path, expected: Any) -> str:
    """Refuse altered or unidentifiable artifacts before asking to start."""
    from .print_next import NextPlateError, _sha256

    if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise NextPlateError("the queued print has no valid G-code fingerprint; nothing started")
    if _sha256(gcode) != expected:
        raise NextPlateError("the queued G-code changed since it was queued; nothing started. "
                             "Cancel the queue and select the original print again")
    return expected


def next_copy_target(path: Path | None = None, archive: Path | None = None,
                     printer_id: str | None = None) -> dict[str, Any]:
    """Exact target for the next queued copy, re-verified against the archive. Read only."""
    from .print_next import NextPlateError

    q = pending_copy(path, printer_id)
    if q is None:
        raise NextPlateError("no copies are queued")
    archive = (archive or ARCHIVE).resolve()
    if q.get("kind") == "project_sequence":
        entries = q.get("entries") or []
        idx = int(q.get("started", 0))
        if idx >= len(entries):
            raise NextPlateError("the queued project plates are all started")
        entry = entries[idx]
        gcode = Path(entry["gcode"]).resolve()
        job_path = Path(entry["job_json"]).resolve()
        if not gcode.is_file() or not job_path.is_file() or not job_path.is_relative_to(archive):
            raise NextPlateError("the queued plate's files are gone; queue cleared")
        expected = _queued_gcode_hash(gcode, entry.get("gcode_sha256"))
        return {"plan_id": "print-again", "part_id": job_path.parent.name[:60],
                "label": entry["title"], "where": "",
                "title": entry["title"], "copy": _queued_claim_copy(q, idx + 1), "copy_number": idx + 1,
                "quantity": int(q["total"]), "copies": int(q["total"]),
                "reprint": True, "resliced": False, "job_json": str(job_path),
                "gcode": str(gcode), "gcode_sha256": expected, "printer_id": _job_printer_of(job_path),
                "project_sequence": True, "project_id": q.get("project_id"),
                "project_number": q.get("project_number"),
                "project_run_id": q.get("project_run_id"),
                "project_title": q.get("title"),
                "project_plate_ref": entry.get("plate_ref"),
                "project_plate_suffix": entry.get("plate_suffix")}
    gcode = Path(q["gcode"]).resolve()
    job_path = Path(q["job_json"]).resolve()
    if not gcode.is_file() or not job_path.is_file() or not job_path.is_relative_to(archive):
        raise NextPlateError("the queued copy's files are gone; queue cleared")
    n = int(q["started"]) + 1
    expected = _queued_gcode_hash(gcode, q.get("gcode_sha256"))
    # Repeated taps on the same entry must hit the same one-start claim.
    return {"plan_id": "print-again", "part_id": job_path.parent.name[:60], "label": q["title"], "where": "",
            "title": q["title"], "copy": _queued_claim_copy(q, n), "copy_number": n, "quantity": int(q["total"]),
            "copies": int(q["total"]),
            "reprint": True, "resliced": False, "job_json": str(job_path), "gcode": str(gcode),
            "gcode_sha256": expected, "printer_id": _job_printer_of(job_path)}


def mark_copy_started(path: Path | None = None, printer_id: str | None = None) -> None:
    q = _read_queue(path, printer_id)
    if q:
        q["started"] = int(q.get("started", 0)) + 1
        _write_queue(q if q["started"] < int(q.get("total", 0)) else None, path, printer_id)


def cancel_copies(path: Path | None = None, printer_id: str | None = None) -> bool:
    had = bool(_read_queue(path, printer_id))
    _write_queue(None, path, printer_id)
    return had


def next_copy_prompt(finished_filename: str, path: Path | None = None,
                     printer_id: str | None = None) -> str | None:
    """Completion line for a multi-copy reprint, or None when this file isn't the queued one.

    Uploaded names embed the G-code SHA-256, so the match is exact."""
    q = pending_copy(path, printer_id)
    if q is None:
        return None
    if q.get("kind") == "project_sequence":
        entries = q.get("entries") or []
        started = int(q.get("started", 0))
        if not 1 <= started <= len(entries):
            return None
        done = entries[started - 1]
        if not done.get("gcode_sha256") or done["gcode_sha256"] not in str(finished_filename or ""):
            return None
        ref = done.get("plate_ref") or done.get("plate_suffix") or ""
        head = f"Plate {_shown_ref(ref)} of project {q.get('project_number')} ({_shown(q.get('title'))}) is done."
        if started < len(entries):
            nxt = entries[started]
            nref = nxt.get("plate_ref") or nxt.get("plate_suffix") or ""
            return (f"{head} Clear the bed, then type `/print-again next` for plate "
                    f"{_shown_ref(nref)} ({_shown(nxt['title'])}). `/print-again stop` drops the remaining plates.")
        return f"{head} That was the last plate of the queued project run."
    if not q.get("gcode_sha256") or q["gcode_sha256"] not in str(finished_filename or ""):
        return None
    started, total = int(q["started"]), int(q["total"])
    left = total - started
    rest = ""
    if left > 0:
        # Updated remaining figures for the copies still to go (#438); unknown stays absent.
        seconds, grams = _copy_figures(q.get("gcode"))
        summary = _summary()
        bits = []
        if _known(seconds):
            bits.append(f"~{summary.human(seconds * left)} printing "
                        f"(plus ~{summary.human(summary.WARMUP_S)} warmup per copy)")
        if _known(grams):
            bits.append(f"~{grams * left:g} g filament")
        if bits:
            rest = f" Still to print: {left} {'copy' if left == 1 else 'copies'} ({', '.join(bits)})."
    return (f"Copy {started} of {total} of {_shown(q['title'])} is done.{rest} "
            f"Clear the bed, then type `/print-again next` for copy {started + 1}. "
            "`/print-again stop` drops the remaining copies.")


def _moonraker_idle_view(printer_id: str) -> dict[str, Any]:
    """The clear_job.safe_idle Moonraker shape, read from one roster printer's Moonraker (#335).

    clear_job.moonraker() shells to the configured printer's control tool, so
    a routed reboot reads the same facts (Klipper ready, print standby, heater
    targets) from the target printer's own Moonraker instead.
    """
    data = _send("/printer/objects/query?print_stats&extruder&heater_bed&webhooks", printer_id=printer_id)
    s = (data.get("result") or {}).get("status") or {}
    return {"state": str((s.get("webhooks") or {}).get("state") or "unknown"),
            "print": {"state": str((s.get("print_stats") or {}).get("state") or "unknown")},
            "extruder": {"target": (s.get("extruder") or {}).get("target")},
            "bed": {"target": (s.get("heater_bed") or {}).get("target")}}


def server_restart(printer_id: str | None = None) -> None:
    """Restart one printer's Moonraker (POST /server/restart).

    Moonraker re-reads its configuration as it comes back up, which is
    what makes an edited config file take effect (the firmware channel
    switch in print_handy.firmware_update restarts this way, through
    print_handy.printer_control). The reply proves nothing by itself:
    Moonraker may drop the connection as it goes down, so callers
    verify from a fresh read afterwards.
    """
    _send("/server/restart", method="POST", timeout=15, printer_id=printer_id)


def force_reboot(
    wait_grace_s: float = 30,
    max_wait_s: float = 120,
    poll_s: float = 2.0,
    gcode_sender=None,
    moonraker_reader=None,
    native_reader=None,
    state_reader=None,
    printer_id: str | None = None,
) -> tuple[bool, str]:
    """Send the ZMod REBOOT macro once, then require Moonraker and native idle with zero targets."""
    st = (state_reader or (lambda: status(printer_id)))()
    if st.get("state") == "printing":
        return False, "Refused: it's actively printing. Use /print-stop first if you really want it dead. Nothing sent."
    from print_handy.core.clear_job import safe_idle

    if gcode_sender is not None:
        gcode_sender("REBOOT")
    else:
        try:
            _send("/printer/gcode/script", method="POST", data={"script": "REBOOT"}, timeout=15,
                  printer_id=printer_id)
        except Exception as exc:
            # REBOOT drops the connection by design; the safe-idle wait below
            # decides success (duckcatgnaf #1432).
            __import__("logging").getLogger(__name__).info("REBOOT macro call ended without a reply: %r", exc)

    def default_mr():
        if printer_id:
            return _moonraker_idle_view(printer_id)
        from print_handy.core.clear_job import moonraker
        return moonraker()

    def default_native():
        return native_detail(printer_id)

    mr_read = moonraker_reader or default_mr
    nat_read = native_reader or default_native
    time.sleep(wait_grace_s)
    deadline = time.monotonic() + max_wait_s
    log_reboot_failure = repeated_failure("Reboot idle check failed", logger=__import__("logging").getLogger(__name__))
    while time.monotonic() < deadline:
        try:
            m, n = mr_read(), nat_read()
            if isinstance(m, dict) and isinstance(n, dict) and safe_idle(m, n):
                return True, "Restart complete. The printer is idle with heaters off."
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            log_reboot_failure(exc)
        time.sleep(poll_s)
    return False, f"Restart sent, but the printer didn't report idle within {wait_grace_s + max_wait_s:.0f}s. Check the printer screen. Not retrying."
