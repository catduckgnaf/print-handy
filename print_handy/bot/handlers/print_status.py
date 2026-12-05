"""The print status chat handler (#1475).

/print-status: how the current print is going, on demand — the listener
only posts when it decides to. Read-only: state, progress, time left,
layer, temperatures and a current camera frame, read the way every
listener family reads status (``print_stop.status`` routes Moonraker,
Bambu LAN and the family adapters; the family normalised status and one
Moonraker heater query fill in the temperatures it drops).

When a print is running, the answer offers Pause and Stop buttons (Resume
when paused). Those buttons follow the existing confirm rules: Pause is
the one deliberate tap the alert buttons already use, Stop asks its own
confirm question first, exactly like /print-stop.
"""
import logging
import asyncio, time, uuid

from .common import (
    _adapter_for, _command_matches, _is_bot_platform, _live_key_for, _pkw,
    _printer_label, _routed_form, _routed_printer_id, _undecided_printer_ids,
)

logger = logging.getLogger(__name__)

ACTIVE = ("printing", "paused")
KEEP_LABEL = "Keep printing"


def _fmt_duration(seconds):
    try:
        s = int(float(seconds))
    except (TypeError, ValueError):
        return None
    if s < 0:
        return None
    if s >= 3600:
        return f"{s // 3600}h {s % 3600 // 60:02d}m"
    return f"{s // 60}m {s % 60:02d}s"


def _time_left(st):
    """Seconds left: the family's own remaining figure, else estimated from progress."""
    remaining_min = st.get("remaining_min")
    if isinstance(remaining_min, (int, float)) and not isinstance(remaining_min, bool):
        return remaining_min * 60
    progress, duration = st.get("progress"), st.get("print_duration")
    if (isinstance(progress, (int, float)) and isinstance(duration, (int, float))
            and 0 < progress < 1 and duration > 0):
        return duration * (1 - progress) / progress
    return None


def _enrich(st, pid):
    """Fill temperatures / remaining time the reduced status dict drops. Fail-soft."""
    if st.get("hotend_c") is not None or st.get("bed_c") is not None:
        return st
    try:
        from print_handy.runtime import family_control
        adapter = family_control.adapter_for(pid)
        if family_control.connection_of(adapter) in family_control.FAMILY_CONNECTIONS:
            full = family_control.status_fn_for(adapter)()
            for key in ("hotend_c", "bed_c", "hotend_target_c", "bed_target_c", "remaining_min"):
                if full.get(key) is not None:
                    st[key] = full[key]
            return st
    except Exception:
        logger.debug("family status enrichment failed", exc_info=True)
    try:  # Moonraker: one heater query alongside the job query
        from print_handy.runtime import print_stop
        data = print_stop._send("/printer/objects/query?extruder=temperature,target"
                                "&heater_bed=temperature,target", **_pkw(pid))
        s = (data.get("result") or {}).get("status") or {}
        ext, bed = s.get("extruder") or {}, s.get("heater_bed") or {}
        st["hotend_c"], st["hotend_target_c"] = ext.get("temperature"), ext.get("target")
        st["bed_c"], st["bed_target_c"] = bed.get("temperature"), bed.get("target")
    except Exception:
        logger.debug("Moonraker heater read failed", exc_info=True)
    return st


def _camera_frame(st, pid):
    """A current camera frame path, or None. Best-effort, never fails the status."""
    if st.get("camera_image_path"):  # Bambu: the status read already grabbed one (#294)
        return st["camera_image_path"]
    try:
        import urllib.request

        from print_handy import settings
        from print_handy.runtime import _config
        url = None
        data = settings.current()
        if pid:
            try:
                url = settings.by_id(pid, data).get("camera_snapshot_url")
            except Exception:
                logger.warning("print status could not read the camera URL for %s", pid, exc_info=True)
                url = None
        url = url or (data.get("services") or {}).get("camera_snapshot_url")
        if not url:
            return None
        with urllib.request.urlopen(url, timeout=5) as resp:
            image = resp.read()
        if not image:
            return None
        folder = _config.state_dir() / "status-frames"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"frame-{int(time.time())}.jpg"
        path.write_bytes(image)
        return str(path)
    except Exception:
        logger.debug("status camera frame failed", exc_info=True)
        return None


