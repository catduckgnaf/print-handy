"""Simple conversion: one STL or 3MF in, one print-ready file out (#1986).

The page reuses the Upload page's receive and inbox save, and slices
with the printer's configured slicer (``orca_adapter.slice_model``).
It does not start a chat or a workflow. Sending the result to a
printer is a separate confirmed step that calls the existing start
path; converting itself never touches the printer.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import secrets
import zipfile
from pathlib import Path

from .. import printers, settings
from ..gcode.artifact import file_sha256
from ..jobs.store import human_dur

logger = logging.getLogger(__name__)

ID_RE = re.compile(r"^[0-9a-f]{16}$")
WORKFLOW_HREF = "/workflow"

QUALITIES = (
    ("", "Printer default"),
    ("fine", "Fine (0.12 mm)"),
    ("standard", "Standard (0.20 mm)"),
    ("draft", "Draft (0.28 mm)"),
)
LAYER_MM = {"fine": 0.12, "standard": 0.20, "draft": 0.28}

_PATH_TOKEN = re.compile(r"(?:[A-Za-z]:)?(?:/|\\)[^\s\"'<>]+")


def convert_root(data) -> Path:
    return Path(data["paths"]["state_home"]) / "webui-convert"


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def public_detail(text) -> str:
    """One sentence safe to show: no filesystem path, and not a traceback."""
    # An exception can be truthy and still print as nothing (RuntimeError(), SystemExit()).
    first = (str(text or "").splitlines() or [""])[0]
    cleaned = _PATH_TOKEN.sub("[path]", first)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:400]


def printer_options(data):
    """Roster rows for the printer dropdown: id, name, whether it is the default."""
    default_id = None
    try:
        default_id = settings.default_printer_id(data)
    except (KeyError, IndexError, TypeError):
        default_id = None
    rows = []
    for entry in settings.printers(data):
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        rows.append({
            "id": str(entry["id"]),
            "name": str(entry.get("name") or entry["id"]),
            "default": entry["id"] == default_id,
        })
    return rows


def known_printer(data, printer_id):
    for row in printer_options(data):
        if row["id"] == printer_id:
            return row
    return None


def _material_matches(have, folded):
    """True when ``folded`` is the material or one of its words (``pla`` in ``PLA Silk``)."""
    name = have.casefold()
    if name == folded:
        return True
    return folded in re.split(r"[\s+_./-]+", name)


def match_material(state, requested):
    """The loaded slot for ``requested``, or ``("missing", None)``.

    A blank request uses the printer's current filament and returns
    ``(None, None)``. Several slots of the same material are not a
    question: the lowest slot number is used.
    """
    want = str(requested or "").strip()
    if not want:
        return None, None
    folded = want.casefold()
    slots = (state or {}).get("filament_slots") or {}
    hits = []
    if isinstance(slots, dict):
        for key, row in slots.items():
            if not isinstance(row, dict):
                continue
            have = str(row.get("material") or "").strip()
            if not have:
                continue
            if _material_matches(have, folded):
                number = int(key) if str(key).isdigit() else None
                hits.append((number, have))
    if not hits:
        spool = (state or {}).get("spool") or {}
        have = str(spool.get("material") or "").strip()
        if have and _material_matches(have, folded):
            hits.append((None, have))
    if not hits:
        return "missing", None
    exact = [hit for hit in hits if hit[1].casefold() == folded]
    chosen = sorted(exact or hits, key=lambda hit: (hit[0] is None, hit[0] or 0))[0]
    return None, chosen


def readable_reason(path: Path):
    """Why ``path`` is not an STL or a 3MF, or None when it can be sliced."""
    suffix = path.suffix.lower()
    try:
        size = path.stat().st_size
    except OSError:
        return "The file cannot be read."
    if size <= 0:
        return "The file cannot be read."
    if suffix == ".stl":
        try:
            with path.open("rb") as handle:
                head = handle.read(80)
        except OSError:
            return "The file cannot be read."
        if head.lstrip().lower().startswith(b"solid") or size >= 84:
            return None
        return "The file cannot be read. It is not an STL."
    if suffix == ".3mf":
        if zipfile.is_zipfile(path):
            return None
        return "The file cannot be read. It is not a 3MF archive."
    return "The file cannot be read. Use an .stl or a .3mf file."


def classify_failure(exc) -> tuple[str, str]:
    """``(kind, sentence)`` for a slice that did not produce a file."""
    detail = public_detail(exc)
    low = detail.casefold()
    bed_miss = any(word in low for word in ("fit", "larger", "too big", "exceed", "oversize"))
    if "bed" in low and bed_miss:
        lead = "The model does not fit the bed."
        kind = "fit"
    elif any(word in low for word in ("not a zip", "not a 3mf", "not an stl",
                                      "cannot be read", "could not be read",
                                      "unreadable")):
        lead = "The file cannot be read."
        kind = "read"
    else:
        lead = "The slicer failed."
        kind = "slicer"
    if detail and detail.casefold() not in lead.casefold():
        return kind, f"{lead} {detail}"
    return kind, lead


def load_printer_state(printer_id):
    """The hardware record ``slice_model`` reads for this printer."""
    from ..core import printer_state
    return printer_state.load(printer_id)


def run_slice(source, folder, state, *, adapter, preserve_layout, edits, filament_slot):
    """Slice with the printer's configured slicer. Tests replace this."""
    from ..core.orca_adapter import slice_model
    kwargs = {"adapter": adapter}
    if preserve_layout:
        kwargs["preserve_layout"] = True
    if edits:
        kwargs["edits"] = edits
    if filament_slot is not None:
        kwargs["filament_slot"] = filament_slot
    return slice_model(source, folder, state, **kwargs)


