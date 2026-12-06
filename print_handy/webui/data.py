"""Web UI Data tab and Pasta Wrapped pages (#956).

``GET /data`` and ``GET /wrapped`` are the pages; ``GET /api/data``
and ``GET /api/wrapped`` are the same payloads as JSON;
``POST /wrapped/video`` compiles the Wrapped video,
``POST /wrapped/reel`` compiles the pasta reel
(:mod:`print_handy.webui.pasta_reel`) and
``POST /wrapped/share`` exports the static share bundle
(:mod:`print_handy.webui.share_export`).

The surface is on by default (settings restructure stage 5), under
two switches: ``[timelapse] data_enabled`` gates the Data tab and
``[timelapse] wrapped_enabled`` gates Wrapped. Both default true;
while data_enabled is unset it follows wrapped_enabled (the loader
bakes the followed value in and stamps ``data_enabled_explicit``
false, and :func:`data_enabled` applies the same fallback to a
loaded or raw mapping alike). While a switch is off, its routes
answer 403 with the reason naming that switch, and the navigation
carries only the links whose switch is on. The video step
and the pasta reel additionally need ``[timelapse] wrapped_video``
(default false); while that is off the Wrapped page says so by name
and both video routes refuse by name. Whether a year's pasta reel may
be built and shown is asked in one place, :func:`reel_revealed`.

Aggregation is read-only over the print JSON records
(:mod:`print_handy.core.print_stats`); the records vault comes from
the loaded settings the server already carries (``[paths]
records_vault``), never from new global state. The video trigger is a
page form POST (the Spools page pattern: a login session plus the
server form token, checked by the server), because it is a browser
action from the Wrapped page, not an API call — API POSTs here would
need the header-only rule and a browser could never use them.

Each handler returns ``(http_code, body)`` in the Web UI's
``{ok, reason}`` shape, or an HTML string for a page render.
"""
from __future__ import annotations

import html
import logging
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..core import print_stats, wrapped_joins
from . import pasta_reel
from . import share_export
from . import data_page
from . import shell
from . import wrapped_video as video_module

logger = logging.getLogger(__name__)

DATA_OFF_REASON = ("the Data tab is off: set "
                   "[timelapse] data_enabled = true to allow it. Nothing shown.")
WRAPPED_OFF_REASON = ("Pasta Wrapped is off: set "
                      "[timelapse] wrapped_enabled = true to allow it. Nothing shown.")
VIDEO_OFF_REASON = ("the Wrapped video is off: set [timelapse] wrapped_video = true "
                    "(with wrapped_enabled on) to allow it. Nothing was compiled.")
REEL_HIDDEN_REASON = ("this pasta reel is still under wraps. It unwraps with the rest of "
                      "Wrapped. Nothing was compiled.")


def wrapped_enabled(data) -> bool:
    return bool(((data or {}).get("timelapse") or {}).get("wrapped_enabled", True))


def data_enabled(data) -> bool:
    """The Data tab switch: data_enabled when set, else wrapped_enabled.

    A loaded settings mapping carries ``data_enabled_explicit`` (the
    loader stamps it, the ``mode_explicit`` pattern): while it is
    false the baked ``data_enabled`` value is only the followed one,
    so the gate keeps following ``wrapped_enabled`` on that mapping
    instead of treating the baked value as a pin. A raw mapping
    without the flag keeps the plain fallback: an absent
    ``data_enabled`` follows, a present one pins.
    """
    timelapse = (data or {}).get("timelapse") or {}
    if timelapse.get("data_enabled_explicit") is False:
        return wrapped_enabled(data)
    value = timelapse.get("data_enabled")
    if value is None:
        return wrapped_enabled(data)
    return bool(value)


# Pasta Wrapped is a surprise, Spotify style: the records keep counting all
# year, and the year's recap opens on December 1. Until then the current
# year is sealed on every Wrapped surface (page, API, video, share), and
# the Wrapped tab is in the navigation only in December and January, the
# weeks people actually look at it. Past years stay open by URL.
REVEAL_MONTH, REVEAL_DAY = 12, 1
SEASON_MONTHS = (12, 1)


def _now(tz):
    return datetime.now(tz)


def _today(data, now=None):
    tz = _display_tz(data)
    return (now.astimezone(tz) if now is not None else _now(tz)).date()


def reveal_text(year) -> str:
    return f"December 1, {int(year)}"


def wrapped_revealed(data, year, now=None) -> bool:
    """Whether ``year``'s Wrapped has opened: any past year, or the current
    year from December 1 on."""
    today = _today(data, now)
    year = int(year)
    return year < today.year or (year == today.year
                                 and (today.month, today.day) >= (REVEAL_MONTH, REVEAL_DAY))


def wrapped_in_season(data, now=None) -> bool:
    """Whether the Wrapped tab belongs in the navigation right now."""
    return _today(data, now).month in SEASON_MONTHS


def _sealed_reason(year, what="Nothing shown."):
    return (f"Pasta Wrapped {int(year)} is still under wraps: it opens on "
            f"{reveal_text(year)}. Keep printing; it is all being counted. {what}")


def ai_video_enabled(data) -> bool:
    return bool(((data or {}).get("timelapse") or {}).get("wrapped_video", False))


def nav_for(data, now=None):
    """The shell nav for a settings mapping: the Data link while its switch
    is on, the Wrapped link while its switch is on and it is in season."""
    entries = list(shell.NAV[:-1])
    if data_enabled(data):
        entries.append(("/data", "Data"))
    if wrapped_enabled(data) and wrapped_in_season(data, now):
        entries.append(("/wrapped", "Wrapped"))
    entries.append(shell.NAV[-1])
    return tuple(entries)


def _vault(data, records_vault):
    if records_vault is not None:
        return Path(records_vault)
    return Path(((data or {}).get("paths") or {}).get("records_vault") or ".")


def archive_root(data) -> Path:
    """The job archive for these settings, or a folder under the home dir.

    Moved here from the removed Layers page module (#1447): the Projects
    readout reads archived jobs through it, and it belongs with the other
    settings-path resolvers.
    """
    paths = (data or {}).get("paths") or {}
    archive = paths.get("archive")
    if archive:
        return Path(str(archive)).expanduser()
    return Path(str(paths.get("state_home") or ".")) / "archive"


# ------------------------------------------------------------------ cache
#
# Every Data or Wrapped load used to read and parse every record, rebuild
# the receipt/JOB joins over all of them, aggregate (twice on Wrapped) and
# re-glob the clip folders. The results are now kept for a short time,
# keyed on what they were computed from: the records folder's fingerprint
# (record count, newest modification time, total size), the year, the
# display timezone and the files the joins read. A new or changed record
# changes the key at once; the time-to-live only bounds how stale the
# receipt, JOB.json, clip and Spoolman inputs (which have no cheap
# fingerprint) can look.

SUMMARY_TTL_S = 30.0
SPOOLMAN_TTL_S = 60.0
SPOOLMAN_TIMEOUT_S = 2.0
_CACHE_MAX = 64
_cache = {}
_cache_lock = threading.Lock()
_build_lock = threading.RLock()


def clear_cache():
    """Forget every cached view (tests, and a way to force a rebuild)."""
    with _cache_lock:
        _cache.clear()


def _cached(key, build, ttl=SUMMARY_TTL_S, serialize=True):
    """The value for ``key`` if fresh, else ``build()`` stored under it.

    Builds are serialized by default, so two page loads arriving together
    compute a summary once instead of twice.
    """
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
    lock = _build_lock if serialize else threading.Lock()
    with lock:
        with _cache_lock:
            hit = _cache.get(key)
            if hit is not None and time.monotonic() - hit[0] < ttl:
                return hit[1]
        value = build()
        with _cache_lock:
            if len(_cache) >= _CACHE_MAX:
                oldest = min(_cache, key=lambda k: _cache[k][0])
                _cache.pop(oldest, None)
            _cache[key] = (time.monotonic(), value)
        return value


def _stamp(path):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _records_fingerprint(vault):
    """(count, newest modification time, total bytes) of the record files."""
    count = newest = size = 0
    try:
        with os.scandir(print_stats.prints_dir(vault)) as entries:
            for entry in entries:
                if entry.name.startswith("print-") and entry.name.endswith(".json"):
                    stat = entry.stat()
                    count += 1
                    newest = max(newest, stat.st_mtime_ns)
                    size += stat.st_size
    except OSError as exc:
        # Partial directory scans must not become a shared, stale cache key.
        logger.debug("could not enumerate print records [PH_WRAPPED_RECORDS]: %s", exc)
        return (count, newest, size, uuid.uuid4().hex)
    return (count, newest, size)


def _tz_key(tz):
    return getattr(tz, "key", None) or str(tz)


def _sources(data):
    """The joins' input folders: (archive dir, intake receipts dir)."""
    archive_dir = ((data or {}).get("paths") or {}).get("archive")
    receipts_dir = os.environ.get("PRINT_HANDY_INTAKE_RECEIPTS")
    if not receipts_dir:
        try:
            from .. import settings as _settings
            receipts_dir = str(_settings.state_dir(data) / "model-link-intakes")
        except Exception:
            receipts_dir = None
    return (str(archive_dir) if archive_dir else None, receipts_dir)


def _load(data, records_vault):
    """(records, skipped_names), cached on the records folder's fingerprint."""
    vault = _vault(data, records_vault)
    key = ("records", str(vault), _records_fingerprint(vault))
    return _cached(key, lambda: print_stats.load_records(vault))


def _load_events(data, records_vault):
    """(events_or_None, skipped_lines): the watchdog events file.

    None (not an empty list) when no events file exists, so the
    aggregate keeps the honest not_recorded pasta state (#981 v2).
    """
    vault = _vault(data, records_vault)

    def build():
        try:
            events, skipped, exists = print_stats.load_watchdog_events(vault)
        except Exception:
            return None, []
        return (events if exists else None), skipped

    key = ("events", str(vault), _stamp(print_stats.watchdog_events_path(vault)))
    return _cached(key, build)


def _load_enrichments(data, records, year=None, tz=None, records_vault=None):
    """The receipt/JOB joins, or None when they cannot be built.

    Fail-soft by design: the joins are read-only beside the records,
    and a broken archive or receipts folder must never take the Data
    tab down with it. Receipts live where model_job reads them
    (``PRINT_HANDY_INTAKE_RECEIPTS`` or ``<state>/model-link-intakes``).
    Per-record work (stop sidecars, archived G-code) is done only for the
    selected year's records, and the per-record color splits recovered
    from archived G-code persist beside the Wrapped outputs, so each is
    read once.
    """
    try:
        archive_dir, receipts_dir = _sources(data)
        scope = (print_stats.records_in_year(records, year, tz)
                 if year is not None else None)
        return wrapped_joins.build_enrichments(
            records, archive_dir=archive_dir, receipts_dir=receipts_dir, scope=scope,
            derived_cache=_vault(data, records_vault) / "wrapped" / "derived-cache.json")
    except Exception:
        return None


