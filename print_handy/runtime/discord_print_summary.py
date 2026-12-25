#!/usr/bin/env python3
"""Deterministic Discord presentation contract shared with HA owner.

Every print message (post slice summary, start, complete, cancel, failure) is rendered
here from JOB.json and G-code metadata. Hashes and file names stay internal.
"""
import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

from ..core import print_name
from . import _config

_HASH = re.compile(r"[0-9a-f]{32,}", re.I)
_TIME = re.compile(r"^; estimated printing time \(normal mode\) = (.+)$", re.M)
# Bambu Studio (and Orca's header block) write "; model printing time: 1h 2m; total estimated time: 1h 5m"
# instead of the line above (#271): printing time first, the slicer's total as the fallback.
_BAMBU_TIME = (re.compile(r"^;.*?\bmodel printing time\s*:\s*([^;\n]+)", re.M),
               re.compile(r"^;.*?\btotal estimated time\s*:\s*([^;\n]+)", re.M))
# Bambu Studio's header block spells the total "; total filament weight [g] : X" (#444,
# verified against a real 2.8.2.61 slice); OrcaSlicer/Flash never write it.
_TOTAL_GRAMS = re.compile(r"^;\s*total filament used \[g\]\s*=\s*([\d.]+)", re.M)
_TOOL_GRAMS = re.compile(r"^;\s*filament used \[g\]\s*=\s*([0-9.,\s]+)$", re.M)
_BAMBU_GRAMS = re.compile(r"^;\s*total filament weight \[g\]\s*:\s*([\d.]+)", re.M)
ARCHIVE = _config.archive_dir()
CONTEXT_PATH = _config.state_file("PRINT_HANDY_CONTEXT_PATH", "print_handy_context.json")
WARMUP_S = 5 * 60
ET = _config.tz()  # the configured display timezone (discord.timezone); the name is historical
VERBS = {"started": "Print started", "slice": "Print preparing", "complete": "Print complete", "cancelled": "Print cancelled",
         "error": "Print stopped with an error", "paused": "Print paused",
         # #2082: a claimed start the printer prepared and then dropped never printed.
         "abandoned": "Print did not start"}

# Kinds that end a print. A terminal post pings the person who started
# the print — but the ping is a send-path decision (#1095): the starter
# pings classifier (starter_pings) decides from the post kind and the
# job, and the rendered text here never carries a mention, on any
# platform. Alert posts that need the starter ping through the same
# classifier; start, slice and pause renders mention nobody because no
# send path asks for a ping for them.
TERMINAL_KINDS = ("complete", "cancelled", "error")


def starter_user_id(job, platform="discord"):
    """The ``platform`` user ID of the person who started this job's print, or "".

    #1332: Telegram and Matrix terminal posts mention the starter too.
    Discord and Telegram IDs are digits; a Matrix ID is ``@user:server``.

    The starter is the intake-stamped ``started_by`` record on JOB.json (or
    the start-context sidecar). Anything else — no stamp, a starter from
    another platform, a non-numeric ID — names nobody: a mention is never
    invented for a print Print Handy did not watch someone start.
    """
    if not isinstance(job, dict):
        return ""
    starter = job.get("started_by")
    if not isinstance(starter, dict):
        return ""
    platform = str(platform or "discord")
    if str(starter.get("platform") or "discord") != platform:
        return ""
    user_id = str(starter.get("user_id") or "")
    if platform == "matrix":
        from print_handy.bot.matrix_rest import _MATRIX_USER
        return user_id if _MATRIX_USER.fullmatch(user_id) else ""
    return user_id if user_id.isascii() and user_id.isdigit() else ""


def _inert(text):
    """Third-party text (a model title, a printer-reported filename) with any
    ``MEDIA:`` marker made inert, so it can never name a file to attach."""
    from print_handy.bot.rest import inert_media
    return inert_media(text)


def scrub(text):
    """Last line of defence: no hex run of 32+ characters ever reaches Discord,
    and no rendered text carries a live attachment marker (callers append
    their own MEDIA lines after rendering)."""
    return _inert(_HASH.sub("", str(text)))


def safe_label(value, fallback="Print"):
    text = Path(str(value or "")).name
    text = re.sub(r"\.(?:gcode|3mf|stl|json)$", "", text, flags=re.I)
    text = re.sub(r"[_-]?[0-9a-f]{32,}", "", text, flags=re.I).replace("_", " ")
    text = re.sub(r"\s+", " ", text).strip(" .-/\\")
    return _inert(text) or fallback


def filament_label(name, material, name_fallback="", material_fallback=""):
    """'<Color> <Finish>, <Family> <Sub-type>' from a name and a material string.

    The shared label of core.filament_type (#1788 phase B), so a Spoolman name that already carries
    the material or its sub-type words ("Coffee PLA+", "High Speed Matte Black PETG") never names them
    twice or in free-text order: 'Coffee, PLA+', 'Black Matte, PETG HS'.
    """
    from print_handy.core import filament_type
    return filament_type.text_label(str(name or "").strip() or name_fallback, material,
                                    color_fallback=name_fallback, material_fallback=material_fallback)


def spool_picker_label(name, material, spool_id, grams, filament=None):
    """The one label shape every filament/spool picker shows (#792 part 2, #1788 phase B):
    '<Color> <Finish>, <Family> <Sub-type> · #id · grams left', e.g. 'Black Matte, PETG HS · #22 · 812 g left'.

    Pass the Spoolman ``filament`` record when there is one: its structured fields (finish, flags)
    are then read before any free-text name. Otherwise ``name`` and ``material`` are read as text.
    Unknown fields are said in place ('color unknown', 'material unknown', 'grams unknown'), never
    dropped, so two similar spools stay tellable apart and a missing weight reads as missing, not zero.
    """
    from print_handy.core import filament_type
    if isinstance(filament, dict):
        return filament_type.picker_label(filament, spool_id, grams)
    return filament_type.picker_label_text(name, material, spool_id, grams)