def send_to_printer(gcode_path, *, bed_clear):
    """The existing start path. Called only after an explicit confirm."""
    from ..launch.print_now import print_now
    # bed_clear is the plate's SHA-256, not a flag: the start path accepts a digest as a
    # confirmation bound to exactly that G-code and re-hashes the file at launch.
    # Launch uses the owning record to select both the control lock and printer.
    return print_now(str(gcode_path.parent.parent / "JOB.json"), bed_clear=bed_clear)


def _new_id() -> str:
    return secrets.token_hex(8)


def _record_path(data, conversion_id) -> Path:
    return convert_root(data) / conversion_id / "record.json"


def load_record(data, conversion_id):
    if not ID_RE.fullmatch(str(conversion_id or "")):
        return None
    path = _record_path(data, conversion_id)
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("id") != conversion_id:
        return None
    return record


def save_record(data, record) -> None:
    folder = convert_root(data) / record["id"]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "record.json"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, indent=2) + "\n")
    os.replace(tmp, target)


def _override_lines(*, is_3mf, quality, layer_mm, material_choice, provenance):
    lines = []
    if is_3mf and quality and layer_mm is not None:
        lines.append(
            f"Layer height set to {layer_mm:g} mm ({quality}), "
            "replacing the height in the file.")
    if is_3mf and material_choice is not None:
        slot, name = material_choice
        where = f"slot {slot}" if slot is not None else "the loaded spool"
        lines.append(
            f"Filament set to {name} on {where}, replacing the filament in the file.")
    if not is_3mf:
        return lines
    notes = (provenance or {}).get("author_notes") or []
    if isinstance(notes, (list, tuple)):
        for note in notes:
            text = public_detail(note)
            if text and text not in lines:
                lines.append(text)
    rewritten = (provenance or {}).get("project_settings_rewritten") or []
    if isinstance(rewritten, (list, tuple)):
        for key in rewritten:
            text = public_detail(key)
            if text:
                lines.append(f"Incompatible setting replaced: {text}.")
    return lines


def _plate_row(folder: Path, primary):
    """Describe only the artifact the slicer actually finalized and checked."""
    if primary is None:
        return None
    path = Path(primary)
    if path.parent.resolve() != folder.resolve() or path.suffix.lower() != ".gcode":
        return None
    if not _inside(folder, path) or not path.stat().st_size:
        return None
    from ..runtime.discord_print_summary import gcode_metadata
    try:
        seconds, grams = gcode_metadata(path)
    except ValueError:
        # Estimates are optional; a malformed metadata comment is not a toolpath failure.
        seconds, grams = None, None
    thumb = next((p.name for p in (path.with_suffix(".png"), path.with_suffix(".jpg"))
                  if _inside(folder, p)), None)
    return {"index": 0, "name": path.name, "seconds": seconds, "grams": grams,
            "thumbnail": thumb, "sha256": file_sha256(path)}