def _spoolman_lifetime(data):
    """The all-time Spoolman block (never per-year), fail-soft.

    One short, bounded attempt, remembered for a minute either way: an
    unreachable Spoolman costs the first page load two seconds at most,
    and never fails the page.
    """
    base = str(((data or {}).get("services") or {}).get("spoolman_url") or "").strip()

    def build():
        try:
            from ..core import spoolman_client
            spools = spoolman_client.list_spools(
                base_url=base or None, timeout=SPOOLMAN_TIMEOUT_S, allow_archived=True)
        except Exception:
            spools = None
        return wrapped_joins.spoolman_lifetime(spools)

    return _cached(("spoolman", base), build, ttl=SPOOLMAN_TTL_S, serialize=False)


def _orders_path(data):
    from pathlib import Path
    home = ((data or {}).get("paths") or {}).get("state_home") or ""
    return Path(str(home)) / "restock_orders.json" if home else None


def load_restock_orders(data):
    """Local ordered/pinned rows. Print Handy never writes them to Spoolman."""
    import json
    path = _orders_path(data)
    if path is None or not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    orders = payload.get("orders") if isinstance(payload, dict) else None
    return [row for row in orders or [] if isinstance(row, dict)]


def save_restock_order(data, order):
    """Insert or replace one material/color order and return the list."""
    import json
    from ..core.filament_forecast import group_key
    path = _orders_path(data)
    if path is None:
        return []
    key = group_key(order.get("material"), order.get("color"))
    orders = [row for row in load_restock_orders(data)
              if group_key(row.get("material"), row.get("color")) != key]
    orders.append(order)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"orders": orders}, indent=1) + "\n", encoding="utf-8")
    return orders


def _forecast_block(data, records):
    """The running-low and restock numbers the Data page and /api/data share."""
    from datetime import datetime, timezone
    from ..core import filament_forecast
    from ..core.cost import WorkspaceCost
    empty = {"state": "off", "rows": [], "restock": {"rows": [], "total": None,
             "total_label": "partial", "days_on_hand": 30}}
    base = str(((data or {}).get("services") or {}).get("spoolman_url") or "").strip()
    if not base:
        return empty
    try:
        from ..core import spoolman_client
        spools = spoolman_client.list_spools(
            base_url=base, timeout=SPOOLMAN_TIMEOUT_S, allow_archived=True)
    except Exception as exc:  # an unreachable Spoolman is a state, never a broken page
        logger.warning("filament forecast skipped, Spoolman unreachable: %s", exc)
        off = dict(empty)
        off["state"] = "unreachable"
        return off
    if not isinstance(spools, list):
        off = dict(empty)
        off["state"] = "unreachable"
        return off
    spool_cfg = (data or {}).get("spool") or {}
    try:
        low_days = int(spool_cfg.get("low_days") or filament_forecast.LOW_DAYS_DEFAULT)
    except (TypeError, ValueError):
        low_days = filament_forecast.LOW_DAYS_DEFAULT
    try:
        days_on_hand = int(spool_cfg.get("days_on_hand") or filament_forecast.DAYS_ON_HAND_DEFAULT)
    except (TypeError, ValueError):
        days_on_hand = filament_forecast.DAYS_ON_HAND_DEFAULT
    now = datetime.now(timezone.utc)
    rows = filament_forecast.forecast(records, spools, now=now, low_days=low_days)
    restock = filament_forecast.restock(
        rows, now=now, days_on_hand=days_on_hand,
        workspace=WorkspaceCost.from_settings(data),
        orders=load_restock_orders(data))
    public = []
    for row in rows:
        public.append({key: value for key, value in row.items() if key != "_spools"})
    return {"state": "ok", "low_days": low_days, "rows": public, "restock": restock}


def _maintenance(data, records_vault, year, tz):
    vault = _vault(data, records_vault)
    path = vault / "Maintenance" / "maintenance.jsonl"

    def build():
        try:
            return wrapped_joins.maintenance_block(vault, year=year, tz=tz)
        except Exception:
            return {"state": "absent", "sessions": 0, "by_kind": {}, "problems": 0,
                    "cold_pulls": 0, "skipped_lines": []}

    return _cached(("maintenance", str(vault), _stamp(path), year, _tz_key(tz)), build)


def _display_tz(data):
    """The configured display timezone for Wrapped bucketing (#981).

    The name comes from the settings mapping the handlers already
    carry (``discord.timezone``, the same setting
    ``runtime._config.tz()`` reads); when the mapping names none, the
    ``_config.tz()`` value itself is used. Any failure falls back to
    UTC, which is the pure functions' own default bucketing.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    name = str(((data or {}).get("discord") or {}).get("timezone") or "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            logger.debug("invalid configured display timezone; using fallback [PH_WRAPPED_TIMEZONE]: %s", exc)
            name = ""
    try:
        from ..runtime import _config
        return _config.tz()
    except Exception as exc:
        logger.debug("Could not load configured display timezone [PH_WRAPPED_TIMEZONE]: %s", exc)
        from datetime import timezone
        return timezone.utc


def _selection_for(data, records, user, printer):
    """The selection descriptor for a user / printer filter (#1647).

    ``user`` is a starter key (``"discord:123"``) or
    ``print_stats.UNATTRIBUTED``; its label comes from the starters
    the records themselves carry. Returns (descriptor, starter value
    for filter_records) — the descriptor is None when nothing is
    filtered, so unfiltered views keep today's payloads unchanged.
    """
    user_label = None
    starter = None
    if user:
        starter = str(user)
        if starter == print_stats.UNATTRIBUTED:
            user_label = print_stats.UNATTRIBUTED
        else:
            known = next((row for row in print_stats.starter_options(records)
                          if row["key"] == starter), None)
            user_label = known["label"] if known else starter.split(":", 1)[-1]
    descriptor = print_stats.selection_descriptor(user_label=user_label,
                                                  printer=printer or None)
    return descriptor, starter


def _summary(data, year, records_vault, kind, *, user=None, printer=None):
    """One year's computed view, built once per fingerprint.

    ``kind`` is ``"stats"`` (the Data tab's aggregate; ``year`` may be
    None for all time) or ``"wrapped"`` (the Wrapped payload for a whole
    number ``year``). Returns a dict with the records, the skipped
    record names, the events and the timezone beside the result, so no
    caller loads anything a second time.

    ``user`` / ``printer`` (#1647) filter the view to one starter
    and/or one printer through print_stats.filter_records — the same
    filtering the chat /print-stats answers use, so the surfaces
    cannot drift. The result then carries the ``selection``
    descriptor, the raw ``filters`` and the ``filter_options`` (every
    starter and printer in the full history) beside the result.
    """
    vault = _vault(data, records_vault)
    tz = _display_tz(data)
    year = int(year) if year is not None else None
    user = str(user) if user else None
    printer = str(printer) if printer else None
    key = ("summary", kind, str(vault), _records_fingerprint(vault),
           _stamp(print_stats.watchdog_events_path(vault)), year, _tz_key(tz),
           _sources(data), user, printer)

    def build():
        records, skipped = _load(data, records_vault)
        events, skipped_events = _load_events(data, records_vault)
        descriptor, starter = _selection_for(data, records, user, printer)
        filter_options = {
            "starters": print_stats.starter_options(records),
            "printers": print_stats.printer_options(records),
            "unattributed_prints": sum(
                1 for row in records if print_stats.starter_key(row) is None),
        }
        if descriptor is not None:
            records = print_stats.filter_records(records, starter=starter,
                                                 printer=printer)
            if events is not None:
                events = print_stats.filter_events_for_records(events, records)
        enrichments = _load_enrichments(data, records, year, tz, records_vault)
        result = {"records": records, "skipped": skipped, "events": events,
                  "skipped_events": skipped_events, "tz": tz,
                  "selection": descriptor,
                  "filters": {"user": user, "printer": printer},
                  "filter_options": filter_options}
        if kind == "wrapped":
            result["wrapped"] = print_stats.build_wrapped(
                records, year, tz=tz, events=events, enrichments=enrichments,
                selection=descriptor)
        else:
            result["stats"] = print_stats.aggregate(
                records, year=year, tz=tz, events=events, enrichments=enrichments)
        return result

    return _cached(key, build)


def _clips(data, year, records_vault, records, tz):
    """The year's timelapse clips joined to print numbers, remembered briefly."""
    vault = _vault(data, records_vault)
    archive_dir, _receipts = _sources(data)
    cache_dir = ((data or {}).get("paths") or {}).get("cache")
    archive_clips = ((data or {}).get("timelapse") or {}).get("archive_dir")
    key = ("clips", str(vault), _records_fingerprint(vault), int(year), _tz_key(tz),
           str(cache_dir), str(archive_clips))

    def build():
        try:
            return video_module.default_clip_finder_detailed(
                data, int(year), records=records, tz=tz)
        except Exception:
            return []

    return _cached(key, build)


def data_view(data, year=None, *, records_vault=None, user=None, printer=None):
    """(code, body) for GET /api/data.

    ``user`` (a starter key, or ``unattributed``) and ``printer``
    filter the view to one starter and/or one printer (#1647); the
    payload then carries the ``selection`` it covers and the
    ``filter_options`` the page's filter form renders.
    """
    if not data_enabled(data):
        return 403, {"ok": False, "reason": DATA_OFF_REASON}
    try:
        year_value = int(year) if year is not None else None
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "year must be a whole number. Nothing shown."}
    summary = _summary(data, year_value, records_vault, "stats",
                       user=user, printer=printer)
    forecast = _forecast_block(data, summary["records"])
    return 200, {"ok": True, **summary["stats"], "skipped_records": summary["skipped"],
                 "skipped_event_lines": summary["skipped_events"],
                 "selection": summary["selection"], "filters": summary["filters"],
                 "filter_options": summary["filter_options"],
                 "maintenance": _maintenance(data, records_vault, year_value, summary["tz"]),
                 "spoolman_lifetime": _spoolman_lifetime(data),
                 "filament_forecast": forecast}


def wrapped_view(data, year=None, *, records_vault=None, now=None,
                 user=None, printer=None):
    """(code, body) for GET /api/wrapped.

    The default year is the latest one that has opened. A year that has
    not opened yet answers ``{"ok": true, "sealed": true, "year": ...}``
    and nothing else: no numbers to peek at.

    ``user`` (a starter key, or ``unattributed``) and ``printer``
    filter the recap to one starter and/or one printer (#1647); the
    payload then carries the ``selection`` it covers. The compiled
    video and pasta reel always compile the whole year, so a filtered
    view does not offer them.
    """
    if not wrapped_enabled(data):
        return 403, {"ok": False, "reason": WRAPPED_OFF_REASON}
    records, skipped = _load(data, records_vault)
    tz = _display_tz(data)
    years = [y for y in print_stats.years_available(records, tz)
             if wrapped_revealed(data, y, now)]
    if year is None:
        year = years[-1] if years else _today(data, now).year
    try:
        year = int(year)
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "year must be a whole number. Nothing shown."}
    if not wrapped_revealed(data, year, now):
        return 200, {"ok": True, "sealed": True, "year": year,
                     "opens_on": reveal_text(year), "years_available": years}
    summary = _summary(data, year, records_vault, "wrapped",
                       user=user, printer=printer)
    payload = dict(summary["wrapped"])
    payload["years_available"] = [y for y in payload.get("years_available") or years
                                  if wrapped_revealed(data, y, now)] or [year]
    if summary["selection"] is not None:
        payload["years_available"] = sorted(
            set(payload["years_available"]) | set(years) | {year})
    payload["filters"] = summary["filters"]
    payload["filter_options"] = summary["filter_options"]
    # #981: clip counts are a finder result, not a record fact, so they
    # live here at the Web UI layer (where the finder runs) under their
    # own name, not inside the record aggregate. V2: the detailed
    # finder also joins clips to print numbers by delivery name.
    detailed = _clips(data, year, records_vault, records, tz)
    revealed = reel_revealed(data, year)
    clips_by_print = [{"print_number": entry["print_number"],
                       "name": Path(entry["path"]).name}
                      for entry in detailed if entry.get("print_number")]
    first_clip_name = {}
    for clip in clips_by_print:
        first_clip_name.setdefault(clip["print_number"], clip["name"])
    longest = (payload.get("highlights") or {}).get("longest_print") or {}
    longest_clip = first_clip_name.get(longest.get("print_number"))
    # #981 sharing: the share panel lists past exports from the local
    # registry beside the wrapped outputs; a corrupt registry fails
    # soft into a named note here, never a broken page.
    share_entries, share_note = share_export.load_exports(
        _vault(data, records_vault) / "wrapped")
    body = {"ok": True, **payload, "skipped_records": summary["skipped"],
            "share_exports": share_entries,
            "share_preview": share_export.preview(payload),
            "share_registry_note": share_note,
            "skipped_event_lines": summary["skipped_events"],
            "timelapse_clips_found": len(detailed),
            "timelapse_clips_by_print": clips_by_print,
            "longest_print_clip": longest_clip,
            "maintenance": _maintenance(data, records_vault, year, tz),
            "video_available": wrapped_video_path(data, year,
                                                  records_vault=records_vault) is not None,
            "video_job": video_module.JOBS.status(year),
            "ai_video_enabled": ai_video_enabled(data),
            "reel_revealed": revealed,
            "reel_clips": len(pasta_reel.reel_entries(
                detailed, payload, summary["records"], events=summary["events"]))
            if revealed else 0,
            "reel_available": wrapped_reel_path(
                data, year, records_vault=records_vault) is not None,
            "reel_job": pasta_reel.REEL_JOBS.status(year)}
    if summary["selection"] is not None:
        # The compiled video and reel are whole-year artifacts (#1647):
        # a filtered view neither offers nor embeds them, so a subset
        # is never presented with the full year's footage.
        body["video_available"] = False
        body["reel_available"] = False
        body["reel_revealed"] = False
        body["reel_clips"] = 0
        body["timelapse_clips_found"] = 0
        body["timelapse_clips_by_print"] = []
        body["longest_print_clip"] = None
    return 200, body