def parse_duration(text):
    """'1d 2h 3m 4s' -> seconds, or None."""
    if not text:
        return None
    found = re.findall(r"(\d+)\s*([dhms])", str(text))
    if not found:
        return None
    mult = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * mult[u] for n, u in found)


def human(seconds):
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    return f"{h}h {m}m" if h else f"{m}m"


def finish_text(seconds, now=None):
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return None
    now = now or datetime.now(ET)
    return (now + timedelta(seconds=seconds + WARMUP_S)).strftime("%-I:%M %p %a ") + _config.tz_label(now)


# What one plate's G-code says about its time and filament, keyed by file identity (path, size,
# mtime). Describing a plate reads every plate of its job, so a question about N plates read
# N x N whole files: 13 s or more for eight 25 MB plates. Display facts only: every check
# before a start still hashes the file itself. Room for many projects, each entry a few bytes.
_PLATE_FACTS_MEMO: dict = {}
_PLATE_FACTS_MEMO_MAX = 512
_PLATE_FACTS_LOCK = __import__("threading").Lock()  # callers run in worker threads


def _plate_facts(gcode):
    """(seconds, total grams, the per-tool grams text), None where unknown; OSError when unreadable.

    The file is read once while it is unchanged.
    """
    info = os.stat(gcode)
    key = (os.fspath(gcode), info.st_size, info.st_mtime_ns)
    with _PLATE_FACTS_LOCK:
        cached = _PLATE_FACTS_MEMO.get(key)
    if cached is None:
        cached = _read_plate_facts(gcode)
        with _PLATE_FACTS_LOCK:
            if len(_PLATE_FACTS_MEMO) >= _PLATE_FACTS_MEMO_MAX:
                _PLATE_FACTS_MEMO.pop(next(iter(_PLATE_FACTS_MEMO)))
            _PLATE_FACTS_MEMO[key] = cached
    return cached


def _search_from(pattern, words, text):
    """``pattern.search(text)`` without trying every line of a large plate first.

    For a pattern that is ';', then only spaces, then ``words``: no match can start before the
    last ';' ahead of the first ``words``.
    """
    at = text.find(words)
    return pattern.search(text, max(text.rfind(";", 0, at), 0)) if at >= 0 else None


def _read_plate_facts(gcode):
    with open(gcode, errors="ignore") as handle:
        text = handle.read()
    match = (_search_from(_TIME, "estimated printing time (normal mode)", text)
             or next((m for m in (p.search(text) for p in _BAMBU_TIME) if m), None))
    filament = _search_from(_TOTAL_GRAMS, "total filament used [g]", text) or _BAMBU_GRAMS.search(text)
    per_tool = _search_from(_TOOL_GRAMS, "filament used [g]", text)
    return (parse_duration(match.group(1)) if match else None,
            float(filament.group(1)) if filament else None,
            per_tool.group(1) if per_tool else None)


def gcode_metadata(gcode):
    """(seconds, total grams) the slicer wrote in one plate's G-code, None where unknown."""
    try:
        return _plate_facts(gcode)[:2]
    except OSError:
        return None, None


def gcode_seconds(gcode):
    return gcode_metadata(gcode)[0]


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _part_names(job, keys=None):
    names = []
    for part in (job.get("color_manifest") or {}).get("parts") or []:
        if keys is not None and part.get("key") not in keys:
            continue
        name = re.sub(r"\.(stl|3mf|obj|step|stp)$", "", safe_label(part.get("name"), ""), flags=re.I)
        if name:
            names.append(name)
    counts = {}
    for name in names:
        counts[name] = counts.get(name, 0) + 1
    return [f"{n}× {name}" if n > 1 else name for name, n in counts.items()]


def _filament(job, keys=None, slot=None):
    """(slot, color, material) from the saved decisions; None fields when unknown."""
    dec = job.get("color_decisions") or {}
    sel = job.get("filament_selection") or dec.get("selection")
    if not sel and isinstance(dec.get("choices"), dict):
        pool = [v for k, v in dec["choices"].items() if keys is None or k in keys] or list(dec["choices"].values())
        sel = next((v for v in pool if slot is None or v.get("slot") == slot), None) or (pool[0] if pool else None)
    sel = sel or {}
    return sel.get("slot", slot), sel.get("color"), sel.get("material")


def _filaments(job, keys=None):
    """Every slot the parts in `keys` print with, in slot order, when that is more than one.

    One dict per slot: slot, color, material. A job with one saved selection,
    or whose parts all use one slot, gives [] so its posts keep their single
    "Slot N:" line. _filament alone keeps only the first part's choice, so a
    two-color print used to announce just one of its slots.
    """
    dec = job.get("color_decisions") or {}
    if job.get("filament_selection") or dec.get("selection") or not isinstance(dec.get("choices"), dict):
        return []
    by_slot = {}
    for key, choice in dec["choices"].items():
        if keys is not None and key not in keys and str(key).removeprefix("part:") not in keys:
            continue
        slot = choice.get("slot") if isinstance(choice, dict) else None
        if slot is not None and slot not in by_slot:
            by_slot[slot] = {"slot": slot, "color": choice.get("color"), "material": choice.get("material")}
    if len(by_slot) < 2:
        return []
    return [by_slot[slot] for slot in sorted(by_slot, key=lambda value: (str(type(value)), value))]


def job_materials(job):
    """Every material the job's saved filament choices name, as given."""
    dec = job.get("color_decisions") or {}
    picks = [job.get("filament_selection"), dec.get("selection")]
    if isinstance(dec.get("choices"), dict):
        picks.extend(dec["choices"].values())
    return [str(pick["material"]) for pick in picks if isinstance(pick, dict) and pick.get("material")]


