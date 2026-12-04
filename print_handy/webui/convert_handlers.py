"""HTTP handlers for ``/convert`` (#1986).

GET shows the form or one conversion's result. POST receives the file
through the Upload page's ``_receive_upload`` and saves it with
``save_upload``. Sending to the printer is ``POST /convert/send`` and
does nothing unless the confirm box is ticked.
"""
from __future__ import annotations

import logging
import re
import threading
from urllib.parse import parse_qs, urlparse

from ..core import start_truth
from . import convert as convert_module
from . import upload as upload_module

logger = logging.getLogger(__name__)


def _field(fields, name):
    values = (fields or {}).get(name) or []
    return values[0] if values else ""


def _query_id(handler):
    query = parse_qs(urlparse(handler.path).query)
    values = query.get("id") or []
    return values[0] if values else ""


def convert_page(handler):
    data = handler.server.settings_data
    conversion_id = _query_id(handler)
    if conversion_id:
        record = convert_module.load_record(data, conversion_id)
        if record is None:
            handler._html_refusal(404, "that conversion is not on this machine", "/convert")
            return
        handler._send(200, convert_module.render_result(
            data, record, form_token=handler._form_token()),
            "text/html; charset=utf-8")
        return
    handler._send(200, convert_module.render_form(
        data, form_token=handler._form_token()), "text/html; charset=utf-8")


def convert_post(handler, form):
    """POST /convert. ``form`` is None: the body is multipart."""
    if form is not None:
        handler._html_refusal(400, "attach the model file", "/convert")
        return

    def handle(fields, files):
        data = handler.server.settings_data
        if not files:
            handler._send(200, convert_module.render_form(
                data, form_token=handler._form_token(),
                error="No file was attached. Nothing was saved."),
                "text/html; charset=utf-8")
            return
        saved, reason = upload_module.save_upload(data, files[0][0], files[0][1])
        if saved is None:
            handler._html_refusal(
                507 if reason and reason.startswith(upload_module.INBOX_FULL) else 400,
                reason or "the file was not saved", "/convert")
            return
        record = convert_module.convert_saved(
            data, saved,
            printer_id=_field(fields, "printer").strip(),
            quality=_field(fields, "quality").strip(),
            material=_field(fields, "material").strip())
        handler._redirect(f"/convert?id={record['id']}")

    refused = handler._receive_upload(handle)
    if refused:
        headers = [("Retry-After", "30")] if refused[0] == 503 else []
        handler._send(refused[0], convert_module.render_form(
            handler.server.settings_data, form_token=handler._form_token(),
            error=refused[1]), "text/html; charset=utf-8", headers=headers)


def convert_file_route(handler, rest):
    parts = (rest or "").split("/", 1)
    conversion_id = parts[0]
    extra = parts[1] if len(parts) > 1 else ""
    found = convert_module.file_for(handler.server.settings_data, conversion_id, extra)
    if found is None:
        handler._html_refusal(404, "that file is not part of this conversion", "/convert")
        return
    path, content_type, name = found
    headers = [("Cache-Control", "no-store")]
    if not content_type.startswith("image/"):
        safe = re.sub(r'[\x00-\x1f\x7f"\\;]', "_", str(name))
        headers.insert(0, ("Content-Disposition", f'attachment; filename="{safe}"'))
    handler._send_file(path, content_type, headers=headers)


_SEND_LOCK = threading.Lock()


def _remember_send(data, record, outcome, kind, message):
    """Save what a send attempt did, so a reload shows it instead of sending again."""
    record["send"] = {"outcome": outcome, "kind": kind, "message": message}
    convert_module.save_record(data, record)


def convert_send_post(handler, form):
    data = handler.server.settings_data
    conversion_id = _field(form, "id").strip()
    record = convert_module.load_record(data, conversion_id)
    if record is None or not convert_module.ready_plate(record):
        handler._html_refusal(404, "that conversion is not ready to send", "/convert")
        return
    back = f"/convert?id={conversion_id}"

    def show(error=None):
        # Nothing was attempted: the page renders in place and a reload sends nothing.
        handler._send(200, convert_module.render_result(
            data, record, form_token=handler._form_token(), error=error),
            "text/html; charset=utf-8")

    if _field(form, "confirm") != "yes":
        show(error="Nothing was sent. Tick send to the printer to confirm.")
        return
    if _field(form, "bed_clear") != "yes":
        show(error="Nothing was sent. Confirm the bed is clear first.")
        return
    raw = _field(form, "plate") or "0"
    if raw != "0":
        show(error="Nothing was sent. Pick a plate from this conversion.")
        return
    with _SEND_LOCK:
        # Reload under the lock: a second post of the same form must see the first one.
        record = convert_module.load_record(data, conversion_id)
        if record is None or not convert_module.ready_plate(record):
            handler._html_refusal(404, "that conversion is not ready to send", "/convert")
            return
        if convert_module.send_blocked(record):
            handler._redirect(back)
            return
        path = convert_module.plate_path(data, record, 0)
        if path is None:
            show(error="Nothing was sent. That plate is missing or has changed. Convert the model again.")
            return
        # Marked before the start is attempted, so a crash or a second tab cannot repeat it.
        _remember_send(data, record, "sending", "error",
                       "A send was started and not confirmed. Check the printer before converting again.")
        try:
            outcome = convert_module.send_to_printer(path, bed_clear=record["plates"][0]["sha256"])
        except SystemExit as exc:
            logger.info("convert: send refused: %s", exc)
            detail = convert_module.public_detail(exc)
            if detail.startswith("REFUSED:"):
                _remember_send(data, record, "refused", "error", "The printer was not started. " + detail)
            else:
                _remember_send(data, record, "unconfirmed", "error",
                               "Could not confirm a start. Check the printer before trying again. " + detail)
            handler._redirect(back)
            return
        except Exception:
            logger.exception("convert: send failed")
            _remember_send(data, record, "unconfirmed", "error",
                           "Could not confirm a start. Check the printer before trying again.")
            handler._redirect(back)
            return
        outcome = outcome or {}
        phase = outcome.get("phase")
        if phase == start_truth.PHASE_PREPARING:
            _remember_send(data, record, "preparing", "notice",
                           "The printer accepted the request and is preparing to print.")
        elif phase not in start_truth.PENDING_PHASES and outcome.get("started") is True:
            _remember_send(data, record, "started", "notice",
                           "Sent. The printer's safety checks passed and the print was started.")
        else:
            _remember_send(data, record, "unconfirmed", "error",
                           "The request was handled, but Print Handy could not confirm a start. "
                           "Check the printer before trying again.")
    handler._redirect(back)
