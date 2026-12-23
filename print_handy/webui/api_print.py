"""Header-token slice-and-start for one inbox model (#2130).

``POST /api/printers/<id>/print`` takes a JSON body::

    {"file": "<inbox name>", "slot": 3, "bed_c": 40, "bed_clear_confirmed": true}

and answers 202 ``{"ok": true, "job": "<id>", ...}`` once the request is
checked and queued. The work then runs on a background thread, one job per
printer, in two child processes:

1. ``model_job inbox-slice`` slices the inbox file for that printer and
   slot (``jobs/inbox_slice.py``), with ``bed_c`` as this job's bed target
   for the first and later layers. The saved material defaults, Spoolman
   and the hardware record are unchanged.
2. ``model_job print-now <gcode> --bed-clear-sha256 <sha>
   --bed-clear-printer <id>`` starts exactly the G-code step 1 wrote,
   through every launch gate print-now has. The caller's
   ``bed_clear_confirmed`` is bound to that SHA-256 and this printer.
   ``--yolo`` is never passed.

``GET /api/printers/<id>/print/<job>`` reads the job: ``queued``,
``slicing``, ``starting``, ``started``, ``refused`` (nothing started) or
``uncertain`` (the start may have reached the printer; check it before
anything else, nothing is retried). print-now's result is read the way
print_next reads it: ``refused`` only when its output ends with a
``REFUSED:`` line, ``started`` only for exit 0 with no unresolved or
unreadable ``START READBACK`` outcome, and ``uncertain`` for everything
else (a timeout, a crash, a kill, a submission that may have reached the
printer). After an ``uncertain`` job the printer answers 409 here while
its launch lease is still held, until the start is settled: the printer
listener settles it by itself when the printer shows that file printing,
or releases it once the printer gives up on it; otherwise whoever runs
Print Handy settles it on the server.

Refusals before anything runs: 403 while ``[webui] controls_enabled`` is
off, 404 for an unknown printer, 400 for a missing or bad ``file``,
``slot`` (one the printer record shows no usable spool in, too), ``bed_c``
or ``bed_clear_confirmed``, and 409 while the printer is
not provably idle or already has a job here. A question the pipeline would
ask (units for a small STL, colors, filament warnings) ends the job as
``refused`` with the reason; nothing is answered for the operator.

Authorization is the route's ``header`` policy (routes.py), as for every
other printer control. The job table lives in this process only.
"""
from __future__ import annotations

import json
import logging
import math
import secrets
import subprocess
import sys
import threading
import time

from .. import printers, settings
from . import controls as controls_module
from . import upload as upload_module

log = logging.getLogger(__name__)

MODEL_JOB_MODULE = "print_handy.core.model_job"
SLICE_TIMEOUT_S = 30 * 60
START_TIMEOUT_S = 420  # print_next.START_TIMEOUT_S: the same start, the same patience
ACTIVE = ("queued", "slicing", "starting")
FINAL = ("started", "refused", "uncertain")
_KEEP_FINISHED = 50
_TAIL_CHARS = 1500

_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()


class _Refused(Exception):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code
        self.reason = reason


def default_run(argv, timeout):
    """(returncode, text) for one child process; returncode None on a timeout."""
    try:
        proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout, cwd=str(settings.ROOT), check=False)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or b""
        return None, (out.decode(errors="replace") if isinstance(out, bytes) else str(out))
    return proc.returncode, proc.stdout.decode(errors="replace")


def default_idle_check(printer_id):
    """Raise unless the printer is provably idle and ready (print_next's own check)."""
    from ..runtime.print_next import live_idle_check
    live_idle_check(printer_id)


def default_slot_check(printer_id, slot):
    """Raise ValueError unless ``slot`` holds a spool on ``printer_id``'s record (the chat's own resolver)."""
    from ..core import printer_state
    from ..jobs.filament import resolve_filament_selection
    try:
        state = printer_state.load(printer_id)
    except (OSError, ValueError) as exc:
        raise ValueError(f"the printer record cannot be read ({exc})") from None
    resolve_filament_selection(state, {"slot": slot})


def default_lease_check(printer_id):
    """The printer's held submitting/uncertain launch lease row, or None (print-now's own hold)."""
    from ..core import launch_state
    return launch_state.held(printer_id)