def _slot_grams(gcode, mapping):
    """{slot: grams} from the slicer's per-tool '; filament used [g] = a, b' line and the
    tool -> slot mapping; {} when either is missing or they do not line up."""
    if not gcode or not isinstance(mapping, dict) or not mapping:
        return {}
    try:
        per_tool = _plate_facts(gcode)[2]
    except OSError:
        return {}
    if per_tool is None:
        return {}
    try:
        grams = [float(value) for value in per_tool.split(",") if value.strip()]
        result = {}
        for tool, slot in mapping.items():
            index = int(tool)
            if not 0 <= index < len(grams):
                return {}
            result[slot] = round(grams[index], 2)
    except (TypeError, ValueError):
        return {}
    return result


def _filament_lines(filaments, position_noun="Slot"):
    """'Slot 2: bronze, PLA+ (~6.8 g)', one per slot of a multi-slot plate; grams only when known."""
    lines = []
    for entry in filaments or ():
        grams = entry.get("filament_g")
        amount = f" (~{grams:g} g)" if isinstance(grams, (int, float)) and not isinstance(grams, bool) else ""
        lines.append(f"{position_noun} {entry.get('slot')}: "
                     + filament_label(safe_label(entry.get("color"), "color unknown"),
                                      safe_label(entry.get("material"), "material unknown")) + amount)
    return lines


def plates_of(job):
    """One dict per sliced plate: gcode, parts, slot, color, material, seconds, plate_id.

    A plate that prints with more than one slot also carries ``filaments``: one
    row per slot (slot, color, material, filament_g when the slicer says).
    """
    rows = []
    mappings = []
    derived = job.get("derived_plates") or []
    for row in derived:
        slot, color, material = _filament(job, set(row.get("part_keys") or []), row.get("slot"))
        rows.append({"gcode": row.get("gcode"), "plate": row.get("plate_id"),
                     "parts": _part_names(job, set(row.get("part_keys") or [])),
                     "slot": slot, "color": color, "material": material})
        mappings.append((set(row.get("part_keys") or []), row.get("tool_mapping")))
    if not rows and job.get("gcode"):
        slot, color, material = _filament(job)
        rows.append({"gcode": job["gcode"], "plate": None, "parts": _part_names(job),
                     "slot": slot, "color": color, "material": material})
        mappings.append((None, job.get("tool_mapping")))
    for row, (keys, mapping) in zip(rows, mappings):
        row["seconds"], row["filament_g"] = gcode_metadata(row["gcode"]) if row.get("gcode") else (None, None)
        filaments = _filaments(job, keys)
        if filaments:
            # Only a multi-slot plate gets the key: a one-slot plate's row and
            # every post built from it stay exactly as they were.
            grams = _slot_grams(row.get("gcode"), mapping)
            row["filaments"] = [{**entry, "filament_g": grams.get(entry["slot"])} for entry in filaments]
    return rows


def _title(job):
    """The job's readable name for chat: its title, else its downloaded file's name (#2039)."""
    return print_name.chat_label(job.get("title"), job.get("downloaded_file"))


def _payload_model(job):
    """The ``model`` value machine consumers (Home Assistant) read: the pre-#2039 shape, no chat escaping."""
    if job.get("title"):
        return safe_label(job["title"])
    return safe_label(Path(str(job.get("downloaded_file") or "")).stem, "Print")


def _job_files(archive):
    for path in sorted(Path(archive).glob("*/JOB.json")):
        try:
            yield path, {**json.loads(path.read_text()), '_job_path': str(path.resolve())}
        except (OSError, ValueError):
            continue


_REMOTE_DIGEST = re.compile(r".*_([0-9a-f]{64})\.[^.]+(?:\.3mf)?")


def _job_named(name, archive, printer_id=None):
    """(job, plate) for the job whose own title and plate make this printer file name, or None.

    The name of an upload is its job's title, the plate's stem and the full SHA256
    (jobs.store.remote_name), so the job it came from is known before any G-code is read. Only that
    job's file is hashed, and the hash still has to match. Without this, a name was compared by
    hashing the plate_1 of every job in the archive until one matched. None (a renamed job, another
    printer's job, an unknown file) leaves the answer to that full search.
    """
    from ..jobs.store import remote_name

    parsed = _REMOTE_DIGEST.fullmatch(name)
    if parsed is None:
        return None
    for _path, job in _job_files(archive):
        if printer_id and job.get("printer_id") != printer_id:
            continue
        for gcode in [job.get("gcode")] + [row.get("gcode") for row in job.get("derived_plates") or []]:
            if not gcode:
                continue
            local, digest = Path(gcode), parsed[1]
            uploaded = remote_name(local, digest, job)
            # A .gcode.3mf upload (#564) appends .3mf; its digest is the inner G-code's.
            same = name == uploaded or (local.suffix == ".gcode" and name == uploaded + ".3mf")
            if local.name == name or (same and local.is_file() and _sha256(local) == digest):
                return job, next((p for p in plates_of(job) if p.get("gcode") == gcode), None)
    return None