def reel_revealed(data, year, now=None):
    """Whether ``year``'s pasta reel may be built and shown: the same reveal
    as the rest of Wrapped. The reel's page section, its build route and its
    file route all ask here."""
    return wrapped_revealed(data, year, now)


def _outputs(data, records_vault, out_dir=None):
    """The wrapped outputs folder every Wrapped file lives in."""
    return Path(out_dir) if out_dir is not None else _vault(data, records_vault) / "wrapped"


def _output_file(data, year, name, records_vault, out_dir):
    """``name.format(year=...)`` inside the outputs for a whole-number year, or None."""
    if not wrapped_enabled(data):
        return None
    try:
        year = int(year)
    except (TypeError, ValueError):
        return None
    candidate = _outputs(data, records_vault, out_dir) / name.format(year=year)
    return candidate if candidate.is_file() else None


def wrapped_video_path(data, year, *, records_vault=None, out_dir=None):
    """The compiled video file for ``year``, or None.

    The only file the video route may serve: exactly
    ``wrapped-<year>.mp4`` inside the wrapped outputs folder, for a
    whole-number year, and only while Wrapped is enabled. The name
    is constructed here from the integer year, never taken from a
    request, so path traversal has no input to work with.
    """
    return _output_file(data, year, "wrapped-{year}.mp4", records_vault, out_dir)


def wrapped_reel_path(data, year, *, records_vault=None, out_dir=None):
    """The compiled pasta reel for ``year``, or None.

    The same construction as :func:`wrapped_video_path` for
    ``pasta-reel-<year>.mp4``, and only while the reel is revealed.
    """
    try:
        if not reel_revealed(data, int(year)):
            return None
    except (TypeError, ValueError):
        return None
    return _output_file(data, year, "pasta-reel-{year}.mp4", records_vault, out_dir)


def parse_byte_range(header, size):
    """The (start, end) bytes a ``Range`` header asks of a ``size``-byte file.

    Inclusive offsets for a single satisfiable ``bytes=`` range; None when
    there is no usable header (serve the whole file); the string
    ``"unsatisfiable"`` when the range lies outside the file (answer 416).
    Only one range is honored: a multi-range request is served whole.
    """
    if not header or not str(header).strip().lower().startswith("bytes="):
        return None
    spec = str(header).strip()[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    first, _, last = spec.partition("-")
    first, last = first.strip(), last.strip()
    try:
        if not first:  # a suffix: the last N bytes
            count = int(last)
            if count <= 0:
                return "unsatisfiable"
            return (max(0, size - count), size - 1) if size else "unsatisfiable"
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError:
        return None
    if start < 0 or start >= size or end < start:
        return "unsatisfiable"
    return (start, min(end, size - 1))


def _current_year(tz=None):
    from datetime import datetime, timezone
    return datetime.now(tz or timezone.utc).year


def make_video(data, year, *, records_vault=None, out_dir=None, export_silent=False,
               wait=False, jobs=None, now=None, **video_kwargs):
    """(code, body) for POST /wrapped/video: start the compile, or join it.

    The compile is one background job per year (see
    :class:`wrapped_video.VideoJobs`): this returns at once with 202 and
    the job's status, and a request for a year already being compiled
    joins that job (``"joined": true``) instead of starting another.
    ``wait`` blocks until the job ends and answers in the old
    synchronous shape (200 with the paths, or 502 with the reason).
    """
    if not wrapped_enabled(data):
        return 403, {"ok": False, "reason": WRAPPED_OFF_REASON}
    if not ai_video_enabled(data):
        return 403, {"ok": False, "reason": VIDEO_OFF_REASON}
    try:
        year = int(year)
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "year must be a whole number. Nothing was compiled."}
    if not wrapped_revealed(data, year, now):
        return 403, {"ok": False, "reason": _sealed_reason(year, "Nothing was compiled.")}
    target_dir = _outputs(data, records_vault, out_dir)

    def work(progress):
        wrapped, records = _wrapped_for_video(data, year, records_vault)
        kwargs = dict(video_kwargs)
        kwargs.setdefault("records", records)
        kwargs.setdefault("tz", _display_tz(data))
        return video_module.build_wrapped_video(
            year, wrapped, target_dir, data=data, export_silent=export_silent,
            progress=progress, **kwargs)

    return _start_job(jobs or video_module.JOBS, year, work, wait)


def make_reel(data, year, *, records_vault=None, out_dir=None, export_silent=False,
              wait=False, jobs=None, **reel_kwargs):
    """(code, body) for POST /wrapped/reel: start the pasta reel, or join it.

    The same gates, job runner and answers as :func:`make_video`, plus
    the reveal (:func:`reel_revealed`, 403) and a year with no failure
    on camera, which answers 409 with :data:`pasta_reel.EMPTY_REASON`
    and starts nothing.
    """
    if not wrapped_enabled(data):
        return 403, {"ok": False, "reason": WRAPPED_OFF_REASON}
    if not ai_video_enabled(data):
        return 403, {"ok": False, "reason": VIDEO_OFF_REASON}
    try:
        year = int(year)
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "year must be a whole number. Nothing was compiled."}
    if not reel_revealed(data, year):
        return 403, {"ok": False, "reason": REEL_HIDDEN_REASON}
    wrapped, records, events, tz = _reel_inputs(data, year, records_vault)
    kwargs = dict(reel_kwargs)
    finder = kwargs.pop("find_clips", None)
    try:
        clips = (finder(year) if finder is not None
                 else _clips(data, year, records_vault, records, tz)) or []
    except Exception as exc:
        logger.warning("pasta reel clip search failed; treating the year as clip-free [PH_WRAPPED_REEL]: %s", exc)
        clips = []
    if not pasta_reel.reel_entries(clips, wrapped, records, events=events):
        return 409, {"ok": False, "reason": pasta_reel.EMPTY_REASON}
    target_dir = _outputs(data, records_vault, out_dir)

    def work(progress):
        return pasta_reel.build_pasta_reel(
            year, wrapped, target_dir, data=data, export_silent=export_silent,
            records=records, events=events, tz=tz, find_clips=lambda y: clips,
            progress=progress, **kwargs)

    return _start_job(jobs or pasta_reel.REEL_JOBS, year, work, wait)


def _reel_inputs(data, year, records_vault):
    summary = _summary(data, year, records_vault, "wrapped")
    return summary["wrapped"], summary["records"], summary["events"], summary["tz"]


def _start_job(jobs, year, work, wait):
    """(code, body) for a compile job: 202 started or joined; with ``wait``,
    200 with the paths or 502 with the reason."""
    status, joined = jobs.start(year, work, wait=wait)
    if wait and status["state"] == "failed":
        return 502, {"ok": False, "reason": status["reason"] or "the video compile failed",
                     "script_path": status["script_path"], "notes": status["notes"]}
    if wait and status["state"] == "done":
        return 200, {"ok": True, "year": year, "path": status["path"],
                     "script_path": status["script_path"], "notes": status["notes"]}
    return 202, {"ok": True, "year": year, "joined": joined, "job": status}