def status_text(st, label):
    """The status answer: state, file, progress, time left, layer, temperatures."""
    state = str(st.get("state") or "unknown")
    lines = [f"**{label}** — {state}"]
    if st.get("filename"):
        lines.append(f"File: {st['filename']}")
    bits = []
    progress = st.get("progress")
    if isinstance(progress, (int, float)) and not isinstance(progress, bool):
        bits.append(f"{progress * 100:.0f}% done")
    left = _time_left(st)
    if left is not None and state in ACTIVE:
        bits.append(f"about {_fmt_duration(left)} left")
    elapsed = _fmt_duration(st.get("print_duration"))
    if elapsed and state in ACTIVE:
        bits.append(f"{elapsed} elapsed")
    if st.get("layer") and st.get("total_layer"):
        bits.append(f"layer {st['layer']}/{st['total_layer']}")
    if bits:
        lines.append(" · ".join(bits))
    temps = []
    for key, target_key, name in (("hotend_c", "hotend_target_c", "Nozzle"),
                                  ("bed_c", "bed_target_c", "Bed")):
        value = st.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            target = st.get(target_key)
            temps.append(f"{name} {value:.0f}°C" + (f" / {target:.0f}°C" if target else ""))
    if temps:
        lines.append(" · ".join(temps))
    return "\n".join(lines)


def _pause(control, pid, filename):
    """One pause for the confirmed file, through the path its family uses.

    Every send goes through the printer_control service or an existing
    entry point (the alert buttons), never around them: Bambu LAN and the
    adapter-control families (OctoPrint, PrusaLink, Elegoo SDCP, stock
    Flashforge) pause through the service, Moonraker through the camera
    alert's Pause path (which re-reads, sends once and reads back).
    """
    if control.is_bambu_lan():
        return control.pause(filename)[1]
    try:
        from print_handy.runtime import family_control
        adapter = family_control.adapter_for(pid)
        if family_control.connection_of(adapter) in family_control.FAMILY_CONNECTIONS:
            return control.pause(filename)[1]
    except Exception:
        logger.debug("status pause family check failed", exc_info=True)
    from print_handy.runtime import print_alert_buttons as pab
    # The alert names its printer always, the default included: an alert
    # with no printer_id reads as a legacy one, refused on a multi-printer
    # roster (#1524 review). ``command`` marks a chat-typed pause, whose
    # failure reply says how to retry instead of reposting a camera alert.
    alert = {"kind": "visual", "filename": filename, "command": True}
    owner = _real_printer_id(pid)
    if owner:
        alert["printer_id"] = owner
    return pab.handle_click("pause", alert)


def _real_printer_id(pid):
    """The roster id for a routed-form pid: the default printer's own id for None."""
    if pid:
        return str(pid)
    try:
        from print_handy import settings
        from print_handy.runtime import _config
        default = settings.default_printer_id(_config.cfg())
        return str(default) if default else None
    except Exception:
        logger.debug("default printer id unavailable", exc_info=True)
        return None


def _duration_s(status):
    """print_duration as seconds, or None when the status does not carry one."""
    value = (status or {}).get("print_duration")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _job_identity(status):
    """Per-print identifier from a status snapshot, or '' when unavailable."""
    for key in ("identity", "job_id"):
        value = (status or {}).get(key)
        if value is not None and not isinstance(value, bool):
            text = str(value).strip()
            if text:
                return text
    return ""


def _still_the_asked_job(asked, now):
    """True when ``now`` is still the exact job instance the prompt asked about.

    Filename and nondecreasing duration cannot distinguish a later print of
    the same file once its duration catches up. Require a matching per-job
    identifier on both snapshots (failing closed when none is available),
    and still reject duration resets or paused-state drift when durations
    are present.
    """
    asked_file = str((asked or {}).get("filename") or "")
    now_file = str((now or {}).get("filename") or "")
    if not asked_file or asked_file != now_file:
        return False
    asked_id = _job_identity(asked)
    now_id = _job_identity(now)
    if not asked_id or not now_id or asked_id != now_id:
        return False
    then_s, now_s = _duration_s(asked), _duration_s(now)
    if then_s is not None and now_s is not None:
        if now_s + 1 < then_s:
            return False
        if asked.get("state") == "paused" and now.get("state") == "paused" and 1 < abs(now_s - then_s):
            return False
    return True