def find_job(filename, archive=None, context_path=None):
    """Resolve a Moonraker filename to (job dict or None, plate row or None).

    Order: the start-time context sidecar (written by record_start), then JOB.json lookup by
    G-code name. Moonraker names are '<stem>_<sha256>.gcode'; the stem is the local file stem.
    """
    name = Path(str(filename or "")).name
    if not name:
        return None, None
    archive = Path(archive) if archive else ARCHIVE
    original_path = Path(str(filename or "")).expanduser()
    requested_is_path = original_path.is_absolute()
    requested_path = original_path
    try:
        requested_path = requested_path.resolve()
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            __import__("logging").getLogger(__name__).debug("Could not resolve requested G-code path: %r", exc)
        else:
            __import__("logging").getLogger(__name__).warning("Could not resolve requested G-code path: %r", exc)
    # Two printers can run one remote name (same title, plate and G-code): a printer's
    # listener takes its own printer's job (#2036). A match another configured printer owns is
    # never taken: a file started on this printer's own screen can share its plain name
    # (plate_1.gcode), and its posts, pings and record would name the other printer's model.
    from .. import instance
    mine, first = instance.printer_id(), None
    others = {str(entry.get("id")) for entry in (_config.cfg() or {}).get("printers") or []} - {mine} if mine else set()
    if not requested_is_path:
        named = _job_named(name, archive, mine)
        if named:
            return named
    for path, job in _job_files(archive):
        candidates = [(None, job.get("gcode"))] + [(row, row.get("gcode")) for row in job.get("derived_plates") or []]
        for row, gcode in candidates:
            if not gcode:
                continue
            local = Path(gcode)
            hit = local.name == name
            if requested_is_path:
                try:
                    hit = local.resolve() == requested_path
                except OSError:
                    hit = False
            if not hit and local.is_file():
                # model_job.remote_name: optional "<Title>_" prefix, the plate stem, then the full SHA256.
                # A .gcode.3mf upload (#564) appends .3mf to that name; its digest is the inner
                # G-code's, so the package name binds to the same local plate.
                tail = re.escape(local.suffix) + (r"(?:\.3mf)?" if local.suffix == ".gcode" else "")
                m = re.fullmatch(rf"(?:.+_)?{re.escape(local.stem)}_([0-9a-f]{{64}}){tail}", name)
                hit = bool(m) and _sha256(local) == m[1]
            if hit:
                plate = next((p for p in plates_of(job) if p.get("gcode") == gcode), None)
                if not mine or job.get("printer_id") == mine:
                    return job, plate
                if job.get("printer_id") not in others:
                    first = first or (job, plate)
    if first:
        return first
    try:
        from . import print_records
        ctx = json.loads(Path(context_path or CONTEXT_PATH).read_text())
        entry = next((jobs[name] for jobs in print_records.context_maps(ctx)
                      if isinstance(jobs.get(name), dict)), None)
        if isinstance(entry, dict) and entry.get("title"):
            sl = entry.get("slicer_settings") or {}
            spool = entry.get("active_spool") or {}
            job = {"title": entry["title"], "gcode": sl.get("local_gcode"),
                   "started_by": entry.get("started_by")}
            plate = {"gcode": sl.get("local_gcode"), "plate": None, "parts": [],
                     "slot": None, "color": spool.get("color"), "material": spool.get("material"),
                     "seconds": parse_duration(entry.get("estimated_time"))}
            return job, plate
    except (ValueError, AttributeError) as exc:
        __import__("logging").getLogger(__name__).warning("Invalid start-context sidecar: %r", exc)
    except FileNotFoundError as exc:
        __import__("logging").getLogger(__name__).debug("Start-context sidecar unavailable: %r", exc)
    except OSError as exc:
        __import__("logging").getLogger(__name__).warning("Could not read start-context sidecar: %r", exc)
    return None, None


def _print_number(job):
    """Read the print's number without assigning one from a listener render.

    A job dict that carries this launch's own number (a start record context)
    wins; otherwise the job's NEWEST print number from the registry (a job
    printed again has several; its first would name an older print).
    """
    if isinstance(job, dict):
        own = job.get('print_number')
        if isinstance(own, int) and not isinstance(own, bool) and own > 0:
            return own
    path = job.get('_job_path') if isinstance(job, dict) else None
    if not path:
        return None
    try:
        from . import print_control
        return print_control.latest_number_for_job(path)
    except (OSError, ValueError, AttributeError, ImportError):
        return None


def _position_noun(job):
    """'Toolhead' for a multi_tool job's positions, 'Slot' for every other printer (#346)."""
    try:
        from .. import printers
        model = (job or {}).get("printer_model")
        adapter = printers.get(model) if model else printers.current()
        return "Toolhead" if adapter.multi_tool else "Slot"
    except Exception:
        return "Slot"


def announcement_printer_name(job=None):
    """The roster display name a lifecycle announcement is about (#536), or None.

    Only a multi-printer roster names the printer — a one-printer install's
    announcements stay byte-identical. The name comes from the job's stamped
    printer when a job is known, else from the printer this process serves
    (its per-printer listener identity), else the default entry.
    """
    try:
        entries = list((_config.cfg() or {}).get("printers") or [])
    except Exception:
        return None
    if len(entries) <= 1:
        return None
    pid = str((job or {}).get("printer_id") or "")
    if not pid:
        try:
            from .. import listeners
            pid = str(listeners.instance_printer_id() or "")
        except Exception:
            pid = ""
    if pid:
        for entry in entries:
            if str(entry.get("id")) == pid:
                return str(entry.get("name") or entry.get("id"))
        return pid
    first = entries[0]
    return str(first.get("name") or first.get("id"))


def format_confirmed_print(*, model, parts=(), plate=None, slot=None, color=None, material=None,
                           filament_g=None, seconds=None, finish=None, kind="started", plates_total=None,
                           print_number=None, position_noun="Slot", printer_name=None, filaments=None,
                           chat=True):
    """Human readable, hash free message for one print event.

    ``filaments`` (a multi-slot plate's per-slot rows from plates_of) replaces
    the single slot line with one line per slot. ``chat=False`` leaves the
    name without chat escaping, for the MQTT/ntfy copy.
    """
    # ``model`` is already a resolved name (_title); only make it inert for chat.
    shown = " ".join(str(model or "").split()) or print_name.UNTITLED
    details = [f"{VERBS.get(kind, VERBS['started'])}: {print_name.chat_safe(shown) if chat else shown}"]
    if print_number:
        details.append(f"Print #{print_number}")
    pieces = [safe_label(part) for part in parts if str(part or "").strip()]
    if pieces:
        details.append("Parts: " + ", ".join(pieces))
    if plate is not None:
        details.append(f"Plate {plate}" + (f" of {plates_total}" if plates_total and plates_total > 1 else ""))
    if filaments and len(filaments) > 1:
        details.extend(_filament_lines(filaments, position_noun))
    elif slot is not None or color or material:
        prefix = f"{position_noun} {slot}: " if slot is not None else "Filament: "
        details.append(prefix + filament_label(safe_label(color, 'color unknown'),
                                               safe_label(material, 'material unknown')))
    if filament_g is not None:
        details.append(f"Filament: {filament_g:g} g")
    if kind in ("started", "slice"):
        details.append(f"Estimated total: ~{human(seconds + WARMUP_S)} (printing: {human(seconds)})"
                       if isinstance(seconds, (int, float)) and seconds >= 0 else "Estimated total: unknown")
        if finish:
            details.append(f"Approx. finish: {finish}")
    if printer_name:
        # A trailing line, not headline text: first-line consumers (the
        # stop/resume name extraction) keep reading the model line (#536).
        details.append(f"Printer: {printer_name}")
    return scrub("\n".join(details))


