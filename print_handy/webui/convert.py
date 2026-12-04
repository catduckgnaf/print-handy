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

from .. import settings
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
    cleaned = _PATH_TOKEN.sub("[path]", str(text or "").splitlines()[0] if text else "")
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
            head = path.read_bytes()[:80]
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


def run_slice(source, folder, state, *, preserve_layout, edits, filament_slot):
    """Slice with the printer's configured slicer. Tests replace this."""
    from ..core.orca_adapter import slice_model
    kwargs = {}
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
    return print_now(str(gcode_path), bed_clear=bed_clear)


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


def _save_record(data, record) -> None:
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


def _plate_rows(folder: Path, primary):
    paths = sorted(p for p in folder.glob("plate_*.gcode") if p.is_file())
    if not paths and primary is not None:
        paths = [Path(primary)]
    from ..runtime.discord_print_summary import gcode_metadata
    rows = []
    for index, path in enumerate(paths):
        seconds, grams = gcode_metadata(path)
        thumb = None
        for candidate in (path.with_suffix(".png"), path.with_suffix(".jpg")):
            if candidate.is_file():
                thumb = candidate.name
                break
        rows.append({
            "index": index,
            "name": path.name,
            "seconds": seconds,
            "grams": grams,
            "thumbnail": thumb,
        })
    return rows


def _cost_text(data, printer_id, grams, seconds):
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
        _save_record(data, record)
        return record
    record["printer_name"] = printer["name"]
    reason = readable_reason(source)
    if reason:
        record["error"] = reason
        record["error_kind"] = "read"
        _save_record(data, record)
        return record
    if quality and quality not in LAYER_MM:
        record["error"] = "That quality preset is not one this page offers."
        record["error_kind"] = "quality"
        _save_record(data, record)
        return record
    try:
        state = load_printer_state(printer_id)
    except Exception as exc:
        logger.warning("convert: printer state unavailable", exc_info=True)
        record["error"] = (
            "That printer has no saved setup to slice with. "
            + public_detail(exc)).strip()
        record["error_kind"] = "printer"
        _save_record(data, record)
        return record
    problem, chosen = match_material(state, material)
    if problem == "missing":
        record["error"] = (
            f"{record['material']} is not loaded on this printer. "
            "Leave material blank to use what is loaded, or load that material first.")
        record["error_kind"] = "material"
        _save_record(data, record)
        return record
    layer = LAYER_MM.get(quality or "")
    edits = {"layer_height": layer} if layer is not None else None
    slot = chosen[0] if chosen else None
    slice_dir = folder / "sliced"
    try:
        output, provenance, _configs = run_slice(
            source, slice_dir, state,
            preserve_layout=record["preserve_layout"],
            edits=edits,
            filament_slot=slot if isinstance(slot, int) else None)
    except Exception as exc:
        logger.warning("convert: slice failed for %s", source.name, exc_info=True)
        kind, sentence = classify_failure(exc)
        record["error"] = sentence
        record["error_kind"] = kind
        _save_record(data, record)
        return record
    plates = _plate_rows(slice_dir, output)
    if not plates:
        record["error"] = "The slicer failed. It finished without a print file."
        record["error_kind"] = "slicer"
        _save_record(data, record)
        return record
    record["overrides"] = _override_lines(
        is_3mf=record["preserve_layout"], quality=quality, layer_mm=layer,
        material_choice=chosen, provenance=provenance if isinstance(provenance, dict) else {})
    record["plates"] = plates
    seconds = [row["seconds"] for row in plates if row.get("seconds")]
    grams = [row["grams"] for row in plates if row.get("grams") is not None]
    record["seconds"] = sum(seconds) if seconds else None
    record["grams"] = round(sum(grams), 2) if grams else None
    record["cost"] = _cost_text(data, printer_id, record["grams"], record["seconds"])
    record["status"] = "ready"
    record["error"] = ""
    _save_record(data, record)
    return record