def _stale_status_prompt(asked, now, answer):
    """Why a print-status button must not act, or None when it still may."""
    if not _still_the_asked_job(asked, now):
        state = now.get("state") or "unknown"
        asked_file = str((asked or {}).get("filename") or "")
        now_file = str((now or {}).get("filename") or "")
        if asked_file and asked_file == now_file and (not _job_identity(asked) or not _job_identity(now)):
            return f"Could not verify the active print instance (printer is {state}). Nothing sent."
        return (f"That question was for an earlier print. The printer is now {state}. "
                "Nothing sent.")
    if answer == "Resume" and now.get("state") != "paused":
        return (f"That question was for a paused print. The printer is "
                f"{now.get('state') or 'unknown'}. Nothing sent.")
    if answer == "Pause" and now.get("state") != "printing":
        return (f"That question was for a running print. The printer is "
                f"{now.get('state') or 'unknown'}. Nothing sent.")
    if answer == "Stop" and now.get("state") not in ACTIVE:
        return (f"That question was for an active print. The printer is "
                f"{now.get('state') or 'unknown'}. Nothing sent.")
    return None


def _act_if_same_job(pid, asked, answer, act):
    """Re-read, check the prompt still names the asked job, then act, all under the
    printer's control lock. Returns (skip reason or None, reply text).

    Every Print Handy start (print_now) holds the same interprocess control
    lock, so no Print Handy start can land between this check and the send.
    This is not atomic on the printer: Moonraker, Bambu LAN and the other
    families take pause, resume and cancel with no job argument, so a print
    of the same file started from outside Print Handy (printer screen,
    Mainsail) after the asked job ends can still receive the command. The
    reply therefore never claims the command reached the asked job: after
    sending, the printer is read once more and a different job identity is
    named in the reply. A lock held by another control action refuses
    instead of waiting.
    """
    from print_handy.runtime import print_control, print_stop
    lock = print_control._lock_for(_real_printer_id(pid))
    if not lock.acquire(blocking=False):
        return ('print status control busy',
                'Another printer control action is in flight. Nothing sent.')
    try:
        try:
            fresh = print_stop.status(**_pkw(pid))
        except Exception:
            logger.exception('/print-status could not re-read the printer')
            return 'print status read failed', 'Could not read the printer right now. Nothing sent.'
        stale = _stale_status_prompt(asked, fresh, answer)
        if stale:
            return 'print status prompt stale', stale
        result = act()
        return None, result + _job_changed_note(pid, asked)
    finally:
        lock.release()


JOB_CHANGED_NOTE = (" The printer now reports a different print of {name} than the one you were "
                    "asked about, so the command may have reached that print. Check the printer.")


def _job_changed_note(pid, asked):
    """Text to add when the printer reports another job of the asked file after the send.

    Read-only and best effort: an unreadable printer or a status without a
    job identity adds nothing, since there is nothing to compare."""
    from print_handy.runtime import print_stop
    try:
        after = print_stop.status(**_pkw(pid))
    except Exception:
        logger.debug('/print-status post-send read failed', exc_info=True)
        return ''
    asked_id, after_id = _job_identity(asked), _job_identity(after)
    asked_file = str((asked or {}).get('filename') or '')
    if (asked_id and after_id and after_id != asked_id
            and str((after or {}).get('filename') or '') == asked_file):
        return JOB_CHANGED_NOTE.format(name=asked_file or 'this file')
    return ''


def _resume(control, filename):
    """One resume for the confirmed paused file, through the service (as /print-resume)."""
    return control.resume(filename)[1]


async def _ask(adapter, source, metadata, live_key, question, choices):
    """One button question through the prompt registry (the print_stop pattern)."""
    from print_handy.core.prompts import gateway as _prompts
    from print_handy.core import prompts as _prompt_wait
    from print_handy.runtime import _config
    cm = _prompts()
    cid = uuid.uuid4().hex
    session_key = f'print-status:{source.chat_id}:{source.thread_id}'
    cm.register(cid, live_key or session_key, question, choices)
    try:
        sent = await adapter.send_clarify(chat_id=str(source.chat_id), question=question,
                                          choices=choices, clarify_id=cid,
                                          session_key=session_key, metadata=metadata)
        if not getattr(sent, 'success', False):
            raise RuntimeError('button delivery failed')
        return await _prompt_wait.await_answer(
            cid, _config.safety_confirm_timeout_s() if _config else 600, registry=cm)
    finally:
        cm.resolve_gateway_clarify(cid, cm.CANCELLED)