def plate_payload(kind, filename, archive=None, context_path=None):
    """Sanitized structured equivalent of the native plate line for HA consumers."""
    job, plate = find_job(filename, archive, context_path)
    if not job:
        return None
    row = plate or {}
    return {
        "model": _payload_model(job),
        "plate": row.get("plate"),
        "parts": list(row.get("parts") or []),
        "slot": row.get("slot"),
        "color": safe_label(row.get("color"), "") or None,
        "material": safe_label(row.get("material"), "") or None,
        "filament_g": row.get("filament_g"),
        "estimated_seconds": row.get("seconds"),
    }


def preparation_bed_details(job, gcode):
    """Describe the selected artifact, never infer its saved bed source from today's settings."""
    from ..core import build_plate

    job = job or {}
    selected = next((row for row in job.get("derived_plates") or ()
                     if row.get("gcode") == str(gcode)), None)
    provenance = ((selected if selected is not None else job).get("provenance") or {})
    plate = provenance.get("build_plate")
    source = (provenance.get("temperature_resolution") or {}).get("sources") or {}
    return [f"Build plate: {build_plate.label(plate)}",
            f"Bed temperature source: {safe_label(source.get('bed'), 'not recorded')}"]


def preparation_hardware_details(job, gcode):
    """Name the nozzle the selected artifact was sliced for when the hardware record did not name it (#2232).

    The record is what is fitted. A nozzle taken from the printer's settings or from the model
    default instead is a fallback, so the preparation message says which one stood in.
    """
    job = job or {}
    selected = next((row for row in job.get("derived_plates") or ()
                     if row.get("gcode") == str(gcode)), None)
    provenance = ((selected if selected is not None else job).get("provenance") or {})
    hw = provenance.get("hardware_resolution") or {}
    if not isinstance(hw, dict):
        return []
    parts = []
    for value, source, shown in (
            (hw.get("nozzle_diameter_mm"), hw.get("nozzle_diameter_source"),
             lambda v: f"{float(v):g} mm"),
            (hw.get("nozzle_type"), hw.get("nozzle_type_source"),
             lambda v: str(v).replace("_", " "))):
        if value is None or not source or source == "hardware record":
            continue
        try:
            parts.append(f"{shown(value)} ({safe_label(source, 'source not recorded')})")
        except (TypeError, ValueError):
            continue
    return [f"Nozzle: {', '.join(parts)}"] if parts else []


def format_preparation(job, plate=None):
    """Exact bound job/plate summary used before starting; never re-resolves a filename.

    A material that damages the configured build plate (#1788 phase C, for
    example PETG on smooth PEI) adds one warning line. It never blocks.
    """
    row = plate or {}
    text = format_confirmed_print(
        model=_title(job or {}), parts=row.get("parts") or (), plate=row.get("plate"),
        slot=row.get("slot"), color=row.get("color"), material=row.get("material"),
        filaments=row.get("filaments"),
        filament_g=row.get("filament_g"), seconds=row.get("seconds"), kind="slice",
        plates_total=len((job or {}).get("derived_plates") or []) or None,
        print_number=_print_number(job or {}), position_noun=_position_noun(job),
        printer_name=announcement_printer_name(job))
    return text + "".join(f"\n**Plate:** {line}" for line in _plate_warnings(job, row))


def _plate_warnings(job, row):
    """The build-plate warning lines for this plate's materials (#1788 phase C); [] when none apply."""
    from ..core import build_plate

    materials = [entry.get("material") for entry in (row.get("filaments") or ()) if isinstance(entry, dict)]
    if not materials and row.get("material"):
        materials = [row.get("material")]
    plate = build_plate.plate_for((job or {}).get("printer_id"))
    return build_plate.warnings(materials, plate)


def format_started(job, plate=None, now=None):
    """Exact bound start summary, avoiding another filename lookup after approval."""
    row = plate or {}
    seconds = row.get("seconds")
    return format_confirmed_print(
        model=_title(job or {}), parts=row.get("parts") or (), plate=row.get("plate"),
        slot=row.get("slot"), color=row.get("color"), material=row.get("material"),
        filaments=row.get("filaments"),
        filament_g=row.get("filament_g"), seconds=seconds,
        finish=finish_text(seconds, now), kind="started",
        plates_total=len((job or {}).get("derived_plates") or []) or None,
        print_number=_print_number(job or {}), position_noun=_position_noun(job),
        printer_name=announcement_printer_name(job))


def format_event(kind, filename, now=None, archive=None, context_path=None, extra=None, emit=True):
    """Message for a Moonraker event on `filename`. Falls back to a scrubbed file label.

    ``emit`` queues the MQTT/ntfy event on the notify worker (never I/O on
    this path). A caller that only wants the name or text passes
    ``emit=False`` so no event is invented.
    """
    job, plate = find_job(filename, archive, context_path)
    printer_name = announcement_printer_name(job)

    def build(chat):
        # Chat escaping is for chat posts only; the MQTT/ntfy copy gets the plain name.
        if not job:
            name = print_name.label(None, filename)
            message = f"{VERBS.get(kind, VERBS['started'])}: {print_name.chat_safe(name) if chat else name}"
            if printer_name:
                message += f"\nPrinter: {printer_name}"
        else:
            seconds = (plate or {}).get("seconds")
            total = len(job.get("derived_plates") or []) or None
            message = format_confirmed_print(
                model=print_name.label(job.get("title"), job.get("downloaded_file")),
                parts=(plate or {}).get("parts") or (), plate=(plate or {}).get("plate"),
                slot=(plate or {}).get("slot"), color=(plate or {}).get("color"),
                material=(plate or {}).get("material"), filament_g=(plate or {}).get("filament_g"),
                filaments=(plate or {}).get("filaments"),
                seconds=seconds, finish=finish_text(seconds, now) if kind == "started" else None,
                kind=kind, plates_total=total, print_number=_print_number(job),
                position_noun=_position_noun(job), printer_name=printer_name, chat=chat)
        if extra:
            message += "\n" + scrub(extra)
        return scrub(message)

    message = build(chat=True)
    if emit:
        try:
            from ..notify import emit_queued, event_for
            name = event_for(kind, extra)
            if name:
                emit_queued(name, build(chat=False))
        except Exception:
            __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    # No mention is appended here, for any kind (#1095): the notify emit
    # above and every chat platform get the same plain text, and whether
    # the Discord post pings the starter is decided by starter_pings at
    # the send path, from the post kind and this job; the Discord sender
    # then puts the one <@id> in the posted content (bot.rest.starter_mention).
    return message