def _start_state(code, text):
    """started, refused or uncertain for one print-now run, read as print_next reads it."""
    from ..runtime import print_next
    if code is None:
        return "uncertain"
    if code != 0:
        # Only an explicit terminal REFUSED line means nothing started; a crash, a kill or a
        # submission that failed after it may have reached the printer is uncertain.
        return "refused" if print_next.explicit_refusal(text) else "uncertain"
    if (print_next.start_unresolved(print_next.start_outcome(text)) or print_next.outcome_unreadable(text)
            or any(line.startswith("UNCERTAIN:") for line in str(text or "").splitlines())):
        return "uncertain"
    return "started"


def _tail(text):
    lines = [line for line in str(text or "").strip().splitlines() if line.strip()]
    return "\n".join(lines[-6:])[-_TAIL_CHARS:]


def _last_line(text, prefix):
    for line in reversed(str(text or "").splitlines()):
        if line.startswith(prefix):
            return line[len(prefix):]
    return None


def _number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _validate(data, printer_id, body, adapter, slot_check):
    """(entry, inbox path, slot, bed_c) or _Refused; nothing runs on a refusal."""
    try:
        entry, view = controls_module._resolve(data, printer_id)
    except controls_module.ControlError as exc:
        raise _Refused(exc.code, exc.reason) from None
    if not isinstance(body, dict):
        raise _Refused(400, "the body must be a JSON object. Nothing started.")
    if body.get("bed_clear_confirmed") is not True:
        raise _Refused(400, 'starting a print needs "bed_clear_confirmed": true, your confirmation '
                            "that the bed is clear. Nothing started.")
    name = body.get("file")
    if not isinstance(name, str) or not name.strip():
        raise _Refused(400, "file must name a model in the upload inbox. Nothing started.")
    if name not in {row[0] for row in upload_module.list_inbox(data)}:
        raise _Refused(400, f"{name!r} is not in the upload inbox. Nothing started.")
    slot = body.get("slot")
    if isinstance(slot, bool) or not isinstance(slot, int) or slot < 1:
        raise _Refused(400, "slot must be a filament slot number from 1. Nothing started.")
    try:
        slot_check(entry["id"], slot)
    except ValueError as exc:
        reason = " ".join(str(exc).split()) or "it holds no usable spool"
        raise _Refused(400, f"slot {slot} cannot be used: {reason}. Nothing started.") from None
    bed_c = body.get("bed_c")
    if bed_c is not None:
        adapter = adapter or printers.get(entry["model"], view)
        limit = controls_module.temperature_limit(adapter, view, "bed", entry["id"])
        if not _number(bed_c) or not 1 <= float(bed_c) <= limit:
            raise _Refused(400, f"bed_c must be a number from 1 to {limit:g} °C for this printer. "
                                "Nothing started.")
    return entry, upload_module.inbox_dir(data) / name, slot, bed_c


def _public(job):
    return {key: job[key] for key in ("job", "printer_id", "file", "slot", "bed_c", "state",
                                      "detail", "gcode_sha256", "created_at", "updated_at")
            if key in job}


def _set(job, **fields):
    with _LOCK:
        job.update(fields, updated_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))


def _prune_locked():
    done = [key for key, job in _JOBS.items() if job["state"] in FINAL]
    for key in done[:max(0, len(done) - _KEEP_FINISHED)]:
        _JOBS.pop(key, None)


def _held_by_uncertain(printer_id, lease_check):
    """The newest uncertain job here for this printer while its launch lease is still held, or None."""
    with _LOCK:
        uncertain = [job for job in _JOBS.values()
                     if job["printer_id"] == printer_id and job["state"] == "uncertain"]
    if not uncertain:
        return None
    try:
        held = lease_check(printer_id)
    except Exception:  # fail closed: an unreadable lease still holds the printer
        log.warning("could not read the launch lease of %s", printer_id, exc_info=True)
        held = True
    return max(uncertain, key=lambda job: job["updated_at"]) if held else None