async def print_status_dispatch(event, gateway, **kwargs):
    """/print-status: the current print's state, progress, time left, layer, temps and camera."""
    source = getattr(event, 'source', None)
    text = str(getattr(event, 'text', '')).strip()
    if not _command_matches(text, '/print-status', True):
        return None
    if (source is None or not _is_bot_platform(source)
            or getattr(event, 'internal', False) or getattr(source, 'is_bot', False)):
        return None
    if not getattr(source, 'user_id', None) or not gateway._is_user_authorized_for_source(source):
        return None
    adapter = _adapter_for(gateway, source)
    if adapter is None:
        return {'action': 'skip', 'reason': 'print status UI delivery unavailable'}
    metadata = {'thread_id': source.thread_id} if source.thread_id else None
    pid = _routed_printer_id(source, gateway)
    wanted = text[len('/print-status'):].strip()
    if wanted:  # the slash form's optional printer option arrives as its roster id
        known = {entry.get('id') for entry in _roster()}
        if wanted in known:
            pid = _routed_form(wanted)
        else:
            await adapter.send(chat_id=source.chat_id, metadata=metadata,
                               content=f'No printer named {wanted} here. Nothing was read.')
            return {'action': 'skip', 'reason': 'print status unknown printer'}
    from print_handy.runtime import print_stop
    try:
        st = await asyncio.to_thread(print_stop.status, **_pkw(pid))
    except Exception:
        logger.exception('/print-status could not read the printer')
        await adapter.send(chat_id=source.chat_id, metadata=metadata,
                           content='Could not read the printer right now. Nothing was changed.')
        return {'action': 'skip', 'reason': 'print status read failed'}
    st = await asyncio.to_thread(_enrich, st, pid)
    label = _label_for(source, gateway, pid)
    frame = await asyncio.to_thread(_camera_frame, st, pid)
    content = status_text(st, label)
    if frame:
        content += f"\nMEDIA:{frame}"
    await adapter.send(chat_id=source.chat_id, metadata=metadata, content=content)
    state = str(st.get('state') or 'unknown')
    if state not in ACTIVE:
        return {'action': 'skip', 'reason': 'print status shown'}
    filename = st.get('filename') or ''
    asked = dict(st)
    live_key = _live_key_for(source, gateway, _channel_pid(source, gateway, pid))
    if state == 'printing':
        choices = ['Pause', 'Stop', KEEP_LABEL]
        question = f'Pause or stop {filename or "this print"}?'
    else:
        choices = ['Resume', 'Stop', KEEP_LABEL]
        question = f'Resume or stop {filename or "this print"}?'
    answer = await _ask(adapter, source, metadata, live_key, question, choices)
    if answer in ('Pause', 'Resume'):
        from print_handy import printer_control
        control = printer_control.for_printer(pid)
        if answer == 'Pause':
            act = lambda: _pause(control, pid, filename)  # noqa: E731
        else:
            act = lambda: _resume(control, filename)  # noqa: E731
        reason, result = await asyncio.to_thread(_act_if_same_job, pid, asked, answer, act)
        await adapter.send(chat_id=source.chat_id, metadata=metadata, content=result)
        if reason:
            return {'action': 'skip', 'reason': reason}
    elif answer == 'Stop':
        # /print-stop's rule: the stop itself takes a confirm question.
        confirm = await _ask(adapter, source, metadata, live_key,
                             f'Stop {filename or "this print"}? It cannot be resumed from here.',
                             ['Stop the print', KEEP_LABEL])
        if confirm == 'Stop the print':
            from print_handy import printer_control
            control = printer_control.for_printer(pid)
            reason, result = await asyncio.to_thread(
                _act_if_same_job, pid, asked, 'Stop', lambda: control.cancel(filename)[1])
            await adapter.send(chat_id=source.chat_id, metadata=metadata, content=result)
            if reason:
                return {'action': 'skip', 'reason': reason}
    return {'action': 'skip', 'reason': 'print status shown'}


def _roster():
    try:
        from print_handy import settings
        return settings.current().get('printers') or []
    except Exception:
        logger.warning("print status could not read the printer roster", exc_info=True)
        return []


def _channel_pid(source, gateway, pid):
    from .common import _channel_printer_id
    # The printer the command named wins (review of #1484); the channel's
    # own printer only fills in when none was named.
    return pid or _channel_printer_id(source, gateway)


def _label_for(source, gateway, pid):
    channel_pid = _channel_pid(source, gateway, pid)
    return _printer_label(channel_pid) if channel_pid else 'Printer'


# --- handler interface (#1323) ---
from ._gates import command_gate  # noqa: E402

match = command_gate('/print-status', True)
handle = print_status_dispatch
handle.dispatch_gate = match