def _wrapped_for_video(data, year, records_vault):
    summary = _summary(data, year, records_vault, "wrapped")
    return summary["wrapped"], summary["records"]


def video_status(data, year, *, records_vault=None, jobs=None, now=None):
    """(code, body) for GET /api/wrapped/video-status?year=: the page's poll."""
    if not wrapped_enabled(data):
        return 403, {"ok": False, "reason": WRAPPED_OFF_REASON}
    try:
        year = int(year)
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "year must be a whole number. Nothing shown."}
    if not wrapped_revealed(data, year, now):
        # Sealed like every other Wrapped surface: no compile state or video
        # availability for a year that has not opened (#1678).
        return 403, {"ok": False, "reason": _sealed_reason(year)}
    status = (jobs or video_module.JOBS).status(year)
    return 200, {"ok": True, **status,
                 "available": wrapped_video_path(
                     data, year, records_vault=records_vault) is not None}


def reel_status(data, year, *, records_vault=None, jobs=None):
    """(code, body) for GET /api/wrapped/reel-status?year=: the reel's poll."""
    if not wrapped_enabled(data):
        return 403, {"ok": False, "reason": WRAPPED_OFF_REASON}
    try:
        year = int(year)
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "year must be a whole number. Nothing shown."}
    if not reel_revealed(data, year):
        return 403, {"ok": False, "reason": REEL_HIDDEN_REASON}
    status = (jobs or pasta_reel.REEL_JOBS).status(year)
    return 200, {"ok": True, **status,
                 "available": wrapped_reel_path(
                     data, year, records_vault=records_vault) is not None}


def export_share(data, year, visibility="link-only", *, records_vault=None, out_dir=None,
                 destination_note="", passphrase=None, include_titles=False,
                 include_printers=False, include_video=False, now=None,
                 user=None, printer=None):
    """(code, body) for POST /wrapped/share: one explicit export.

    Behind the same ``wrapped_enabled`` gate as every other Wrapped
    surface. The bundle is written locally under the wrapped outputs
    (``<vault>/wrapped/exports/``); nothing is uploaded anywhere.
    Private exports refuse by name inside share_export until an
    established AES-GCM library is a dependency.

    ``user`` / ``printer`` (#1647) export the filtered Wrapped the
    page is showing: the bundle carries the selection label, under
    the same redaction rules as every other name.
    """
    if not wrapped_enabled(data):
        return 403, {"ok": False, "reason": WRAPPED_OFF_REASON}
    try:
        year = int(year)
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "year must be a whole number. Nothing was exported."}
    if not wrapped_revealed(data, year, now):
        return 403, {"ok": False, "reason": _sealed_reason(year, "Nothing was exported.")}
    wrapped = _summary(data, year, records_vault, "wrapped",
                       user=user, printer=printer)["wrapped"]
    target_dir = Path(out_dir) if out_dir is not None else _vault(data, records_vault) / "wrapped"
    result = share_export.export_bundle(
        wrapped, target_dir, visibility=str(visibility or "link-only"),
        destination_note=destination_note, passphrase=passphrase,
        include_titles=include_titles, include_printers=include_printers,
        include_video=include_video)
    if not result.get("ok"):
        return 400, {"ok": False, "reason": result.get("reason") or "the export failed"}
    return 200, {"ok": True, **result}


# ------------------------------------------------------------------ pages

def _esc(value):
    return html.escape(str(value), quote=True)


def _page(data, title, body, *, path, theme=shell.DEFAULT_THEME):
    return shell.page(title, body, path=path, theme=theme, nav=nav_for(data))


def _breakdown_table(title, table):
    if not table:
        return f"<h2>{_esc(title)}</h2><p>(nothing recorded)</p>"
    rows = [
        ((_esc(label), 'class="wrap-anywhere"'), str(row["count"]),
         _esc(data_page.weight(row["filament_used_g"])),
         _esc(data_page.duration(row["print_duration_seconds"])))
        for label, row in table.items()
    ]
    return f"<h2>{_esc(title)}</h2>" + shell.render_table(
        (title, "prints", "filament", "time"), rows)


def _undated_text(count):
    return (f"{print_stats.plural(count, 'print')} without a date "
            f"{'was' if count == 1 else 'were'} left out of this year.")


def _rate(rate):
    return "unknown" if rate is None else f"{round(rate * 100):g}%"


def _bar_chart(title, items):
    """One server-rendered inline SVG horizontal bar chart.

    ``items`` is a list of (label, value) pairs read from the same
    aggregate payload the tables render — there is no second counting
    path. Every bar carries its label and value as SVG text, and the
    figure carries an aria label, so the chart stays readable as text
    without SVG (the tables on this page carry the same numbers).
    """
    items = [(str(label), float(value)) for label, value in items]
    peak = max((value for _label, value in items), default=0.0) or 1.0
    width, row_h, label_w, value_w = 560, 22, 150, 70
    height = max(len(items), 1) * row_h + 4
    summary = ", ".join(f"{label}: {value:g}" for label, value in items) or "nothing recorded"
    rows = []
    for index, (label, value) in enumerate(items):
        y = index * row_h + 4
        bar_w = (width - label_w - value_w) * (value / peak)
        rows.append(
            f'<text x="0" y="{y + 13}">{_esc(label)}</text>'
            f'<rect x="{label_w}" y="{y}" width="{bar_w:.1f}" height="16" fill="#7a9e7e"></rect>'
            f'<text x="{label_w + bar_w + 6:.1f}" y="{y + 13}">{value:g}</text>')
    return (f'<figure><figcaption>{_esc(title)}</figcaption>'
            f'<svg role="img" aria-label="{_esc(title)}: {_esc(summary)}" '
            f'width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
            f'{"".join(rows)}</svg></figure>')


def _selection_text(entry):
    """A per-print filament selection as one line of text."""
    selection = entry.get("filament_selection")
    if isinstance(selection, dict):
        bits = [f"slot {selection['slot']}"] if selection.get("slot") else []
        for key in ("color", "material"):
            if selection.get(key):
                bits.append(str(selection[key]))
        if selection.get("spoolman_id"):
            bits.append(f"spool {selection['spoolman_id']}")
        return ", ".join(bits) or "recorded"
    if isinstance(selection, list):
        return "; ".join(str(item) for item in selection)
    return "recorded"


def _money(costs, value):
    return f"{_esc(costs.get('currency_code') or '')} {float(value or 0):.2f}"


def _backfill_line(backfill):
    backfill = backfill or {}
    if not backfill.get("estimated_count"):
        return ""
    return (f'<p class="note">Estimated, not recorded: about '
            f'{_esc(backfill["currency_code"])} {backfill["out_of_pocket_estimate"]:.2f} out of pocket '
            f'for {backfill["estimated_count"]} older print(s) with no recorded cost, priced from '
            "their recorded grams and hours at today's prices. Not included in the totals.</p>")


def _cost_section(costs, backfill=None):
    """The Data tab's recorded print costs (#1625, #1632 review), from frozen records only."""
    costs = costs or {}
    if not costs.get("has_priced"):
        return ("<h2>Print costs</h2><p>" + _esc(costs.get("note") or
                "No priced jobs in this period: no completed print has a recorded cost yet.")
                + " Costs are recorded when a print finishes; open the "
                '<a href="/cost">Print cost</a> page to price a file now.</p>' + _backfill_line(backfill))
    rows = [
        ("Out of pocket", _money(costs, costs["out_of_pocket_total"])),
        ("Full cost (labor and machine wear)", _money(costs, costs["total_spend"])),
        ("Cost per gram", _money(costs, costs["cost_per_gram"]) if costs.get("cost_per_gram") else "unknown"),
        ("Cost per print hour", _money(costs, costs["cost_per_print_hour"])
         if costs.get("cost_per_print_hour") else "unknown"),
        ("Failed and cancelled prints", f"{costs['failed_count']}, "
         + _money(costs, costs["failure_total"])),
    ]
    priciest = costs.get("most_expensive") or {}
    if priciest:
        rows.append(("Most expensive print", f"{_esc(priciest['title'])}, "
                     + _money(costs, priciest["out_of_pocket"])))
    kv_html = shell.render_kv_table(rows)
    tables = ""
    for title, table in (("By printer", costs.get("out_of_pocket_by_printer") or {}),
                         ("By material", costs.get("by_material") or {}),
                         ("By color", costs.get("by_color") or {})):
        if table:
            item_rows = [(_esc(k), _money(costs, v))
                         for k, v in sorted(table.items(), key=lambda kv: -kv[1])]
            tables += f"<h3>{_esc(title)}</h3>" + shell.render_table(
                (title.removeprefix("By "), "out of pocket"), item_rows, scroll=False)
    note = f'<p class="note">{_esc(costs["note"])}</p>' if costs.get("note") else ""
    others = costs.get("other_currencies") or {}
    if others:
        note += ('<p class="note">Not included (another currency): '
                 + _esc(", ".join(f"{n} in {code}" for code, n in others.items())) + ".</p>")
    return (f"<h2>Print costs</h2>{kv_html}{tables}{note}"
            "<p>Frozen when each print finished: later price edits never change these.</p>"
            + _backfill_line(backfill))


def _filter_form(path, payload, *, year=None, period=False):
    """The period / starter / printer bar for the Data and Wrapped pages.

    Changing a select applies immediately and the GET form is the URL,
    so the address shows the same filter the numbers use. Without
    JavaScript the Apply button inside ``<noscript>`` submits the same
    form. ``period`` adds the year links (the Data page's one period
    control); Wrapped keeps its own year picker and passes false.
    """
    options = payload.get("filter_options") or {}
    filters = payload.get("filters") or {}
    starters = options.get("starters") or []
    printers = options.get("printers") or []
    user = filters.get("user") or ""
    printer = filters.get("printer") or ""
    period_nav = ""
    if period:
        period_nav = data_page.year_switcher(
            payload, path=path,
            extra={"user": user, "printer": printer})
    has_selects = bool(starters or printers or options.get("unattributed_prints"))
    if not has_selects and not period_nav:
        return ""
    selects = ""
    if has_selects:
        user_options = ['<option value="">Everyone</option>']
        for row in starters:
            selected = ' selected' if user == row["key"] else ""
            user_options.append(
                f'<option value="{_esc(row["key"])}"{selected}>{_esc(row["label"])} '
                f'({row["prints"]})</option>')
        if options.get("unattributed_prints"):
            selected = ' selected' if user == print_stats.UNATTRIBUTED else ""
            user_options.append(
                f'<option value="unattributed"{selected}>Unattributed '
                f'({options["unattributed_prints"]})</option>')
        printer_options = ['<option value="">All printers</option>']
        for row in printers:
            selected = ' selected' if printer == row["name"] else ""
            printer_options.append(
                f'<option value="{_esc(row["name"])}"{selected}>{_esc(row["name"])} '
                f'({row["prints"]})</option>')
        year_input = (f'<input type="hidden" name="year" value="{int(year)}">'
                      if year is not None else "")
        selects = (f'<form method="get" action="{_esc(path)}" '
                   f'onchange="this.requestSubmit()">{year_input}'
                   f'<label>Started by <select name="user">{"".join(user_options)}</select></label> '
                   f'<label>Printer <select name="printer">{"".join(printer_options)}</select></label> '
                   '<noscript><button type="submit">Apply</button></noscript></form>')
    return f'<div class="data-filter-bar">{period_nav}{selects}</div>'