def _copies(job):
    try:
        return max(1, int(job.get("copies") or 1))
    except (TypeError, ValueError):
        return 1


def _sliced_copies(job):
    """Copies the G-code really contains, as recorded by the slicer path that cloned them.

    Merged, per plate, per part and split slicing never clone copies and record nothing; a record
    from an earlier slice no longer matches the job's current G-code, so it counts as one copy.
    """
    record = job.get("sliced_copies")
    if job.get("derived_plates") or not isinstance(record, dict) or record.get("gcode") != job.get("gcode"):
        return 1
    try:
        return max(1, int(record.get("copies") or 1))
    except (TypeError, ValueError):
        return 1


def _site_plate(job, plate):
    """The model page's own per-plate (seconds, grams) for plate `plate`, or (None, None)."""
    plates = (job.get("selected_source") or {}).get("plates")
    if not isinstance(plates, list) or not isinstance(plate, int) or not 1 <= plate <= len(plates):
        return None, None
    row = plates[plate - 1] if isinstance(plates[plate - 1], dict) else {}

    def num(value):
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 1e7
        return float(value) if ok else None
    return num(row.get("prediction_s")), num(row.get("weight_g"))


_OBJECT_START = re.compile(r"^\s*(?:; printing object (.+?)|EXCLUDE_OBJECT_START NAME=(\S+))\s*$")
_OBJECT_END = re.compile(r"^\s*(?:; stop printing object\b|EXCLUDE_OBJECT_END\b)")
_E_WORD = re.compile(r"\bE\s*(-?\d+(?:\.\d+)?|-?\.\d+)", re.I)


def _object_key(name):
    """A slicer object label or a part name reduced to comparable form:
    no file extension, no Orca ' id:N copy N' suffix, letters and digits only."""
    name = re.sub(r"\s+id\s*:\s*\S+\s+copy\s+\d+\s*$", "", str(name or ""), flags=re.I)
    name = re.sub(r"\.(stl|3mf|obj|step|stp)$", "", name.strip(), flags=re.I)
    return re.sub(r"[^0-9a-z]", "", name.casefold())


# Parsed per-object extrusion, keyed by file identity (path, size, mtime): one plate's G-code is
# read once per intake instead of once per Ready question, spool projection and start breakdown.
# A 57 MB U1 plate took seconds per parse on the bot's event loop (2026-12-17).
_EXTRUSION_MEMO: dict = {}
_EXTRUSION_MEMO_MAX = 16
_EXTRUSION_LOCK = __import__("threading").Lock()  # callers run in worker threads


def _object_extrusion(gcode):
    """{object key: mm of filament extruded inside that object's blocks}; {} when unknown.

    Copies of one object (Orca's 'copy N') add up under one key. Only E moves
    inside '; printing object' / EXCLUDE_OBJECT_START blocks count, net of
    retractions, so the purge, skirt and wipe moves are nobody's. Memoized while
    the file is unchanged; the caller gets its own copy.
    """
    try:
        info = os.stat(gcode)
        key = (os.fspath(gcode), info.st_size, info.st_mtime_ns)
    except (OSError, TypeError):
        return {}
    with _EXTRUSION_LOCK:
        cached = _EXTRUSION_MEMO.get(key)
    if cached is None:
        cached = _parse_object_extrusion(gcode)
        with _EXTRUSION_LOCK:
            if len(_EXTRUSION_MEMO) >= _EXTRUSION_MEMO_MAX:
                _EXTRUSION_MEMO.pop(next(iter(_EXTRUSION_MEMO)))
            _EXTRUSION_MEMO[key] = cached
    return dict(cached)


def _parse_object_extrusion(gcode):
    try:
        handle = open(gcode, errors="ignore")
    except (OSError, TypeError):
        return {}
    absolute_e, last_e, current, out = True, 0.0, None, {}
    with handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            if line[0] == ";" or line[0] == "E":
                start = _OBJECT_START.match(line)
                if start:
                    current = _object_key(start.group(1) or start.group(2))
                elif _OBJECT_END.match(line):
                    current = None
                continue
            head = line[:3].upper()
            if head == "M82":
                absolute_e = True
            elif head == "M83":
                absolute_e = False
            elif head == "G92":
                found = _E_WORD.search(line.split(";")[0])
                if found:
                    last_e = float(found.group(1))
            elif head[:2] in ("G1", "G0") and (len(line) < 3 or not line[2].isdigit()):
                found = _E_WORD.search(line.split(";")[0])
                if not found:
                    continue
                value = float(found.group(1))
                delta = value - last_e if absolute_e else value
                if absolute_e:
                    last_e = value
                if current:  # net: a retraction and its unretraction cancel out
                    out[current] = out.get(current, 0.0) + delta
    return {key: mm for key, mm in out.items() if mm > 0}