def _inside(folder: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
    except (OSError, ValueError):
        return False
    return path.is_file()


def file_for(data, conversion_id, rest):
    """``(path, content_type, download_name)`` for a conversion file, or None.

    ``rest`` is empty (first plate), ``all.zip``, ``<index>``, or
    ``thumb/<index>``. Nothing outside that conversion's folder is served.
    """
    record = load_record(data, conversion_id)
    if record is None or record.get("status") != "ready":
        return None
    folder = convert_root(data) / conversion_id
    plates = record.get("plates") or []
    piece = (rest or "").strip("/")
    first_name = plates[0]["name"] if plates else ""
    if plates and piece in ("", "0", first_name):
        index = 0
    elif piece == "all.zip":
        archive = folder / "all-plates.zip"
        names = []
        for row in plates:
            path = folder / "sliced" / row["name"]
            if _inside(folder, path):
                names.append(path)
        if len(names) < 2:
            return None
        if not archive.is_file():
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as handle:
                for path in names:
                    handle.write(path, arcname=path.name)
        return archive, "application/zip", f"{record['filename']}-plates.zip"
    elif piece.startswith("thumb/"):
        raw = piece.split("/", 1)[1]
        if not raw.isdigit():
            return None
        index = int(raw)
        if index < 0 or index >= len(plates):
            return None
        thumb = plates[index].get("thumbnail")
        if not thumb:
            return None
        path = folder / "sliced" / thumb
        if not _inside(folder, path):
            return None
        kind = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        return path, kind, path.name
    elif piece.isdigit():
        index = int(piece)
    else:
        return None
    if index < 0 or index >= len(plates):
        return None
    path = folder / "sliced" / plates[index]["name"]
    if not _inside(folder, path):
        return None
    return path, "application/octet-stream", plates[index]["name"]


def plate_path(data, record, index):
    """The sliced file for one plate, or None."""
    plates = record.get("plates") or []
    if index < 0 or index >= len(plates):
        return None
    path = convert_root(data) / record["id"] / "sliced" / plates[index]["name"]
    if not _inside(convert_root(data) / record["id"], path):
        return None
    return path


def _workflow_link() -> str:
    return (f'<p><a href="{WORKFLOW_HREF}">Open this file in the full workflow</a> '
            "if you need questions, colors or a different setup. "
            "The upload is in the inbox.</p>")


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
    title = _esc(record.get("filename") or "model")
    printer = _esc(record.get("printer_name") or record.get("printer_id") or "")
    if record.get("status") != "ready":
        parts.append(f"<h2>Could not convert {title}</h2>")
        parts.append(f"<p>Printer: {printer}.</p>")
        parts.append(f'<p class="error">{_esc(record.get("error") or "The conversion failed.")}</p>')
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
        parts.append(f"<dt>Quality</dt><dd>{_esc(quality)}</dd>")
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
    if len(plates) > 1:
        parts.append(
            f'<p><a href="/convert/file/{conversion_id}/all.zip">'
            "Download every plate (zip)</a></p>")
    plate_select = ""
    if len(plates) > 1:
        choices = "".join(
            f'<option value="{row["index"]}">Plate {row["index"] + 1}</option>'
            for row in plates)
        plate_select = ('<div class="field"><label for="c-plate">Plate to send</label>'
                        f'<select id="c-plate" name="plate">{choices}</select></div>')
    parts.append(
        "<h3>Send to the printer</h3>"
        "<p>Nothing is sent unless you confirm. The printer's own safety "
        "checks still run, and a print is not started if they refuse.</p>"
        '<form method="post" action="/convert/send">'
        f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
        f'<input type="hidden" name="id" value="{_esc(conversion_id)}">'
        f"{plate_select}"
        '<div class="field"><label><input type="checkbox" name="confirm" value="yes"> '
        "Send this file to the printer</label></div>"
        '<div class="field"><label><input type="checkbox" name="bed_clear" value="yes"> '
        "The bed is clear</label></div>"
        '<button type="submit">Send to printer</button></form>'
        '<p><a href="/convert">Convert another file</a></p>')
    return shell.page("Convert", "".join(parts), path="/convert",
                      heading="Convert a model")