def _cost_text(data, printer_id, grams, seconds):
    # Cost stays off on this screen unless the operator opted in. The same
    # switch covers the chat Ready card; /print-cost and the calculator are
    # unaffected because the operator asked for a price there.
    if (data.get("cost") or {}).get("ready_card_estimate") is not True:
        return None
    if grams is None or not seconds:
        return None
    try:
        from ..core import cost as cost_module
        profile, workspace = cost_module.printer_profile_for(data, printer_id)
        line = cost_module.MaterialLine(
            name="Filament", grams=float(grams),
            manual_price_per_kg=workspace.default_filament_cost_per_kg)
        job = cost_module.JobCostInput(
            lines=[line], print_hours=float(seconds) / 3600.0,
            parts_per_build=1, prep_minutes=0, post_minutes_per_part=0,
            outcome="estimate", grams_source="sliced file")
        result = cost_module.compute(job, profile, workspace)
    except Exception:
        logger.debug("convert: cost estimate unavailable", exc_info=True)
        return None
    if workspace.default_filament_cost_per_kg <= 0 and workspace.electricity_rate_per_kwh <= 0:
        return None
    return f"{result.currency_code} {result.cost_per_build:.2f}"


def convert_saved(data, source: Path, *, printer_id, quality, material):
    """Slice one inbox file. Returns the stored record (ready or failed).

    ``source`` is a file ``save_upload`` already placed in the inbox.
    """
    conversion_id = _new_id()
    folder = convert_root(data) / conversion_id
    folder.mkdir(parents=True, exist_ok=True)
    record = {
        "id": conversion_id,
        "filename": source.name,
        "printer_id": printer_id,
        "quality": quality or "",
        "material": str(material or "").strip(),
        "status": "failed",
        "error": "",
        "error_kind": "",
        "overrides": [],
        "plates": [],
        "preserve_layout": source.suffix.lower() == ".3mf",
    }
    printer = known_printer(data, printer_id)
    if printer is None:
        record["error"] = "That printer is not configured."
        record["error_kind"] = "printer"
        save_record(data, record)
        return record
    record["printer_name"] = printer["name"]
    printer_model = settings.by_id(printer_id, data)["model"]
    reason = readable_reason(source)
    if reason:
        record["error"] = reason
        record["error_kind"] = "read"
        save_record(data, record)
        return record
    if quality and quality not in LAYER_MM:
        record["error"] = "That quality preset is not one this page offers."
        record["error_kind"] = "quality"
        save_record(data, record)
        return record
    if record["preserve_layout"]:
        from ..core.orca_adapter import _source_plate_count
        try:
            plate_count = _source_plate_count(source)
        except Exception:
            logger.warning("convert: cannot inspect 3MF plates for %s", source.name, exc_info=True)
            record["error"] = "This 3MF cannot be read. Check the file or use the full workflow."
            record["error_kind"] = "read"
            save_record(data, record)
            return record
        if plate_count > 1:
            return _multiple_plates(data, record)
    try:
        adapter = printers.get(printer_model, settings.view_for(printer_id, data))
        state = load_printer_state(printer_id)
    except Exception as exc:
        logger.warning("convert: printer state unavailable", exc_info=True)
        record["error"] = (
            "That printer has no saved setup to slice with. "
            + public_detail(exc)).strip()
        record["error_kind"] = "printer"
        save_record(data, record)
        return record
    problem, chosen = match_material(state, material)
    if problem == "missing":
        record["error"] = (
            f"{record['material']} is not loaded on this printer. "
            "Leave material blank to use what is loaded, or load that material first.")
        record["error_kind"] = "material"
        save_record(data, record)
        return record
    layer = LAYER_MM.get(quality or "")
    edits = {"layer_height": layer} if layer is not None else None
    slot = chosen[0] if chosen else None
    slice_dir = folder / "sliced"
    try:
        output, provenance, _configs = run_slice(
            source, slice_dir, state, adapter=adapter,
            preserve_layout=record["preserve_layout"],
            edits=edits,
            filament_slot=slot if isinstance(slot, int) else None)
    except Exception as exc:
        logger.warning("convert: slice failed for %s", source.name, exc_info=True)
        kind, sentence = classify_failure(exc)
        record["error"] = sentence
        record["error_kind"] = kind
        save_record(data, record)
        return record
    try:
        row = _plate_row(slice_dir, output)
    except OSError:
        row = None
    if row and any(path.name != row["name"] for path in slice_dir.glob("plate_*.gcode")):
        return _multiple_plates(data, record)
    if not row:
        record["error"] = "The slicer failed. It finished without a print file."
        record["error_kind"] = "slicer"
        save_record(data, record)
        return record
    provenance = provenance if isinstance(provenance, dict) else {}
    # Keep a private owning record for normal launch routing and launch checks.
    # This is not a workflow job and is not added to the archive.
    job = {"printer_id": printer_id, "printer_model": printer_model,
           "gcode": str((slice_dir / row["name"]).resolve()),
           "title": source.stem, "downloaded_file": str(source.resolve()),
           "provenance": provenance}
    if isinstance(slot, int):
        slots = state.get("filament_slots") or {}
        job["filament_selection"] = {**(slots.get(str(slot)) or slots.get(slot) or {}), "slot": slot}
    from ..core.printer_state import atomic_write_json
    atomic_write_json(folder / "JOB.json", job)
    record["overrides"] = _override_lines(
        is_3mf=record["preserve_layout"], quality=quality, layer_mm=layer,
        material_choice=chosen, provenance=provenance)
    record["plates"] = [row]
    record["seconds"] = row["seconds"]
    record["grams"] = row["grams"]
    record["cost"] = _cost_text(data, printer_id, record["grams"], record["seconds"])
    record["status"] = "ready"
    record["error"] = ""
    save_record(data, record)
    return record


