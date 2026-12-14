"""Slice one Web UI inbox model for one roster printer, unattended (#2130).

The Web UI print API (``webui/api_print.py``) runs this as
``python -m print_handy.core.model_job inbox-slice`` in its own process,
then starts the result with ``print-now --bed-clear-sha256``. Disk only:
nothing here uploads to or starts a printer.

It is the CLI ``fetch`` path for a local file, scoped to one roster
printer and one filament slot, with no operator at a terminal. Every
question the pipeline would ask (inch or mm for a small STL, colors for a
multi-color source, pending filament warnings) is a refusal here, never an
answer chosen for the operator. A source that would slice to more than one
G-code is refused too.

The optional per-job bed target goes on the job (``bed_override_c``):
``slice_job`` applies it to this job's state only, so the saved material
defaults, Spoolman and the hardware record are unchanged.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from pathlib import Path

from .. import settings

RESULT_PREFIX = "INBOX SLICED "


class InboxSliceRefused(Exception):
    """A refusal with a plain reason; nothing was sliced, uploaded or started."""


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _one_line(exc):
    return " ".join(str(getattr(exc, "plain", None) or exc).split()) or type(exc).__name__


def inbox_slice(source, printer_id, slot, bed_c=None, *, archive=None):
    """Slice ``source`` for ``printer_id`` from filament ``slot``; return the result dict.

    The result names the job, the G-code and its SHA-256 (the value the
    print-now bed-clear confirmation is bound to). Raises
    InboxSliceRefused with the reason for anything that stops it.
    """
    from ..core import printer_state
    from ..core.filament_warnings import FilamentWarningPending
    from ..core.prepared_intake import upload_job
    from ..core.threemf_canonical import intake_working_copy
    from .audit import audit
    from .common import ARCHIVE
    from .filament import resolve_filament_selection
    from .prompts import intake_color_choices, intake_unit_confirmation
    from .slice import slice_job
    from .sources import download_for_site
    from .store import _job_adapter, intake_folder, stamp_job_printer, unverified_artifact, write_job

    source = Path(source)
    if not source.is_file():
        raise InboxSliceRefused(f"{source.name} is not in the inbox")
    try:
        entry = settings.by_id(str(printer_id))
    except settings.SettingsError:
        raise InboxSliceRefused(f"no printer with id {printer_id!r} is configured") from None
    try:
        bed = printer_state.job_bed_override(bed_c)
    except ValueError as exc:
        raise InboxSliceRefused(str(exc)) from None
    try:
        state = printer_state.load(entry["id"])
    except (OSError, ValueError) as exc:
        raise InboxSliceRefused(f"the printer record for {entry['id']} cannot be read ({_one_line(exc)})") from None
    try:
        selection = resolve_filament_selection(state, {"slot": slot})
    except ValueError as exc:
        raise InboxSliceRefused(f"slot {slot} cannot be used: {_one_line(exc)}") from None

    job = upload_job(source)
    job["hardware"], job["fetched_at"] = state, time.strftime("%Y-%m-%dT%H:%M:%S%z")
    stamp_job_printer(job, entry["id"])
    job["filament_selection"] = selection
    job["requested_by"] = "webui-api"
    if bed is not None:
        job["bed_override_c"] = bed
    intake_id = secrets.token_hex(32)
    job["intake_id"] = intake_id
    folder = intake_folder(archive or ARCHIVE, job["slug"], intake_id)
    folder.mkdir(parents=True, exist_ok=True)
    write_job(folder, job)
    job_json = folder / "JOB.json"

    chosen = job["sources"][0]
    path = download_for_site(job, chosen, folder / "source")
    intake_working_copy(path)  # canonical namespace and millimeters, as fetch does
    adapter = _job_adapter(job)
    job["selected_source"], job["downloaded_file"] = chosen, str(path)
    job["audit"] = audit(path, printer_model=adapter.key)
    write_job(folder, job)

    if not intake_unit_confirmation(job_json, units=None, interactive=False):
        raise InboxSliceRefused("the model is under 10 mm across, so it needs an inch or mm answer; "
                                "start it from the chat or the Web UI")
    try:
        if not intake_color_choices(job_json, state, "single_color", [int(slot)], False):
            raise InboxSliceRefused("the model needs color choices; start it from the chat or the Web UI")
        slice_job(job_json)
    except FilamentWarningPending as pending:
        warnings = "; ".join(" ".join(w.split()) for w in pending.warnings or ()) or "none named"
        raise InboxSliceRefused(f"filament warnings need your answer ({warnings}); "
                                "start it from the chat or the Web UI") from None
    except InboxSliceRefused:
        raise
    except (Exception, SystemExit) as exc:  # fail closed: a slice that did not finish is a refusal
        raise InboxSliceRefused(f"slicing failed: {_one_line(exc)}") from None

    sliced = json.loads(job_json.read_text())
    problem = unverified_artifact(sliced)
    gcode = Path(str(sliced.get("gcode") or ""))
    plates = [r for r in sliced.get("derived_plates") or () if isinstance(r, dict) and r.get("gcode")]
    if problem or not gcode.is_file():
        raise InboxSliceRefused(f"the slice did not verify: {problem or 'no G-code was written'}")
    if len(plates) > 1:
        raise InboxSliceRefused("the model sliced to more than one plate; start it from the chat or the Web UI")
    return {"job_json": str(job_json), "gcode": str(gcode), "gcode_sha256": _sha256(gcode),
            "printer_id": entry["id"], "slot": int(slot), "bed_c": bed}


def command(source, printer_id, slot, bed_c=None):
    """The CLI surface: one ``INBOX SLICED {json}`` line, or SystemExit("REFUSED: ...")."""
    try:
        result = inbox_slice(source, printer_id, slot, bed_c)
    except InboxSliceRefused as exc:
        raise SystemExit(f"REFUSED: {exc}. Nothing uploaded or started.") from None
    print(RESULT_PREFIX + json.dumps(result), flush=True)
    return result