def _shares(group, plate_gcode, extrusion):
    """Relative weights for the parts in one slot group: their own extrusion in
    the G-code first, else their model volume, else equal."""
    if len(group) > 1 and plate_gcode:
        if extrusion.get("data") is None:
            extrusion["data"] = _object_extrusion(plate_gcode)
        by_object = extrusion["data"]
        names = [_object_key(part.get("name")) for part, _vol in group]
        if by_object and all(by_object.get(name) for name in names):
            same = {name: names.count(name) for name in names}
            return [by_object[name] / same[name] for name in names]
    vols = [vol for _part, vol in group]
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in vols):
        return [float(v) for v in vols]
    return [1.0] * len(group)


def _part_rows(job, keys, plate_g, slot_grams=None, gcode=None):
    """Parts on one plate with their own share of the plate's grams.

    Each slot's grams come from the slicer's per-tool figures when known
    (``slot_grams``), else the plate total is shared. Within a slot, a part's
    share follows its own extrusion in the G-code, else its volume, and only
    then an equal split. Never the extruder or plate total repeated on every
    part: shares always sum to the grams they divide.
    """
    parts = [p for p in (job.get("color_manifest") or {}).get("parts") or []
             if keys is None or p.get("key") in keys]
    dec = job.get("color_decisions") or {}
    choices = dec.get("choices") if isinstance(dec.get("choices"), dict) else {}
    picked = []
    for part in parts:
        sel = (choices.get(part.get("key")) or choices.get("part:" + str(part.get("key")))
               or job.get("filament_selection") or dec.get("selection") or {})
        picked.append((part, sel))
    slot_grams = {slot: g for slot, g in (slot_grams or {}).items()
                  if isinstance(g, (int, float)) and not isinstance(g, bool)}
    by_slot = bool(parts) and bool(slot_grams) and all(sel.get("slot") in slot_grams for _p, sel in picked)
    groups = {}
    for index, (part, sel) in enumerate(picked):
        groups.setdefault(sel.get("slot") if by_slot else None, []).append(index)
    grams = [None] * len(parts)
    extrusion = {}
    for slot, members in groups.items():
        total = slot_grams[slot] if by_slot else plate_g
        if total is None:
            continue
        weights = _shares([(parts[i], parts[i].get("volume_mm3")) for i in members], gcode, extrusion)
        whole = sum(weights)
        for i, weight in zip(members, weights):
            grams[i] = total * weight / whole if whole else None
    rows = {}
    for (part, sel), share in zip(picked, grams):
        name = re.sub(r"\.(stl|3mf|obj|step|stp)$", "", safe_label(part.get("name"), ""), flags=re.I) or "Part"
        color = safe_label(part.get("author_color") or sel.get("color"), "") or None
        material = safe_label(sel.get("material"), "") or None
        # Same name in different colors or materials stays separate rows.
        row = rows.setdefault((name, color, material), {"name": name, "qty": 0, "filament_g": 0.0,
                                                        "color": color, "material": material})
        row["qty"] += 1
        row["filament_g"] = None if share is None or row["filament_g"] is None else row["filament_g"] + share
    for row in rows.values():
        if row["filament_g"] is not None:
            row["filament_g"] = round(row["filament_g"], 1)
    return list(rows.values())


def plate_estimates(job):
    """One estimate per plate: time and grams from the sliced G-code, else the model page's plate
    estimate, else None (unknown, never zero). Parts carry their own gram share and quantity.

    Copies are cloned into the sliced plate, so G-code figures already cover them; page figures
    are per single copy and are multiplied here.
    """
    copies = _sliced_copies(job)
    derived = job.get("derived_plates") or []
    result = []
    for number, row in enumerate(plates_of(job), 1):
        keys = set(derived[number - 1].get("part_keys") or []) or None if derived else None
        seconds, grams, basis = row.get("seconds"), row.get("filament_g"), "sliced"
        site_s, site_g = _site_plate(job, row.get("plate") or number)
        if seconds is None and site_s is not None:
            seconds, basis = site_s * copies, "model page"
        if grams is None and site_g is not None:
            grams = site_g * copies
        sliced_g = row.get("filament_g") is not None  # model page grams are per plate only
        slot_grams = {entry.get("slot"): entry.get("filament_g") for entry in row.get("filaments") or ()}
        parts = _part_rows(job, keys, grams, slot_grams if sliced_g else None,
                           row.get("gcode") if sliced_g else None)
        for part in parts:
            part["qty"] *= copies
        result.append({"plate": row.get("plate") or number, "seconds": seconds, "filament_g": grams,
                       "basis": basis if seconds is not None else "unknown", "parts": parts})
    return result


def format_estimate_breakdown(job):
    """Per-plate time, per-part grams and quantity, then aggregate totals. Warmup is noted separately."""
    plates = plate_estimates(job)
    if not plates:
        return "Estimate unknown"
    many = len(plates) > 1
    copies = _sliced_copies(job)
    lines = []
    for row in plates:
        if row["seconds"] is not None:
            time_text = f"~{human(row['seconds'])}" + (" (model page estimate)" if row["basis"] == "model page" else "")
        else:
            time_text = "time unknown"
        parts = []
        for part in row["parts"]:
            look = " ".join(v for v in (part["color"], part["material"]) if v)
            grams = f"~{part['filament_g']:g} g" if part["filament_g"] is not None else "grams unknown"
            qty = f" x{part['qty']}" if part["qty"] > 1 else ""
            parts.append(f"{part['name']}{qty} ({', '.join(v for v in (look, grams) if v)})")
        shown = "; ".join(parts[:4]) + (f"; +{len(parts) - 4} more" if len(parts) > 4 else "")
        if not parts and row["filament_g"] is not None:
            shown = f"~{row['filament_g']:g} g"
        lines.append(f"{'Plate ' + str(row['plate']) if many else 'Plate'}: {time_text}" + (f" · {shown}" if shown else ""))
    if len(lines) > 10:  # many plates: keep Discord short; the totals below still cover every plate
        lines = lines[:10] + [f"+{len(lines) - 10} more plates"]
    known = [r["seconds"] for r in plates if r["seconds"] is not None]
    grams = [r["filament_g"] for r in plates if r["filament_g"] is not None]
    unknown = len(plates) - len(known)
    total = sum(known)
    warm = f"+~{WARMUP_S // 60} min warmup" + (" per plate" if many else "")
    if not known:
        head = f"Total: time unknown ({warm})"
    elif unknown:
        head = f"Total: at least ~{human(total)} printing, {unknown} plate{'s' if unknown > 1 else ''} unknown ({warm})"
    else:
        head = f"Total: ~{human(total)} printing ({warm})"
    head += (f", {'at least ' if len(grams) < len(plates) else '~'}{sum(grams):g} g filament"
             if grams else ", filament unknown")
    if copies > 1:
        head += f" for {copies} copies"
    lines.append(head)
    return scrub("\n".join(lines))