def _selection_banner(payload):
    """The line naming a filtered view's coverage (#1647), or ""."""
    selection = payload.get("selection")
    if not selection:
        return ""
    return (f'<p class="note">Showing only {_esc(selection["label"])}: every '
            "number on this page covers these prints. "
            "Clear the filter for the whole history.</p>")


def render_data_page(data, payload, *, theme=shell.DEFAULT_THEME, form_token=""):
    """GET /data as HTML, from a :func:`data_view` success payload.

    The everyday sections come first (:mod:`.data_page`); the full
    statistics follow, folded into an "All the numbers" expander, for
    anyone who wants every breakdown.
    """
    stats = payload
    lead = []
    banner = _selection_banner(payload)
    if banner:
        lead.append(banner)
    form = _filter_form("/data", payload, year=stats.get("year"), period=True)
    if form:
        lead.append(form)
    lead.append(data_page.render_sections(stats))
    lead.append(data_page.running_low(stats, form_token=form_token))
    if stats.get("year") is not None and stats.get("undated_prints"):
        lead.append(f'<p class="note">{_undated_text(stats["undated_prints"])}</p>')
    parts = []
    if not stats.get("total_prints"):
        body = "".join(lead) + _skipped_note(payload)
        return _data_shell(data, body, theme)
    headline_bits = [
        f"Finished {stats['completed']}", f"failed {stats['failed']}",
        f"stopped {stats['canceled']}", f"printing now {stats['in_progress']}"]
    if stats.get("unknown_outcome"):
        # #1758: prints whose record proves only that they ended are a
        # shown part of the total, never a hidden remainder.
        headline_bits.append(f"outcome not recorded {stats['unknown_outcome']}")
    parts.append(
        f"<p>{' · '.join(headline_bits)}. "
        f"{_esc(stats.get('success_rate_note') or '')}</p>")
    if stats.get("totals_caveat"):
        parts.append(
            f"<p>{_esc(stats['totals_caveat'])} Hours cover "
            f"{stats.get('duration_records', 0)} prints; filament covers "
            f"{stats.get('filament_records', 0)} prints.</p>")
    if stats.get("derived_filament_records"):
        parts.append(
            f"<p>DERIVED filament: {stats['derived_filament_g']:g} g recovered "
            f"from filament length for {stats['derived_filament_records']} "
            "prints that recorded millimeters but no grams. Derived grams "
            "are not included in the filament total above.</p>")
    if stats.get("longest_print"):
        longest = stats["longest_print"]
        parts.append(f"<p>Longest print: {_esc(longest.get('title') or 'untitled')} "
                     f"({(longest.get('seconds') or 0) / 3600:.2f} h). "
                     f"Average print: "
                     f"{(stats['average_print_seconds'] or 0) / 60:.0f} min.</p>")
    parts.append(_cost_section(stats.get("costs"), stats.get("cost_backfill")))
    failures = stats["failures"]
    stop = ", ".join(f"{_esc(k)}: {v}" for k, v in failures["stop_reasons"].items()) or "none recorded"
    parts.append(f"<h2>Failures and risk flags</h2><p>Failed: {failures['failed']}. "
                 f"Risk-flagged prints: {failures['risk_flagged']}. "
                 f"Stop reasons: {stop}.</p>")
    outcomes = stats["outcomes"]
    if outcomes.get("pasta_state") == "recorded":
        pasta_text = (
            f"Pasta: {outcomes['pasta']} prints ({outcomes['pasta_events']} "
            "spaghetti events). Pasta counts from when watchdog event "
            f"recording began ({_esc(outcomes.get('pasta_recording_started_at') or 'unknown')}); "
            "events from before recording began were never recorded and "
            "cannot be counted. ")
        worst_spaghetti = stats.get("worst_spaghetti")
        if worst_spaghetti:
            worst_name = print_stats.display_title(
                worst_spaghetti.get("title"), worst_spaghetti.get("job_key")) or "one print"
            pasta_text += (
                f"Worst spaghetti: {_esc(worst_name)} — streak "
                f"{worst_spaghetti['streak']}, {worst_spaghetti['events']} events. ")
    else:
        pasta_text = (
            "Pasta: not recorded yet — the camera watchdog's detections are not "
            "persisted, so no pasta count exists until event recording begins. ")
    parts.append(
        "<h2>Outcomes</h2><p>"
        f"Failed: {outcomes['failed']}. "
        f"Stopped: {outcomes['stopped']}. "
        + pasta_text +
        "These three numbers are always shown separately, never merged. "
        f"{_esc(outcomes['stopped_note'])}</p>")
    if stats.get("per_color_state") == "recorded":
        color_rows = [
            (_esc(color), f"{grams:g} g")
            for color, grams in stats["per_color_grams"].items()
        ]
        parts.append(
            "<h2>Filament per color (per-tool split)</h2>"
            "<p>Per-color grams from each print's per-tool filament split "
            "(recorded at slice time, or recovered from the archived job's "
            "G-code header). Shown only where that data exists.</p>"
            + shell.render_table(("color", "filament"), color_rows))
    enrich = stats.get("enrichments") or {}
    if enrich:
        almost = enrich.get("almost_made") or {}
        selection_rows = [
            (_esc(number), _esc(_selection_text(entry)))
            for number, entry in sorted((enrich.get("per_print") or {}).items())
            if entry.get("filament_selection")
        ]
        parts.append(
            f"<h2>Intake joins</h2><p>Support waivers: "
            f"{enrich.get('support_waivers', 0)} (receipts that waived a "
            "support check and went on to print). Prints you almost made: "
            f"{almost.get('count', 0)}"
            + (f" — {_esc(', '.join(almost.get('titles') or []))}"
               if almost.get("titles") else "")
            + ". Receipts carry no creation date, so the almost-made list "
            "is not split by year.</p>"
            + (shell.render_table(("print", "filament selection"), selection_rows)
               if selection_rows else ""))
    maintenance = payload.get("maintenance")
    if maintenance and maintenance.get("state") == "ok":
        kinds = ", ".join(f"{_esc(k)}: {v}" for k, v in
                          sorted((maintenance.get("by_kind") or {}).items()))
        parts.append(
            f"<h2>Maintenance</h2><p>Sessions: {maintenance['sessions']}"
            + (f" ({kinds})" if kinds else "")
            + f". Problems: {maintenance['problems']}. Cold pulls: "
            f"{maintenance['cold_pulls']}.</p>")
    lifetime = payload.get("spoolman_lifetime")
    if lifetime:
        if lifetime.get("state") == "ok":
            spool_rows = [
                ((_esc(row["label"]), 'class="wrap-anywhere"'), f"{row['used_g']:g} g",
                 "archived" if row["archived"] else "active")
                for row in lifetime["spools"] if row.get("used_g") is not None
            ]
            parts.append(
                "<h2>Spoolman lifetime (all-time)</h2><p>All-time per-spool "
                "usage (initial minus remaining, archived spools included) "
                "— not a per-year number.</p>"
                + (shell.render_table(("spool", "used", "state"), spool_rows)
                   if spool_rows else "<p>(no spool has both weights recorded)</p>"))
        else:
            parts.append(
                "<h2>Spoolman lifetime (all-time)</h2><p>Spoolman lifetime: "
                "unavailable — Spoolman did not answer, so no lifetime "
                "numbers are shown.</p>")
    repeats = stats["repeats"]
    repeat_rows = [
        ((_esc(entry["title"]), 'class="wrap-anywhere"'), str(entry["count"]),
         f"{entry['total_hours']:g} h", f"{entry['total_filament_g']:g} g")
        for entry in repeats["most_reprinted"]
    ]
    parts.append(
        f"<h2>Repeats</h2><p>Distinct prints: {repeats['distinct_prints']}. "
        f"Reprints (prints beyond the first of the same print): {repeats['reprint_count']}. "
        "A print counts as the same print only when both its title and its "
        "G-code file name match exactly.</p>"
        + (shell.render_table(("print", "times printed", "time", "filament"), repeat_rows)
           if repeat_rows else "<p>(no print was repeated)</p>"))
    hour_rows = [(f"{_esc(hour)}:00", str(count)) for hour, count in stats["by_hour"].items()]
    weekday = ", ".join(f"{_esc(day)}: {count}"
                        for day, count in stats["by_weekday"].items()) or "none recorded"
    parts.append(
        f"<h2>Time of prints</h2><p>By weekday: {weekday}. "
        "Hours and weekdays are in the configured display timezone.</p>"
        + (shell.render_table(("hour", "prints"), hour_rows)
           if hour_rows else "<p>(nothing recorded)</p>"))
    for title, key in (("Starter", "by_starter"),
                       ("Printer", "by_printer"), ("Printer profile", "by_printer_profile"),
                       ("Material", "by_material"), ("Color", "by_color"),
                       ("Vendor", "by_vendor"), ("Spool", "by_spool"), ("Nozzle", "by_nozzle"),
                       ("Source", "by_source")):
        parts.append(_breakdown_table(title, stats["breakdowns"][key]))
    monthly_rows = [(_esc(month), str(count)) for month, count in stats["monthly"].items()]
    parts.append(
        "<h2>Activity by month</h2>" + shell.render_table(("month", "prints"), monthly_rows)
        if monthly_rows else "<h2>Activity by month</h2><p>(nothing recorded)</p>")
    charts = ["<h2>Graphs</h2>"]
    charts.append(_bar_chart("Prints per month", list(stats["monthly"].items())))
    charts.append(_bar_chart(
        "Filament per material (g)",
        [(label, round(row["filament_used_g"], 1))
         for label, row in stats["breakdowns"]["by_material"].items()]))
    outcome_items = [
        ("Completed", stats["completed"]), ("Failed", stats["failed"]),
        ("Stopped", outcomes["stopped"]), ("In progress", stats["in_progress"]),
        ("Risk-flagged", stats["risk_flagged"])]
    if stats.get("unknown_outcome"):
        # #1758: the split sums to the total only with the unrecorded
        # outcomes shown.
        outcome_items.append(("Outcome not recorded", stats["unknown_outcome"]))
    if outcomes.get("pasta_state") == "recorded":
        outcome_items.append(("Pasta", outcomes["pasta"]))
    charts.append(_bar_chart("Outcome split", outcome_items))
    if outcomes.get("pasta_state") == "recorded":
        charts.append(f"<p>Pasta: {outcomes['pasta']} prints with recorded "
                      "spaghetti events (counted from when watchdog event "
                      "recording began).</p>")
    else:
        charts.append("<p>Pasta: not recorded yet — no pasta segment is drawn, "
                      "because no pasta count exists until watchdog event "
                      "recording begins.</p>")
    charts.append(_bar_chart(
        "Top colors", [(label, row["count"]) for label, row in
                       list(stats["breakdowns"]["by_color"].items())[:5]]))
    charts.append(_bar_chart(
        "Top materials", [(label, row["count"]) for label, row in
                          list(stats["breakdowns"]["by_material"].items())[:5]]))
    charts.append(_bar_chart(
        "Hour of day", [(f"{hour:02d}:00", stats["by_hour"].get(f"{hour:02d}", 0))
                        for hour in range(24)]))
    parts.append("".join(charts))
    for title, rows, key, unit in (("Top prints by duration", stats["top_by_duration"],
                                    "seconds", "s"),
                                   ("Top prints by filament", stats["top_by_filament"],
                                    "filament_used_g", "g")):
        items = "".join(f"<li>{_esc(row.get('title') or 'untitled')}: {row[key]:g} {unit}</li>"
                        for row in rows)
        parts.append(f"<h2>{title}</h2><ul>{items}</ul>" if items
                     else f"<h2>{title}</h2><p>(nothing recorded)</p>")
    body = ("".join(lead)
            + '<details class="dp-more" id="data-all"><summary>All the numbers</summary>'
            + "".join(parts) + "</details>" + _skipped_note(payload))
    return _data_shell(data, body, theme)