def _multiple_plates(data, record):
    record["error"] = "This model needs more than one plate. Use the full workflow to slice and check each plate."
    record["error_kind"] = "plates"
    save_record(data, record)
    return record


def _inside(folder: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
    except (OSError, ValueError):
        return False
    return path.is_file()


def file_for(data, conversion_id, rest):
    """Serve the checked plate or its preview, never other slicer output."""
    record = load_record(data, conversion_id)
    if record is None or not ready_plate(record):
        return None
    folder = convert_root(data) / conversion_id / "sliced"
    row = record["plates"][0]
    piece = (rest or "").strip("/")
    if piece == "thumb/0" and row.get("thumbnail"):
        path = folder / row["thumbnail"]
        if _inside(folder, path):
            kind = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
            return path, kind, path.name
    elif piece in ("", "0", row["name"]):
        path = plate_path(data, record, 0)
        if path:
            return path, "application/octet-stream", path.name
    return None


def ready_plate(record):
    plates = record.get("plates") or []
    return (record.get("status") == "ready" and len(plates) == 1
            and bool(plates[0].get("sha256")))


# A send that reached the printer, or that nobody can confirm either way, is not repeated
# from this page. Only a refusal (nothing started) may be tried again.
_SEND_FINAL = ("sending", "started", "preparing", "unconfirmed")


def send_blocked(record):
    return ((record.get("send") or {}).get("outcome")) in _SEND_FINAL


def plate_path(data, record, index):
    """The exact checked slice, or None if it disappeared or changed."""
    if index != 0 or not ready_plate(record):
        return None
    row = record["plates"][0]
    folder = convert_root(data) / record["id"] / "sliced"
    path = folder / row["name"]
    try:
        if _inside(folder, path) and file_sha256(path) == row["sha256"]:
            return path
    except OSError as exc:
        logger.warning("Could not verify converted plate: %s", exc)
    return None


def _workflow_link() -> str:
    return (f'<p><a href="{WORKFLOW_HREF}">Open the full workflow</a> '
            'for a different setup, or start it for this file from the <a href="/upload">upload inbox</a>.</p>')


def _time_text(seconds):
    if not seconds:
        return "not reported by the slicer"
    return human_dur(seconds)


def render_form(data, *, form_token, notice=None, error=None, selected=""):
    from . import shell
    parts = [
        "<p>Upload an <code>.stl</code> or <code>.3mf</code>, pick the printer, "
        "and download a print-ready file. This does not start a chat or a "
        "workflow, and it does not send anything to the printer.</p>",
    ]
    if notice:
        parts.append(f'<p class="notice">{_esc(notice)}</p>')
    if error:
        parts.append(f'<p class="error">{_esc(error)}</p>')
        parts.append(_workflow_link())
    options = printer_options(data)
    if not options:
        parts.append("<p class=\"error\">No printer is configured, so there is "
                     "nothing to slice for.</p>")
    else:
        chosen = selected or next((row["id"] for row in options if row["default"]), options[0]["id"])
        printer_html = "".join(
            f'<option value="{_esc(row["id"])}"'
            + (" selected" if row["id"] == chosen else "")
            + f'>{_esc(row["name"])}</option>'
            for row in options)
        quality_html = "".join(
            f'<option value="{_esc(value)}">{_esc(label)}</option>'
            for value, label in QUALITIES)
        parts.append(
            '<form method="post" action="/convert" enctype="multipart/form-data">'
            f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
            '<div class="field"><label for="c-file">Model file (.stl or .3mf)</label>'
            '<input id="c-file" type="file" name="file" accept=".stl,.3mf" required></div>'
            '<div class="field"><label for="c-printer">Printer</label>'
            f'<select id="c-printer" name="printer" required>{printer_html}</select></div>'
            '<div class="field"><label for="c-quality">Quality</label>'
            f'<select id="c-quality" name="quality">{quality_html}</select>'
            '<p>Blank uses the printer profile. Fine, standard and draft set the layer height.</p></div>'
            '<div class="field"><label for="c-material">Material (optional)</label>'
            '<input id="c-material" type="text" name="material" maxlength="40" '
            'placeholder="Leave blank for the loaded filament"></div>'
            '<button type="submit" class="accent">Convert</button></form>')
    return shell.page("Convert", "".join(parts), path="/convert",
                      heading="Convert a model")


def render_result(data, record, *, form_token, notice=None, error=None):
    from . import shell
    parts = []
    if notice:
        parts.append(f'<p class="notice">{_esc(notice)}</p>')
    if error:
        parts.append(f'<p class="error">{_esc(error)}</p>')
    sent = record.get("send") or {}
    if sent.get("message") and not notice and not error:
        css = "notice" if sent.get("kind") == "notice" else "error"
        parts.append(f'<p class="{css}">{_esc(sent["message"])}</p>')
    title = _esc(record.get("filename") or "model")
    printer = _esc(record.get("printer_name") or record.get("printer_id") or "")
    if not ready_plate(record):
        parts.append(f"<h2>Could not convert {title}</h2>")
        parts.append(f"<p>Printer: {printer}.</p>")
        parts.append(f'<p class="error">{_esc(record.get("error") or "Convert the model again to get a checked print file.")}</p>')
        parts.append(_workflow_link())
        parts.append('<p><a href="/convert">Convert another file</a></p>')
        return shell.page("Convert", "".join(parts), path="/convert",
                          heading="Convert a model")
    plates = record.get("plates") or []
    parts.append(f"<h2>{title}</h2>")
    parts.append("<dl>")
    parts.append(f"<dt>Printer</dt><dd>{printer}</dd>")
    parts.append(f"<dt>Estimated time</dt><dd>{_esc(_time_text(record.get('seconds')))}</dd>")
    grams = record.get("grams")
    parts.append("<dt>Filament</dt><dd>"
                 + (_esc(f"{grams:g} g") if grams is not None else "not reported by the slicer")
                 + "</dd>")
    if record.get("cost"):
        parts.append(f"<dt>Estimated cost</dt><dd>{_esc(record['cost'])}</dd>")
    parts.append(f"<dt>Plates</dt><dd>{len(plates)}</dd>")
    quality = record.get("quality") or ""
    if quality:
        label = dict(QUALITIES).get(quality, quality)
        parts.append(f"<dt>Quality</dt><dd>{_esc(label)}</dd>")
    parts.append("</dl>")
    if record.get("preserve_layout"):
        overrides = record.get("overrides") or []
        if overrides:
            items = "".join(f"<li>{_esc(line)}</li>" for line in overrides)
            parts.append("<h3>Settings changed for this printer</h3>"
                         f"<ul>{items}</ul>")
        else:
            parts.append("<p>The file's plates and settings were kept. "
                         "Nothing incompatible had to be changed.</p>")
    conversion_id = record["id"]
    for row in plates:
        if row.get("thumbnail"):
            parts.append(
                f'<p><img src="/convert/file/{conversion_id}/thumb/{row["index"]}" '
                f'alt="Preview of plate {row["index"] + 1}"></p>')
        parts.append(
            f'<p><a href="/convert/file/{conversion_id}/{row["index"]}">'
            f'Download plate {row["index"] + 1}</a> '
            f'({_esc(row["name"])})</p>')
    if send_blocked(record):
        parts.append('<p>This file was already sent from this page. To print it again, '
                     '<a href="/convert">convert it again</a>.</p>')
        return shell.page("Convert", "".join(parts), path="/convert",
                          heading="Convert a model")
    parts.append(
        "<h3>Send to the printer</h3>"
        "<p>Nothing is sent unless you confirm. The printer's own safety "
        "checks still run, and a print is not started if they refuse.</p>"
        '<form method="post" action="/convert/send">'
        f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
        f'<input type="hidden" name="id" value="{_esc(conversion_id)}">'
        '<div class="field"><label><input type="checkbox" name="confirm" value="yes" required> '
        f"Send this file and start printing on {printer}</label></div>"
        '<div class="field"><label><input type="checkbox" name="bed_clear" value="yes" required> '
        "The bed is clear</label></div>"
        '<button type="submit">Send to printer</button></form>'
        '<p><a href="/convert">Convert another file</a></p>')
    return shell.page("Convert", "".join(parts), path="/convert",
                      heading="Convert a model")