def _conversion_record(holder):
    """The conversion provenance a job or derived plate carries, or None.

    The slicer adapter stores None when building the record failed, and older
    or hand-edited JOB.json files may hold anything: a missing, None or
    non-dict record at either level is no record, never an error.
    """
    provenance = holder.get('provenance') if isinstance(holder, dict) else None
    record = provenance.get('conversion_provenance') if isinstance(provenance, dict) else None
    return record if isinstance(record, dict) else None


def _conversion_line(records):
    """One concise 'Conversion:' line for the consequential facts in `records`, or None."""
    records = [record for record in records if record]
    # Unknown intent is only worth a line for a foreign project; a plain STL
    # or native job (source_format 'unknown', or intent 'not_applicable') has
    # no designer settings whose intent could be unknown. Records without a
    # format predate the field and were all written for projects.
    unknown = any(record.get('intent_status') == 'unknown'
                  and record.get('source_format') != 'unknown' for record in records)
    conflicts = sum(len(record['unresolved_conflicts']) for record in records
                    if isinstance(record.get('unresolved_conflicts'), list))
    if not (unknown or conflicts):
        return None
    details = []
    if unknown:
        details.append('designer intent unknown for some settings')
    if conflicts:
        details.append(f'{conflicts} designer setting conflict(s) resolved by destination profile')
    artifacts = sorted({record['artifact'] for record in records
                        if isinstance(record.get('artifact'), str) and record['artifact']})
    suffix = f' (full record: {artifacts[0]})' if artifacts else ''
    return 'Conversion: ' + '; '.join(details) + suffix


def format_slice_summary(job, now=None):
    """Post slice summary straight from JOB.json: model, parts per plate, filament, estimates."""
    rows = plates_of(job)
    lines = [f"Sliced: {_title(job)}"]
    line = _conversion_line([_conversion_record(job)])
    if line:
        lines.append(line)
    derived = job.get('derived_plates')
    if isinstance(derived, list) and derived:
        line = _conversion_line([_conversion_record(row) for row in derived])
        if line:
            lines.append(line)
    total = 0
    total_filament = 0.0
    filament_known = True
    known = True
    noun = _position_noun(job).lower()
    for row in rows:
        label = f"Plate {row['plate']}" if row.get("plate") is not None else "Plate"
        parts = ", ".join(row["parts"]) or "all parts"
        slot = f"{noun} {row['slot']}" if row.get("slot") is not None else f"{noun} unknown"
        # The position leads ('slot 1: Black, PLA'): the filament label carries its own comma, so a
        # trailing ', slot 1' would read as one more list item (FILAMENT-TYPES-DESIGN section 4).
        fil = f"{slot}: " + filament_label(safe_label(row['color'], 'color unknown'),
                                          safe_label(row['material'], 'material unknown'))
        if row.get("filaments"):
            fil = "; ".join(f"{noun} {entry.get('slot')}: "
                            + filament_label(safe_label(entry.get("color"), "color unknown"),
                                             safe_label(entry.get("material"), "material unknown"))
                            for entry in row["filaments"])
        est = human(row["seconds"]) if row.get("seconds") is not None else "estimate unknown"
        grams = row.get("filament_g")
        amount = f" | {grams:g} g" if grams is not None else ""
        lines.append(f"{label}: {parts} | {fil}{amount} | {est}")
        if grams is None:
            filament_known = False
        else:
            total_filament += grams
        if row.get("seconds") is None:
            known = False
        else:
            total += row["seconds"]
    if rows and filament_known:
        lines.append(f"Total filament: {total_filament:g} g")
    if rows and known:
        lines.append(f"Estimated total: ~{human(total + WARMUP_S)} (printing: {human(total)})")
        lines.append(f"Approx. finish if started now: {finish_text(total, now)}")
    auto_scale = job.get('auto_scale')
    if isinstance(auto_scale, dict):
        original = auto_scale.get('original_mm') or ()
        final = auto_scale.get('final_mm') or ()
        if len(original) == 3 and len(final) == 3:
            original_text = ' x '.join(f'{float(value):g}' for value in original)
            final_text = ' x '.join(f'{float(value):g}' for value in final)
            lines.append(f'Auto-scale: {original_text} mm treated as inches, scaled 25.4x -> {final_text} mm')
    else:
        provenance = job.get('unit_provenance')
        if isinstance(provenance, dict) and provenance.get('source') == 'user_confirmation' \
                and provenance.get('units') == 'mm':
            original = provenance.get('original_mm') or ()
            if len(original) == 3:
                original_text = ' x '.join(f'{float(value):g}' for value in original)
                lines.append(f'Units: millimeters confirmed, printed at authored size {original_text} mm')
    # Thermal assumptions (issue #720): registry facts for the job's model,
    # unknown shown as unknown. Only when the job names a registered model
    # and prints a material that needs an enclosure; other jobs keep the
    # summary they had. This reports facts only — it sends no fan,
    # temperature or chamber command.
    try:
        from ..knowledge.thermal import thermal_lines_for_job
        lines.extend(thermal_lines_for_job(job.get("printer_model"), job_materials(job),
                                           printer_id=job.get("printer_id")))
    except Exception:
        __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    return scrub("\n".join(lines))