def _skipped_note(payload):
    if not payload.get("skipped_records"):
        return ""
    named = ", ".join(_esc(name) for name in payload["skipped_records"])
    return f'<p class="note">Skipped records that could not be read: {named}.</p>'


def _data_shell(data, body, theme):
    """The Data tab in the shared shell, with its own scoped styles in the head."""
    return shell.page("data", f'<div class="data-page">{body}</div>', path="/data",
                      theme=theme, nav=nav_for(data),
                      head_extra=f"<style>{data_page.CSS}</style>")


def _share_panel(year, form_token, exports, registry_note, preview=None,
                 video_available=False, selection_filters=None):
    """The share panel (#981 sharing phase): export form, deploy
    guides, and the local list of what has been shared and where."""
    preview = preview or {}
    titles = preview.get("titles") or []
    printers = preview.get("printers") or []
    filters = selection_filters or {}
    hidden = ""
    if filters.get("user"):
        hidden += f'<input type="hidden" name="user" value="{_esc(filters["user"])}">'
    if filters.get("printer"):
        hidden += f'<input type="hidden" name="printer" value="{_esc(filters["printer"])}">'
    selection_line = ""
    if preview.get("selection"):
        selection_line = (
            f"<p>This export covers only <strong>{_esc(preview['selection'])}</strong> "
            "— the filtered Wrapped this page is showing. Its name rides "
            "on the exported page and cards; the printer part of the name "
            "follows the printer-names choice below.</p>")
    parts = [
        "<h2>Share this Pasta Wrapped</h2>",
        "<p>Export this year as a self-contained static bundle — the "
        "scrolling Wrapped page and the summary card images (9:16 for "
        "stories, 1:1 for feeds, and a link preview), written "
        "locally under the wrapped outputs. Print Handy uploads nothing "
        "and asks for no tokens: hosting is your own free static-host "
        "account. Choose what goes in before you export.</p>",
        selection_line,
        f'<form method="post" action="/wrapped/share">'
        f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
        f'<input type="hidden" name="year" value="{year}">'
        f'{hidden}'
        '<input type="hidden" name="options" value="explicit">'
        '<fieldset><legend>What this export includes</legend>'
        "<p>Always: the year's numbers (prints, hours, kilograms, success "
        "rate, top color and material, busiest month), your printing "
        "personality and the commentary. Nothing else from your records, "
        "settings or files.</p>"
        "<p>Print titles and printer names are <strong>left out by "
        "default</strong>, from the page, the commentary and every card. "
        "Tick a box to put them back for this export only; the choice is "
        "recorded with the export.</p>"
        '<p><label><input type="checkbox" name="include_titles" value="1"> '
        "Print titles"
        + (f" — would show: {_esc(', '.join(titles[:8]))}"
           + (f" and {len(titles) - 8} more" if len(titles) > 8 else "")
           if titles else " — none appear this year")
        + "</label></p>"
        '<p><label><input type="checkbox" name="include_printers" value="1"> '
        "Printer names"
        + (f" — would show: {_esc(', '.join(printers[:6]))}" if printers
           else " — none appear this year")
        + "</label></p>"
        '<p><label><input type="checkbox" name="include_video" value="1"'
        + ("" if video_available else " disabled")
        + "> The compiled video"
        + ("" if video_available else " (compile it first)")
        + "</label> <strong>The video contains camera footage</strong>: "
        "frames from your printer's camera, which can show the room, the "
        "desk and anyone in view. It is left out unless you tick this, and "
        "you should watch it first. Its slides and narration may name "
        "prints and printers, so it is attached only when both boxes above "
        "are ticked too.</p>"
        "<p>Leaving titles or printer names out also drops every commentary "
        "line that mentions one.</p></fieldset>"
        '<label>Visibility <select name="visibility">'
        '<option value="link-only" selected>link-only (recommended)</option>'
        '<option value="public">public</option>'
        '<option value="private" disabled>private (not available yet)</option>'
        "</select></label> "
        '<label>Passphrase (private exports) '
        '<input type="password" name="passphrase" disabled></label> '
        '<label>Destination note '
        '<input type="text" name="destination" '
        'placeholder="e.g. my GitHub Pages repo"></label> '
        '<button type="submit">Export share bundle</button></form>',
        "<p><strong>Link-only</strong> puts "
        "the bundle under an unguessable address with a noindex tag — "
        "that is obscurity, not privacy: anyone with the link can open "
        "it. At most "
        f"{share_export.MAX_LINK_ONLY_EXPORTS} link-only exports per year are kept; "
        "older ones are removed. <strong>Public</strong> is public: the plain "
        "bundle, indexable by search engines, so leave out anything you "
        "would not put on a web page. <strong>Private</strong> exports are "
        f"not available yet: {_esc(share_export.PRIVATE_UNAVAILABLE_REASON)}</p>",
        "<h3>Put it on a free static host</h3>"
        "<p><strong>GitHub Pages:</strong> create a repository (or use "
        "an existing one), copy the bundle's files into it so "
        "<code>index.html</code> sits at the repository root (for "
        "link-only, keep the bundle's slug folder as a folder in the "
        "repo and share that folder's address), commit, then turn on "
        "Pages for that branch in the repository settings. "
        "<strong>Cloudflare Pages:</strong> create a Pages project, "
        "upload the bundle folder (or connect the GitHub repo above), "
        "and the same <code>index.html</code> works unchanged at the "
        "project root. Either way the files work exactly as exported — "
        "no build step, no server. Taking a share down is deleting "
        "those files at the host.</p>",
        "<h3>What you have shared</h3>",
    ]
    if registry_note:
        parts.append(f'<p class="note">{_esc(registry_note)}</p>')
    if exports:
        rows = "".join(
            f"<li>{_esc(entry.get('folder') or '')} — {entry.get('year', '')}, "
            f"{_esc(entry.get('visibility') or '')}"
            + (f", to {_esc(entry['destination'])}" if entry.get("destination") else "")
            + f", exported {_esc(entry.get('exported_at') or '')}, "
            f"video {'included' if entry.get('video_included') else 'not included'}"
            # An entry from before these keys existed was exported with
            # names in (the old default), so a missing key reads as included.
            + (", titles included" if entry.get("titles_included", True)
               else ", titles left out")
            + (", printer names included" if entry.get("printer_names_included", True)
               else ", printer names left out")
            + "</li>"
            for entry in exports)
        parts.append(f"<ul>{rows}</ul>")
    else:
        parts.append("<p>(nothing exported yet)</p>")
    return "".join(parts)


def _video_progress(year, job, *, kind="video", noun="video"):
    """The compile's progress block, polled until the job ends.

    ``kind`` names the job (``video`` or ``reel``): its element ids and
    its status route, ``/api/wrapped/<kind>-status``.
    """
    steps = int(job.get("steps") or 0)
    step = int(job.get("step") or 0)
    label = ("Waiting to start…" if job.get("state") == "queued" or not steps
             else f"Step {step} of {steps}")
    bar = (f'<progress id="{kind}-progress" max="{steps}" value="{step}"></progress>'
           if steps else f'<progress id="{kind}-progress"></progress>')
    return (
        f'<div id="{kind}-job" role="status">'
        f"<p>Compiling your {year} {_esc(noun)} in the background. "
        f'<span id="{kind}-job-label">{_esc(label)}</span></p>{bar}</div>'
        "<script>(function(){var year=" + str(int(year)) + ";"
        f"function poll(){{fetch('/api/wrapped/{kind}-status?year='+year,"
        "{credentials:'same-origin'}).then(function(r){return r.json();})"
        ".then(function(s){if(s.state==='done'||s.state==='failed'||s.state==='idle')"
        "{location.reload();return;}"
        f"var bar=document.getElementById('{kind}-progress'),"
        f"label=document.getElementById('{kind}-job-label');"
        "if(s.steps){bar.max=s.steps;bar.value=s.step;"
        "label.textContent='Step '+s.step+' of '+s.steps;}"
        "setTimeout(poll,2000);}).catch(function(){setTimeout(poll,5000);});}"
        "setTimeout(poll,2000);})();</script>")