def start(data, printer_id, body, *, adapter=None, idle_check=None, run=None, slot_check=None,
          lease_check=None, background=True):
    """(code, payload) for POST /api/printers/<id>/print."""
    idle_check = default_idle_check if idle_check is None else idle_check
    slot_check = default_slot_check if slot_check is None else slot_check
    lease_check = default_lease_check if lease_check is None else lease_check
    run = default_run if run is None else run
    try:
        entry, path, slot, bed_c = _validate(data, printer_id, body, adapter, slot_check)
        with _LOCK:
            busy = next((job for job in _JOBS.values()
                         if job["printer_id"] == entry["id"] and job["state"] in ACTIVE), None)
        if busy is not None:
            raise _Refused(409, f"this printer already has a print job here ({busy['job']}, "
                                f"{busy['state']}). Nothing started.")
        earlier = _held_by_uncertain(entry["id"], lease_check)
        if earlier is not None:
            raise _Refused(409, f"an earlier start here is uncertain ({earlier['job']}, {earlier['file']}), "
                                "so nothing new starts until it is settled. That happens by itself when the "
                                "printer shows that file printing (or in its job history), or about a minute "
                                "after the printer gives up on it. If it stays blocked, ask whoever runs "
                                "Print Handy to settle it on the server. Nothing started.")
        try:
            idle_check(entry["id"])
        except Exception as exc:  # fail closed: not provably idle is busy
            reason = " ".join(str(exc).split()) or type(exc).__name__
            raise _Refused(409, f"the printer is not ready to start: {reason}. Nothing started.") from None
        now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        job = {"job": secrets.token_hex(8), "printer_id": entry["id"], "file": path.name,
               "slot": slot, "bed_c": bed_c, "state": "queued", "detail": "waiting to slice",
               "created_at": now, "updated_at": now}
        with _LOCK:
            # Checked again under the lock: two requests can pass the first look together.
            if any(other["printer_id"] == entry["id"] and other["state"] in ACTIVE
                   for other in _JOBS.values()):
                raise _Refused(409, "this printer already has a print job here. Nothing started.")
            _prune_locked()
            _JOBS[job["job"]] = job
    except _Refused as refusal:
        return refusal.code, {"ok": False, "reason": refusal.reason}
    with _LOCK:
        answer = {"ok": True, **_public(job)}
    if background:
        threading.Thread(target=_work, args=(job, path, run), name=f"api-print-{job['job']}",
                         daemon=True).start()
    else:
        _work(job, path, run)
    return 202, answer


def _work(job, path, run):
    """Slice, then start: each step once, never retried."""
    try:
        _set(job, state="slicing", detail="slicing")
        argv = [sys.executable, "-m", MODEL_JOB_MODULE, "inbox-slice", str(path),
                "--printer-id", job["printer_id"], "--slot", str(job["slot"])]
        if job.get("bed_c") is not None:
            argv += ["--bed-c", f"{float(job['bed_c']):g}"]
        code, text = run(argv, SLICE_TIMEOUT_S)
        if code is None:
            _set(job, state="refused", detail="slicing timed out. Nothing started.")
            return
        raw = _last_line(text, "INBOX SLICED ")
        result = None
        if code == 0 and raw:
            try:
                result = json.loads(raw)
            except ValueError:
                result = None
        if not isinstance(result, dict) or not result.get("gcode") or not result.get("gcode_sha256"):
            _set(job, state="refused", detail=_tail(text) or "slicing failed. Nothing started.")
            return
        _set(job, state="starting", detail="starting", gcode_sha256=result["gcode_sha256"])
        argv = [sys.executable, "-m", MODEL_JOB_MODULE, "print-now", str(result["gcode"]),
                "--bed-clear-sha256", str(result["gcode_sha256"]), "--bed-clear-printer", job["printer_id"]]
        code, text = run(argv, START_TIMEOUT_S)
        state = _start_state(code, text)
        if code is None:
            _set(job, state=state, detail="print-now timed out after the start may have been sent. "
                                          "Check the printer before doing anything else. Not retried.")
        elif state == "started":
            _set(job, state=state, detail=_tail(text) or "started")
        elif state == "refused":
            _set(job, state=state, detail=_tail(text))
        else:
            _set(job, state=state, detail=_tail(text) or f"print-now exited {code} with no output; the start "
                                                         "may have reached the printer. Check it before doing "
                                                         "anything else. Not retried.")
    except Exception as exc:  # the job never stays active forever
        log.warning("api print job %s failed", job.get("job"), exc_info=True)
        final = "uncertain" if job.get("state") == "starting" else "refused"
        _set(job, state=final, detail=f"{type(exc).__name__}: {exc}")


def status(data, printer_id, job_id):
    """(code, payload) for GET /api/printers/<id>/print/<job>."""
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None or job["printer_id"] != printer_id:
            return 404, {"ok": False, "reason": f"no print job {job_id!r} for printer {printer_id!r} "
                                                "in this Web UI process"}
        return 200, {"ok": True, **_public(job)}


def _reset_for_tests():
    with _LOCK:
        _JOBS.clear()