def _wrapped_screen(label, value, caption="", *, heading=None, extra="",
                    big_text=False):
    """One full-screen section of the Wrapped story (#1446).

    The presentation unit of the rebuilt page: an eyebrow ``label``,
    one giant ``value`` (a headline number, or a name when
    ``big_text``), and a short ``caption``, with supporting detail
    (facts, charts) in ``extra`` under the headline. ``heading``
    carries the section's <h2> when the screen opens a named part of
    the story; the order those headings appear in is pinned by the
    scroll-first test from #981. A screen whose ``value`` is None
    renders its heading and ``extra`` only. ``value`` and ``caption``
    arrive escaped from the caller, as the rest of this module's
    markup does.
    """
    head = f"<h2>{_esc(heading)}</h2>" if heading else ""
    eyebrow = f'<p class="eyebrow">{_esc(label)}</p>' if label else ""
    big = ""
    if value is not None:
        big = ('<p class="wrapped-big wrapped-big-text">' if big_text
               else '<p class="wrapped-big">') + f"{value}</p>"
    cap = f'<p class="wrapped-caption">{caption}</p>' if caption else ""
    return (f'<section class="wrapped-screen">{head}{eyebrow}{big}{cap}'
            f"{extra}</section>")


def render_wrapped_sealed_page(data, payload, *, theme=shell.DEFAULT_THEME):
    """GET /wrapped for a year that has not opened: a wrapped present, no numbers."""
    year = payload["year"]
    past = [y for y in payload.get("years_available") or [] if y < year]
    parts = ['<div class="wrapped"><section class="wrapped-hero wrapped-screen">'
             '<p class="eyebrow">Pasta Wrapped</p>'
             f"<h1>Your {year} is still wrapped</h1>"
             f"<p>It opens on {_esc(payload.get('opens_on') or reveal_text(year))}. "
             "Every print, every success and every glorious pile of spaghetti is being "
             "counted. No peeking.</p>"]
    if past:
        links = " · ".join(f'<a href="/wrapped?year={y}">{y}</a>' for y in reversed(past))
        parts.append(f"<p>Already unwrapped: {links}</p>")
    parts.append("</section></div>")
    return _page(data, "wrapped", "".join(parts), path="/wrapped", theme=theme)


def _reel_section(year, payload, form_token):
    """The pasta reel's make/progress/player block, beside the video's."""
    parts = []
    job = payload.get("reel_job") or {}
    clips = int(payload.get("reel_clips") or 0)
    if payload.get("ai_video_enabled"):
        parts.append("<h2>Make my pasta reel</h2>")
        if not clips:
            parts.append(f"<p>{_esc(pasta_reel.EMPTY_REASON)}</p>")
        elif job.get("state") in ("queued", "running"):
            parts.append(_video_progress(year, job, kind="reel", noun="pasta reel"))
        else:
            if job.get("state") == "failed":
                parts.append('<p class="error">The last pasta reel compile failed: '
                             f"{_esc(job.get('reason') or 'unknown reason')}</p>")
            parts.append(
                f'<form method="post" action="/wrapped/reel">'
                f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
                f'<input type="hidden" name="year" value="{year}">'
                '<label><input type="checkbox" name="export_silent" value="1"> '
                "Export silent (no music)</label> "
                '<button type="submit">Make my pasta reel</button></form>')
        if clips:
            parts.append(
                f"<p>Every failed or pasta print the camera caught in {year} "
                f"({print_stats.plural(clips, 'clip')}), each cut around the moment "
                "it went wrong, with a roast from Print Handy's own roast lines, set "
                "to the Wrapped track and squeezed to fit it. Built on this machine, "
                "and nothing leaves it.</p>")
    if payload.get("reel_available"):
        parts.append(
            "<h2>Your pasta reel</h2>"
            f'<video controls preload="metadata" '
            f'src="/wrapped/reel-file?year={year}"></video>')
    return "".join(parts)


def render_wrapped_page(data, payload, *, form_token="", notice=None, error=None,
                        theme=shell.DEFAULT_THEME):
    """GET /wrapped as HTML, from a :func:`wrapped_view` success payload.

    Presentation (#1446, on the scroll-first verdict of #981): the
    page is one Wrapped story of full-screen sections — hero, the
    headline numbers one screen each, colors and materials, time
    patterns, repeats, personality, pasta/failure, and commentary —
    with the tools (year picker, the video compile and player, the
    share panel) together in a finale section and the share card
    last. The same payload and the same words as before; only the
    arrangement and the styling changed. The tappable story is not
    the lead presentation and no story player is built here.
    """
    year = payload["year"]
    headline = payload["headline"]
    highlights = payload["highlights"]
    years = payload.get("years_available") or [year]
    options = "".join(
        f'<option value="{y}"{" selected" if y == year else ""}>{y}</option>' for y in years)
    stats = payload.get("stats") or {}
    breakdowns = stats.get("breakdowns") or {}
    parts = ['<div class="wrapped">']
    parts.append(
        f'<section class="wrapped-hero wrapped-screen"><p class="eyebrow">Pasta Wrapped</p>'
        f"<h1>Your {year} in printing</h1>"
        f"<p>{print_stats.plural(headline['total_prints'], 'print')}. Scroll the year.</p>"
        '<p class="wrapped-cue" aria-hidden="true">↓</p></section>')
    banner = _selection_banner(payload)
    if banner:
        parts.append(banner)
    undated = headline.get("undated_prints") or 0
    if undated:
        parts.append(f'<p class="note">{_undated_text(undated)}</p>')
    if notice:
        parts.append(f'<p class="notice">{_esc(notice)}</p>')
    if error:
        parts.append(f'<p class="error">{_esc(error)}</p>')
    # By the numbers: one screen per headline stat.
    parts.append(_wrapped_screen(
        "Prints", f"{headline['total_prints']}", heading="By the numbers",
        caption=(f"{headline.get('completed', 0)} completed · "
                 f"{headline.get('failed', 0)} failed · "
                 f"{headline.get('stopped', headline.get('canceled', 0))} stopped")))
    parts.append(_wrapped_screen(
        "Hours printing", f"{headline['total_hours']:g}"))
    parts.append(_wrapped_screen(
        "Filament used", f"{headline['total_filament_used_kg']:g} kg"))
    parts.append(_wrapped_screen(
        "Success rate", _rate(headline["success_rate"])))
    longest = highlights.get("longest_print") or {}
    if longest.get("seconds"):
        parts.append(_wrapped_screen(
            "Longest print", print_stats.hours_text(longest["seconds"] / 3600),
            caption=_esc(longest.get("title") or "untitled")))
    biggest = highlights.get("biggest_by_filament") or {}
    if biggest.get("filament_used_g"):
        parts.append(_wrapped_screen(
            "Biggest print by filament", f"{biggest['filament_used_g']:g} g",
            caption=_esc(biggest.get("title") or "untitled")))
    color_facts = []
    for label, key in (("Top color", "top_color"), ("Top material", "top_material"),
                       ("Busiest printer (by prints)", "top_printer"), ("Top vendor", "top_vendor")):
        if highlights.get(key):
            color_facts.append(f"<li>{label}: {_esc(highlights[key])}</li>")
    color_extra = (f"<ul>{''.join(color_facts)}</ul>"
                   + _bar_chart("Top colors", [(label, row["count"]) for label, row in
                                               list((breakdowns.get("by_color") or {}).items())[:5]])
                   + _bar_chart("Top materials", [(label, row["count"]) for label, row in
                                                  list((breakdowns.get("by_material") or {}).items())[:5]]))
    parts.append(_wrapped_screen(
        "Top material",
        _esc(highlights["top_material"]) if highlights.get("top_material") else None,
        caption=(f"Top color: {_esc(highlights['top_color'])}"
                 if highlights.get("top_color") else ""),
        heading="Colors and materials", extra=color_extra, big_text=True))
    time_facts = []
    if highlights.get("busiest_month"):
        time_facts.append(f"<li>Busiest month: {_esc(highlights['busiest_month'])} "
                          f"({print_stats.plural(highlights['busiest_month_prints'], 'print')})</li>")
    if highlights.get("peak_weekday"):
        time_facts.append(f"<li>Busiest weekday: {_esc(highlights['peak_weekday'])}</li>")
    if highlights.get("peak_hour") is not None:
        time_facts.append(f"<li>Busiest hour: {highlights['peak_hour']:02d}:00</li>")
    time_facts.append(f"<li>Late-night prints (midnight to 5 a.m. local): "
                      f"{highlights['night_prints']}</li>")
    by_hour = stats.get("by_hour") or {}
    parts.append(_wrapped_screen(
        "Busiest month",
        _esc(highlights["busiest_month"]) if highlights.get("busiest_month") else None,
        caption=(print_stats.plural(highlights["busiest_month_prints"], "print")
                 if highlights.get("busiest_month") else ""),
        heading="Time patterns", big_text=True))
    parts.append(
        '<section class="wrapped-screen">'
        f"<ul>{''.join(time_facts)}</ul>"
        + _bar_chart("Prints per month", list((stats.get("monthly") or {}).items()))
        + _bar_chart("Hour of day", [(f"{hour:02d}:00", by_hour.get(f"{hour:02d}", 0))
                                     for hour in range(24)])
        + "</section>")
    most_reprinted = highlights.get("most_reprinted")
    repeat_text = ("(no print was repeated this year)"
                   if not most_reprinted else
                   f"Most reprinted: {_esc(most_reprinted['title'])} — printed "
                   f"{most_reprinted['count']} times. "
                   f"Reprints this year: {highlights.get('reprint_count', 0)}.")
    parts.append(f'<section class="wrapped-screen"><h2>Repeats</h2>'
                 f'<p class="wrapped-lede">{repeat_text}</p></section>')
    archetype = payload.get("archetype") or highlights.get("archetype") or {}
    if archetype.get("name"):
        parts.append(_wrapped_screen(
            "", _esc(archetype["name"]),
            caption=_esc(archetype.get("fact") or ""),
            heading="Your printing personality", big_text=True))
    if headline.get("pasta_state") == "recorded" or (
            (stats.get("outcomes") or {}).get("pasta_state") == "recorded"):
        outcomes = stats.get("outcomes") or {}
        pasta_section = (
            f"Pasta: {headline.get('pasta')} prints turned into pasta "
            f"({outcomes.get('pasta_events', 0)} spaghetti events), counted "
            "from when watchdog event recording began "
            f"({outcomes.get('pasta_recording_started_at') or 'unknown'}); "
            "events from before recording began were never recorded. ")
        worst_spaghetti = highlights.get("worst_spaghetti")
        if worst_spaghetti:
            worst_name = print_stats.display_title(
                worst_spaghetti.get("title"), worst_spaghetti.get("job_key")) or "one print"
            pasta_section += (
                f"Worst spaghetti: {_esc(worst_name)} — streak "
                f"{worst_spaghetti['streak']}. ")
    else:
        pasta_section = (
            "Pasta: not recorded yet — the camera watchdog's detections are not "
            "persisted, so no pasta count exists until event recording begins. ")
    worst_failure = highlights.get("worst_failure") or {}
    failure_detail = ""
    if worst_failure.get("stop_detail"):
        detail = worst_failure["stop_detail"]
        bits = [f"stop reason: {_esc(detail['stop_reason'])}"
                if detail.get("stop_reason") else "",
                f"captured {_esc(detail['first_captured_at'])}"
                if detail.get("first_captured_at") else "",
                _esc(detail.get("printer_state_message") or "")]
        failure_detail = (" Worst failure: "
                          + _esc(worst_failure.get("title") or "untitled")
                          + " (" + ", ".join(b for b in bits if b) + ").")
    pasta_part = (
        "<h2>Pasta, failures and stops</h2><p>"
        f"Failed prints: {highlights['failed']}. "
        f"Stopped prints: {headline.get('stopped', headline.get('canceled', 0))}. "
        + pasta_section
        + f"Risk-flagged prints: {highlights['risk_flagged']}. "
        f"Worst failure run: {highlights['worst_failure_streak']}."
        f"{failure_detail}</p>")
    if payload.get("longest_print_clip"):
        pasta_part += (f"<p>Your longest print has a timelapse clip by name: "
                       f"{_esc(payload['longest_print_clip'])}.</p>")
    parts.append(f'<section class="wrapped-screen">{pasta_part}</section>')
    almost = ((stats.get("enrichments") or {}).get("almost_made") or {})
    if almost.get("count"):
        parts.append(
            '<section class="wrapped-screen">'
            f"<h2>Prints you almost made</h2><p>{almost['count']} sliced "
            "intakes never started"
            + (f": {_esc(', '.join(almost.get('titles') or []))}"
               if almost.get("titles") else "")
            + ". From intake receipts on file; receipts carry no creation "
            "date, so this list is not split by year.</p></section>")
    costs = stats.get("costs") or {}
    if costs.get("has_priced"):
        bits = []
        priciest = costs.get("most_expensive") or {}
        cheapest = costs.get("cheapest") or {}
        if priciest:
            bits.append(f"Priciest: {_esc(priciest['title'])} at {_money(costs, priciest['out_of_pocket'])}.")
        if cheapest and cheapest.get("title") != priciest.get("title"):
            bits.append(f"Cheapest: {_esc(cheapest['title'])} at {_money(costs, cheapest['out_of_pocket'])}.")
        if costs.get("cost_per_print_hour"):
            bits.append(f"About {_money(costs, costs['cost_per_print_hour'])} per print hour.")
        if costs.get("failed_count"):
            bits.append(f"Your failures cost you {_money(costs, costs['failure_total'])}.")
        top_color = max((costs.get("by_color") or {}).items(), key=lambda kv: kv[1], default=None)
        if top_color:
            bits.append(f"Your priciest color was {_esc(top_color[0])} "
                        f"({_money(costs, top_color[1])}).")
        if costs.get("note"):
            bits.append(_esc(costs["note"]))
        parts.append(_wrapped_screen(
            "WHAT IT COST", _money(costs, costs["out_of_pocket_total"]),
            "on filament, power and consumables, from the cost frozen on each print.",
            heading="Print costs", extra="<p>" + " ".join(bits) + "</p>"))
    per_color = stats.get("per_color_grams") or {}
    if per_color:
        color_bits = ", ".join(f"{_esc(color)}: {grams:g} g"
                               for color, grams in list(per_color.items())[:5])
        parts.append(
            '<section class="wrapped-screen">'
            f"<h2>Filament per color</h2><p>{color_bits}. "
            "From each print's per-tool filament split, where "
            "recorded.</p></section>")
    lines = "".join(f'<p class="card">{_esc(line)}</p>' for line in payload["script"])
    parts.append(f'<section class="wrapped-screen wrapped-commentary">'
                 f"<h2>Commentary</h2>{lines}</section>")
    # Finale: the tools live together at the end of the story — the
    # year picker, the video compile and player, and the share panel —
    # with only the share card after them.
    finale = ['<section class="wrapped-finale">']
    finale.append(
        f'<form method="get" action="/wrapped"><label>Year '
        f'<select name="year">{options}</select></label> '
        '<button type="submit">Show</button></form>')
    filter_form = _filter_form("/wrapped", payload, year=year)
    if filter_form:
        finale.append(filter_form)
    filtered = bool(payload.get("selection"))
    job = payload.get("video_job") or {}
    compiling = job.get("state") in ("queued", "running")
    if filtered and payload.get("ai_video_enabled"):
        finale.append("<h2>Wrapped video</h2><p>The Wrapped video and the "
                      "pasta reel compile the whole year. Clear the "
                      "user / printer filter above to make or watch them.</p>")
    if payload.get("ai_video_enabled") and not filtered:
        finale.append("<h2>Make my Wrapped video</h2>")
        if compiling:
            finale.append(_video_progress(year, job))
        else:
            if job.get("state") == "failed":
                finale.append(
                    '<p class="error">The last video compile failed: '
                    f"{_esc(job.get('reason') or 'unknown reason')}</p>")
            finale.append(
                f'<form method="post" action="/wrapped/video">'
                f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
                f'<input type="hidden" name="year" value="{year}">'
                '<label><input type="checkbox" name="export_silent" value="1"> '
                "Export silent (no music, no narration — add music in the "
                "app you post to)</label> "
                '<button type="submit">Make my Wrapped video</button></form>')
        finale.append(
            "<p>Compiling runs on this machine, in the background, on demand, "
            "from stat cards, this commentary as on-screen text, and the "
            "year's timelapses where they are found. You can leave this page "
            "while it works. The commentary is the local lines above, "
            "never rewritten by an AI model, and nothing leaves this "
            "machine. Narration: "
            "with [timelapse] wrapped_tts_engine set to piper, the slide "
            "lines are spoken by the local Piper binary and nothing is "
            "sent anywhere; with none (the default) there is no spoken "
            "narration.</p>")
    elif not payload.get("ai_video_enabled"):
        finale.append("<h2>Wrapped video</h2><p>The video step is off: set "
                      "[timelapse] wrapped_video = true to turn on the "
                      "on-demand video compile.</p>")
    if payload.get("video_available"):
        # The video is an embed inside the scrolling page (#981
        # comment 6702782262), served by GET /wrapped/video-file.
        finale.append(
            "<h2>Your Wrapped video</h2>"
            f'<video controls preload="metadata" '
            f'src="/wrapped/video-file?year={year}"></video>')
    if payload.get("reel_revealed"):
        finale.append(_reel_section(year, payload, form_token))
    finale.append(_share_panel(year, form_token, payload.get("share_exports") or [],
                               payload.get("share_registry_note"),
                               payload.get("share_preview"),
                               bool(payload.get("video_available")),
                               selection_filters=payload.get("filters")))
    finale.append("</section>")
    parts.append("".join(finale))
    # Finale card: the share card is the last section of the scroll.
    if archetype.get("name"):
        share_top = _esc(highlights.get("top_color") or "unknown")
        selection = payload.get("selection") or {}
        parts.append(
            '<section class="card share-card wrapped-screen wrapped-sharecard"><p class="eyebrow">'
            f"Pasta Wrapped {year}</p>"
            + (f"<p>For {_esc(selection['label'])}</p>" if selection.get("label") else "")
            + f"<h2>{_esc(archetype['name'])}</h2>"
            f"<p>{print_stats.plural(headline['total_prints'], 'print')} · "
            f"{print_stats.hours_text(headline['total_hours'])} · "
            f"{headline['total_filament_used_kg']:g} kg · "
            f"success rate {_rate(headline['success_rate'])} · "
            f"top color {share_top}</p></section>")
    if payload.get("skipped_records"):
        named = ", ".join(_esc(name) for name in payload["skipped_records"])
        parts.append(f'<p class="note">Skipped records that could not be read: {named}.</p>')
    parts.append("</div>")
    return _page(data, "wrapped", "".join(parts), path="/wrapped", theme=theme)

def render_share_result(data, payload, *, theme=shell.DEFAULT_THEME):
    """The POST /wrapped/share result page: where the bundle landed."""
    manifest = payload.get("manifest") or {}
    notes = "".join(f"<li>{_esc(note)}</li>" for note in (manifest.get("notes") or []))
    files = "".join(f"<li>{_esc(entry.get('name') or '')} "
                    f"({_esc(entry.get('kind') or '')})</li>"
                    for entry in (manifest.get("files") or []))
    body = (f"<p>Your Wrapped {payload.get('year')} share bundle is ready: "
            f"<code>{_esc(payload.get('path') or '')}</code></p>"
            + (f"<p>Covers only: {_esc(manifest['selection'])}.</p>"
               if manifest.get("selection") else "")
            + f"<p>Visibility: {_esc(payload.get('visibility') or '')}. "
            f"Video: {'included' if payload.get('video_included') else 'not included'}. "
            "Print titles: "
            f"{'included (you opted in)' if manifest.get('titles_included') else 'left out'}. "
            "Printer names: "
            f"{'included (you opted in)' if manifest.get('printer_names_included') else 'left out'}. "
            "Nothing was uploaded — hosting the bundle on your own static "
            "host is the next step (the Wrapped page's Share panel has "
            "the GitHub Pages and Cloudflare Pages steps).</p>"
            + (f"<h2>Files</h2><ul>{files}</ul>" if files else "")
            + (f"<h2>Notes</h2><ul>{notes}</ul>" if notes else "")
            + (f'<p class="note">{_esc(payload["registry_note"])}</p>'
               if payload.get("registry_note") else "")
            + '<p><a href="/wrapped">Back to Wrapped</a></p>')
    return _page(data, "wrapped share", body, path="/wrapped", theme=theme)


__all__ = ["DATA_OFF_REASON", "REEL_HIDDEN_REASON", "VIDEO_OFF_REASON",
           "WRAPPED_OFF_REASON", "ai_video_enabled", "archive_root", "data_enabled",
           "data_view", "export_share", "make_reel", "make_video", "nav_for",
           "parse_byte_range", "reel_revealed", "reel_status", "render_data_page",
           "render_share_result", "render_wrapped_page", "render_wrapped_sealed_page",
           "reveal_text", "video_status", "wrapped_enabled", "wrapped_in_season",
           "wrapped_reel_path", "wrapped_revealed", "wrapped_video_path", "wrapped_view"]
