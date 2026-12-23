"""Read-only status snapshot for the Web UI (#286, stage 2).

One plain dict describing this Print Handy instance, built entirely from
the pieces that already own each fact — nothing here reimplements them:

- configuration from ``settings.load()`` (printer model and its vendor
  connection, bot platform/mode, configured service URLs);
- the standalone bot's heartbeat via ``print_handy.bot.health``
  (``read()`` + ``evaluate()``, the same pair the bot's own ``/healthz``
  and the container healthcheck use);
- listener required/running semantics from ``print_handy.healthcheck``
  (``listener_required()`` + ``check()``, #256);
- Spoolman reachability by probing ``/api/v1/health`` — the endpoint the
  container healthcheck probes — with bundled-vs-external following the
  container rule (``PRINT_HANDY_BUNDLED_SPOOLMAN``; the bundled API is
  loopback-only inside the container, so a loopback Spoolman URL with no
  explicit setting is the bundled one);
- the doctor checks from ``print_handy.doctor``, reused function by
  function and rendered as data: a failing check is a ``fail`` row, never
  an exception. The live Discord REST probe (``check_discord_login``)
  is the only doctor row left out: it needs the bot token and up to a
  10 s network call, so it stays with ``python3 -m print_handy.doctor``
  where an operator asked for it.

``printer_status()`` is the per-printer companion (#664): one roster
printer's live status for ``GET /api/printers/<id>/status``, read through
that printer's own adapter — the same reads the listeners and chat
monitors poll — for external consumers (the Home Assistant integration,
dashboards). A printer that cannot be read answers with an explicit
unavailable status instead of failing the request.

No secret values appear anywhere in the snapshot: no tokens, no API keys,
and no values of the environment variables the ``*_env`` settings name
(the names themselves are not included either — URLs and IDs only).
"""
from __future__ import annotations

import copy
import json
import logging
import os
import socket
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from .. import __version__, doctor, healthcheck, logs, moonraker, printers, settings
from ..bot import health as bot_health
from ..core import purge

log = logging.getLogger(__name__)

# Heartbeat record keys that are safe and useful to show. The record is
# written by the bot itself; whitelisting keeps anything unexpected (and
# anything secret-shaped a future field might add) out of the snapshot.
HEARTBEAT_KEYS = ("connected", "user", "handlers", "mode", "platform", "heartbeat_at")

# Default for snapshot()/healthz()'s heartbeat argument: read the record
# from disk. An explicit None means "there is no heartbeat" — the two must
# not be conflated, or a caller reporting a missing heartbeat silently
# gets whatever stale file another process left behind.
READ_HEARTBEAT = object()

_PROBE_TIMEOUT_S = 2


def _loopback(url):
    host = urlparse(url).hostname or ""
    return host in ("127.0.0.1", "::1", "localhost")


def spoolman_bundled(data, environ):
    """True when the Spoolman answering for this instance is the bundled one.

    Mirrors docker/healthcheck.py: an explicit PRINT_HANDY_BUNDLED_SPOOLMAN
    decides; without one, the bundled API is the loopback-only container
    service, so a loopback configured URL means bundled and any other URL
    means an external Spoolman the operator runs.
    """
    flag = environ.get("PRINT_HANDY_BUNDLED_SPOOLMAN")
    if flag is not None:
        return flag.strip().lower() == "true"
    url = (data.get("services", {}).get("spoolman_url") or "").strip()
    return bool(url) and _loopback(url)


def probe_spoolman(url, timeout=_PROBE_TIMEOUT_S):
    """(ok, detail) for one Spoolman base URL's /api/v1/health. Never raises.

    Through the one Spoolman client (#387); a down service is data, not a
    server error, exactly as the wrapper's health probe reports it.
    """
    from ..core import spoolman_client
    return spoolman_client.health(base_url=url, timeout=timeout)


def bot_verdict(data, heartbeat):
    """(ok, reason) of the bot heartbeat check, shared by the status snapshot
    and /healthz (2.2.5 review of P2-100).

    The heartbeat is written by the bot; the check evaluates whatever
    record is there (no record is a failure: the bot is not running).
    """
    return bot_health.evaluate(heartbeat, stale_s=data["bot"]["health_stale_s"])


def _bot_section(data, heartbeat):
    record = heartbeat
    shown = None
    if isinstance(record, dict):
        shown = {key: record[key] for key in HEARTBEAT_KEYS if key in record}
    # The runtime mode the bot reports (always "standalone" since [bot] mode was removed, #1817).
    mode = (record or {}).get("mode") if isinstance(record, dict) else None
    mode = mode or "standalone"
    ok, reason = bot_verdict(data, record)
    return {
        "platform": data["bot"]["platform"],
        "mode": mode,
        "ok": ok,
        "reason": reason,
        "heartbeat": shown,
    }


def _listener_section(data):
    entries = settings.printers(data)
    if len(entries) <= 1:
        required = healthcheck.listener_required(data)
        if not required:
            return {"required": False, "ok": None,
                    "reason": f"not required for connection "
                              f"{healthcheck.listener_connection(data)!r}"}
        ok, reason = healthcheck.check(data)
        return {"required": True, "ok": ok, "reason": reason}
    # Multi-printer (#336): one listener instance per printer, aggregated —
    # required when any printer's domain is implemented, ok only when every
    # required printer's heartbeat checks out.
    statuses = healthcheck.listener_statuses(data)
    required = any(row["required"] for row in statuses.values())
    ok = None
    if required:
        ok = all(row["ok"] for row in statuses.values() if row["required"])
    reason = "; ".join(f"{printer_id}: {row['reason']}"
                       for printer_id, row in statuses.items())
    return {"required": required, "ok": ok, "reason": reason,
            "printers": statuses}


def _spoolman_section(data, environ, probe):
    configured = (data.get("services", {}).get("spoolman_url") or "").strip()
    bundled = spoolman_bundled(data, environ)
    # The configured accounting authority (#1536), shown as configured:
    # resolving "auto" needs the printer's live Moonraker link, which the
    # status page does not probe, so auto is reported as auto.
    accounting = str((data.get("spool") or {}).get("accounting") or "").strip().lower() or "auto"
    if bundled:
        port = environ.get("SPOOLMAN_PORT") or (urlparse(configured).port if configured else None) or 8000
        url = f"http://127.0.0.1:{port}"
    else:
        url = configured
    if not url:
        # Spoolman is optional (setup offers skipping it): unconfigured is
        # not applicable (ok None, like doctor.check_service skipping an
        # unconfigured service), not a failure. A configured Spoolman that
        # is down still reports ok False below.
        return {"bundled": bundled, "url": "", "ok": None, "detail": "not configured",
                "accounting": accounting}
    ok, detail = probe(url)
    # Probed with the real URL; shown without its credentials (an open LAN Web UI, #708).
    return {"bundled": bundled, "url": _shown_url(url), "ok": ok,
            "detail": logs.redact(str(detail or "")), "accounting": accounting}


def _shown_url(value):
    """A configured URL as the status page shows it: userinfo and secret query values masked."""
    from ..live_stream import redact_url
    return redact_url(value) if isinstance(value, str) else value


def doctor_checks(data):
    """The doctor's checks as data: [{label, status, detail}].

    Reuses print_handy.doctor's own check functions with its report
    pattern (a check returns detail text, None to skip, or raises to
    fail). Status is one of "ok", "skip", "fail", "warn". The live
    Discord REST probes are excluded (see the module docstring).
    """
    rows = []

    def report(label, func, *args):
        try:
            detail = func(*args)
        except Exception as exc:  # every failure is reported, none stops the others
            rows.append({"label": label, "status": "fail", "detail": str(exc)})
            return
        if detail is None:
            rows.append({"label": label, "status": "skip", "detail": "not set"})
        else:
            rows.append({"label": label, "status": "ok", "detail": str(detail)})

    report("settings", doctor.check_settings, data)
    report("printer model", doctor.check_model, data)
    report("orca templates", doctor.check_templates, data)
    report("core", doctor.check_core, data)
    report("hardware record", doctor.check_hardware, data)
    report("orca cli", doctor.check_orca, data)
    for key in doctor.SERVICE_PATHS:
        report(key.replace("_url", ""), doctor.check_service, data, key)
    report("zmod version", doctor.check_zmod_version, data)
    report("bot mode", doctor.check_bot, data)
    report("logging", doctor.check_logging, data)
    try:
        heartbeat_warning = doctor.check_listener_heartbeats(data)
    except Exception as exc:  # a scan problem is a warning, never a failed check
        heartbeat_warning = f"could not check: {exc}"
    rows.append({"label": "listener heartbeats",
                 "status": "warn" if heartbeat_warning else "ok",
                 "detail": heartbeat_warning or "healthy or not required"})
    try:
        debug_row = doctor.check_debug_mode(data)
    except Exception as exc:  # a state problem is a row, never a failed snapshot
        debug_row = f"could not check: {exc}"
    rows.append({"label": "debug mode",
                 "status": "warn" if debug_row else "ok",
                 "detail": debug_row or "off"})
    try:
        ai_state = doctor.check_ai_endpoint(data)
    except Exception as exc:  # a state problem is a row, never a failed snapshot
        ai_state = ("warn", f"could not check: {exc}")
    if ai_state is not None:
        status, detail = ai_state
        rows.append({"label": doctor.AI_ENDPOINT_LABEL,
                     "status": status, "detail": detail})
    return rows


_ADDRESS_KEYS = {
    "moonraker": "moonraker_url",
    "octoprint": "octoprint_url",
    "bambulab_lan": "lan_host",
    "prusalink": "link_host",
    "elegoo_sdcp": "host",
    "flashforge_stock": "host",
}


def printer_address_state(data):
    """Whether the default printer has the address its model needs.

    Missing is a Status headline, not a doctor failure: the snapshot's
    ``ok`` flag stays the health verdict ``/api/status`` already
    publishes. A model with no address field (or a roster that cannot
    be read) is not reported as missing.
    """
    fix = "/printers#add"
    try:
        entries = settings.printers(data)
        default_id = settings.default_printer_id(data)
    except Exception as exc:  # an unreadable roster is not reported as missing
        log.warning("printer address check skipped, roster unreadable: %s", exc, exc_info=True)
        return {"configured": True, "fix": fix}
    entry = next((row for row in entries if row.get("id") == default_id), None)
    if entry is None and entries:
        entry = entries[0]
    if not entry:
        return {"configured": False, "fix": fix}
    model = printers.MODELS.get(entry.get("model") or "")
    key = _ADDRESS_KEYS.get(model.vendor.connection) if model is not None else None
    if not key:
        return {"configured": True, "fix": fix}
    return {"configured": bool(str(entry.get(key) or "").strip()), "fix": fix}


def snapshot(data=None, *, environ=None, heartbeat=READ_HEARTBEAT, probe=None, checks=None):
    """The full status snapshot as a JSON-safe dict.

    ``data`` is a loaded settings dict (``settings.load()`` when omitted).
    ``heartbeat`` overrides the bot heartbeat record (read from disk when
    omitted; an explicit None means no heartbeat); ``probe`` overrides the
    Spoolman probe; ``checks`` overrides the doctor rows. The overrides
    exist for tests and for the server embedding this in another process.
    """
    environ = os.environ if environ is None else environ
    data = settings.load(environ=environ) if data is None else data
    if heartbeat is READ_HEARTBEAT:
        try:
            heartbeat = bot_health.read()
        except Exception:  # an unreadable heartbeat file reads as no heartbeat
            heartbeat = None
    bot = _bot_section(data, heartbeat)
    listener = _listener_section(data)
    spoolman = _spoolman_section(data, environ, probe or probe_spoolman)
    rows = doctor_checks(data) if checks is None else checks
    model_key = data["printer"]["model"]
    model = printers.MODELS[model_key]
    services = {key: _shown_url(value) for key, value in sorted(data.get("services", {}).items())
                if key.endswith("_url") and value}
    # A warned AI endpoint is not "All good" (#1759): retired AI settings
    # with no endpoint to migrate to mean the AI the operator configured is
    # off, and the Status headline must say so even though no check failed.
    ai_blocked = any(row["label"] == doctor.AI_ENDPOINT_LABEL and row["status"] == "warn"
                     for row in rows)
    ok = (bot["ok"] is not False and listener["ok"] is not False
          and spoolman["ok"] is not False and not ai_blocked
          and all(row["status"] != "fail" for row in rows))
    return {
        "version": __version__,
        "host": socket.gethostname(),
        "printer": {
            "model": model_key,
            "name": data["printer"].get("name") or model.label,
            "vendor": data["printer"].get("vendor") or model.vendor.key,
            "connection": healthcheck.listener_connection(data),
        },
        "bot": bot,
        "listener": listener,
        "printers": _roster_section(data),
        "spoolman": spoolman,
        "services": services,
        "doctor": rows,
        "slice_failures": _slice_failures_section(data),
        "ok": ok,
        "printer_address": printer_address_state(data),
        "instance_id": _instance_id(data),
        "controls_enabled": _controls_enabled(data),
        "components": components(data, {"spoolman": spoolman}, environ=environ),
    }


def readiness(data=None, *, environ=None, probe=None):
    """The /readyz body: per-component readiness without the doctor rows.

    Builds only what components() needs (the bounded Spoolman probe, the
    slicer executable lookup and the listener heartbeats), so polling it
    never runs the slicer or the doctor's service and printer checks.
    """
    environ = os.environ if environ is None else environ
    data = settings.load(environ=environ) if data is None else data
    spoolman = _spoolman_section(data, environ, probe or probe_spoolman)
    return components(data, {"spoolman": spoolman}, environ=environ)


def _slice_failures_section(data):
    """The newest archived slice-failure folders (#817): where the raw slicer logs of a
    failed model are kept. Names and local paths only; the logs are not served."""
    from ..core import failure_report
    try:
        return failure_report.failure_folders((data.get("paths") or {}).get("state_home") or ".")
    except Exception:  # a listing problem never breaks the status page
        return []


def _roster_section(data):
    """The printer roster, read-only (#337).

    Stage 2e decision, recorded in docs/WEBUI.md: the catalog keeps addressing
    global fields only in v1, so the status page lists the roster (id, name,
    model, vendor, connection and non-secret endpoints) but nothing here edits
    it — roster edits stay in the config file / setup wizard. Secret material
    is excluded by construction: no ``*_env`` variable names and no serial or
    access-code values, matching the module docstring's rule.
    """
    rows = []
    try:
        entries = settings.printers(data)
        default_id = settings.default_printer_id(data)
    except Exception:  # a broken roster never breaks the status page
        return rows
    for entry in entries:
        view = settings.view_for(entry["id"], data)
        row = {
            "id": entry["id"],
            "name": entry.get("name") or "",
            "model": entry.get("model") or "",
            "vendor": view["printer"].get("vendor") or "",
            "connection": healthcheck.listener_connection(view),
            "chat_id": entry.get("chat_id") or "",
            "default": entry["id"] == default_id,
            **_control_fields(data, entry["id"]),
        }
        for key in _ROSTER_ENDPOINT_KEYS:
            if entry.get(key):
                row[key] = _shown_url(entry[key]) if key.endswith("_url") else entry[key]
        # Where a ZMod printer's color-change purge goes (#832): the cached reading only, so the
        # status page never waits on a printer. Present once intake or the doctor has read one.
        if purge.read_cache(entry["id"], data):
            row["purge"] = purge.status_row(entry["id"], data)
        rows.append(row)
    return rows


def _instance_id(data):
    from . import instance
    return instance.instance_id(data)


def _controls_enabled(data):
    from . import controls
    return controls.controls_enabled(data)


def _control_fields(data, printer_id):
    """The control facts a consumer needs to size and gate its controls (#1400):
    whether this server accepts printer controls at all, and the per-heater
    ceilings (°C) the control routes refuse above. Configuration only."""
    from . import controls
    return {"controls_enabled": controls.controls_enabled(data),
            "temperature_limits_c": controls.temperature_limits(data, printer_id)}


# Roster row keys that are endpoints worth handing a consumer (non-secret).
_ROSTER_ENDPOINT_KEYS = ("moonraker_url", "octoprint_url", "camera_snapshot_url",
                         "lan_host", "link_host", "host")


def roster(data):
    """The GET /api/printers body (#1400): the configured printers, cheaply.

    Read from configuration and the state folder only. It runs no doctor
    check, probes no service and contacts no printer, so a consumer can
    poll it often; ``/api/status`` stays the full self-check.
    """
    rows = []
    try:
        entries = settings.printers(data)
        default_id = settings.default_printer_id(data)
    except Exception:  # a broken roster is an empty list, never a failed request
        entries, default_id = [], None
    for entry in entries:
        try:
            view = settings.view_for(entry["id"], data)
            row = {
                "id": entry["id"],
                "name": entry.get("name") or "",
                "model": entry.get("model") or "",
                "vendor": view["printer"].get("vendor") or "",
                "connection": healthcheck.listener_connection(view),
                "default": entry["id"] == default_id,
                **_control_fields(data, entry["id"]),
            }
        except Exception:  # one unreadable entry never hides the others
            continue
        for key in _ROSTER_ENDPOINT_KEYS:
            if entry.get(key):
                row[key] = _shown_url(entry[key]) if key.endswith("_url") else entry[key]
        rows.append(row)
    return {"ok": True, "version": __version__, "instance_id": _instance_id(data),
            "controls_enabled": _controls_enabled(data), "printers": rows}


# The [printer] slicer value -> the settings section whose command runs it.
_SLICER_COMMANDS = {"orca": "orca", "bambu_studio": "bambu"}


def slicer_status(data, environ=None):
    """Whether the default printer's primary slicer can be started here.

    Read-only and cheap: the configured executable (``[slicer]
    flash_studio_path`` when set, else the ``[orca]``/``[bambu]`` command
    for the ``[printer] slicer`` choice) must resolve to an executable
    file. For Orca, ``PRINT_HANDY_ORCA_CMD`` wins over ``[orca] command``,
    as it does for slicing (core.orca_adapter._orca_command; the container
    entrypoint sets it for the selected channel). The slicer is not run — ``python3 -m print_handy.doctor`` runs
    ``--help`` when an operator wants that proof — so a resolvable but
    broken binary still reads ok here. Never raises.
    """
    import shutil
    try:
        flash = ((data.get("slicer") or {}).get("flash_studio_path") or "").strip()
        if flash:
            name, command = "flash_studio", [flash]
        else:
            vendor = printers.MODELS[data["printer"]["model"]].vendor
            name = data["printer"].get("slicer") or (vendor.slicers[0] if vendor else "orca")
            section = _SLICER_COMMANDS.get(name, "orca")
            override = (os.environ if environ is None else environ).get("PRINT_HANDY_ORCA_CMD")
            if section == "orca" and override:
                command = [override]
            else:
                command = list((data.get(section) or {}).get("command") or [])
        if not command:
            return {"slicer": name, "ok": False, "detail": "no command configured"}
        found = shutil.which(os.path.expanduser(command[0]))
        if not found:
            return {"slicer": name, "ok": False,
                    "detail": f"{command[0]} is not an executable on PATH"}
        return {"slicer": name, "ok": True, "detail": f"{found} is executable (not run)"}
    except Exception as exc:  # a settings problem is a row, never a broken page
        return {"slicer": None, "ok": False, "detail": f"could not resolve: {exc}"}


def printer_reachability(data):
    """{printer_id: {"ok": bool | None, "detail": str}} over the roster.

    From each listener's own heartbeat (healthcheck.printer_reachability):
    nothing is sent to any printer. ok None means unknown — no listener
    for that connection, or the listener is down (its own row says why).
    """
    rows = {}
    try:
        entries = settings.printers(data)
    except Exception as exc:
        return {"": {"ok": None, "detail": f"roster unresolved: {exc}"}}
    for entry in entries:
        try:
            ok, detail = healthcheck.printer_reachability(data, printer_id=entry["id"])
        except Exception as exc:
            ok, detail = None, f"unknown: {exc}"
        rows[entry["id"]] = {"ok": ok, "detail": detail}
    return rows


def components(data, snap, *, slicer=None, reach=None, environ=None):
    """Per-component readiness (P1 health split): Spoolman, slicer and
    each printer reported on their own, so one cannot mask another.

    ``ready`` is False when any component is known to be down; unknown
    (None) and not configured do not fail it. The container liveness
    probe (/healthz) is unaffected: it answers whether the process is
    alive, this answers whether each dependency is usable.
    """
    spoolman = {"ok": snap["spoolman"]["ok"], "detail": snap["spoolman"]["detail"]}
    slicer = slicer_status(data, environ) if slicer is None else slicer
    reach = printer_reachability(data) if reach is None else reach
    rows = [spoolman["ok"], slicer["ok"], *(row["ok"] for row in reach.values())]
    return {"spoolman": spoolman, "slicer": slicer, "printers": reach,
            "ready": all(ok is not False for ok in rows)}


# How long GET /api/status reuses one snapshot. Home Assistant polls that
# route, and each snapshot runs the doctor rows (a network probe per
# configured service) and the Spoolman probe.
SNAPSHOT_TTL_S = 5.0


class SnapshotCache:
    """A snapshot reused for ``ttl`` seconds, refreshed by one caller at a time.

    Single-flight: requests that arrive while a refresh runs wait for it
    and share its result instead of starting their own doctor run. Each
    caller gets its own deep copy, so a renderer cannot change what the
    next caller sees. A failed refresh is not cached; it raises to the
    caller that ran it, and the next caller tries again.

    This is for read-only status display only. Nothing that gates a
    printer action may read it: the control routes read live state.
    """

    def __init__(self, build, *, ttl=SNAPSHOT_TTL_S, clock=None):
        self._build = build
        self._ttl = float(ttl)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._value = None
        self._at = 0.0

    def get(self):
        with self._lock:
            if self._value is None or self._clock() - self._at >= self._ttl:
                value = self._build()
                self._value, self._at = value, self._clock()
            return copy.deepcopy(self._value)


def snapshot_json(**kwargs):
    """The snapshot as a JSON string (the /api/status body)."""
    return json.dumps(snapshot(**kwargs), indent=1, sort_keys=True, default=str)


# -- per-printer live status: GET /api/printers/<id>/status (#664) ---------

# The client read each non-Moonraker family performs for a status poll —
# the same reads the launched-print monitors and the family listeners
# poll (print_handy.runtime.family_control.status_fn_for is the
# reference; it is not imported here so the Web UI keeps no Hermes
# dependency). Moonraker connections read through the objects query
# below instead.
_FAMILY_STATUS_READS = {
    "bambulab_lan": "snapshot",
    "prusalink": "snapshot",
    "elegoo_sdcp": "status",
    "octoprint": "status",
    "flashforge_stock": "detail",
}

_STATUS_TIMEOUT_S = 4

# Core normalized-status fields a consumer can always rely on (the
# listeners' STATUS_FIELDS contract in print_handy.listeners). An
# adapter dict that omits one on an odd protocol gets the default
# rather than dropping the key.
_STATUS_DEFAULTS = {"state": "unknown", "filename": "", "progress": None,
                    "hotend_c": None, "bed_c": None,
                    # Extended telemetry (#708): always present, None where the
                    # printer family does not report it, so the Home Assistant
                    # integration never has to guess between missing and unknown.
                    "hotend_target_c": None, "bed_target_c": None,
                    "layer": None, "total_layers": None, "remaining_min": None,
                    # Exclude-object data (ha-print-handy #1): always present,
                    # None / empty where the family does not report objects.
                    "current_object": None, "objects": [], "excluded_objects": []}


def _moonraker_status(adapter, view):
    """One Moonraker objects query, normalized by the printer's adapter."""
    base = (view.get("services", {}).get("moonraker_url") or "").rstrip("/")
    if not base:
        raise ValueError("no Moonraker URL is configured for this printer")
    objects = urllib.parse.quote("&".join(adapter.moonraker_objects()), safe="&=")
    payload = moonraker.moonraker_json(base, f"/printer/objects/query?{objects}",
                                       timeout=_STATUS_TIMEOUT_S,
                                       headers={"Accept": "application/json"})
    raw = (payload.get("result") or {}).get("status") or {}
    return adapter.normalize_status(raw)


def read_live_status(adapter, view):
    """The adapter's normalized live status for one roster printer.

    Raises on any failure — an unreachable printer, an unconfigured
    family, or the ``offline`` connection, which Print Handy never
    contacts. ``printer_status()`` renders that as the explicit
    unavailable status; nothing here retries or guesses.
    """
    connection = getattr(adapter, "connection", None) or getattr(adapter, "transport", None)
    if connection == "moonraker":
        return _moonraker_status(adapter, view)
    method = _FAMILY_STATUS_READS.get(connection)
    if method is not None:
        return adapter.normalize_status(getattr(adapter.client(), method)())
    if connection == "offline":
        raise ValueError("connection 'offline': Print Handy never contacts this printer")
    raise ValueError(f"no live status read for connection {connection!r}")


def last_job(data, entry, view):
    """The newest finished print record on one roster printer, or None (#1771).

    Read from the durable print records the Data tab and the dashboard's
    recent prints read, through the Data tab's cached loader; nothing
    contacts the printer. A record names its printer by the adapter's
    display name the listener wrote (the configured name, else the model
    label), so that name and the id select this printer's records. When
    another roster printer has the same name, the name proves nothing and
    only a record carrying this printer's id counts (#2230).
    """
    from ..core import print_stats
    from . import dashboard as _dashboard
    from . import data as _data
    records, _skipped = _data._load(data, None)
    display_name = printers.get(entry["model"], view).display_name
    names = {entry["id"], display_name}
    if any(other["id"] != entry["id"] and str(other.get("name") or "").strip().lower() == display_name.strip().lower()
           for other in settings.printers(data)):
        records = [record for record in records if str(record.get("printer_id") or "") == entry["id"]]
    best = None
    for name in names:
        for record in print_stats.filter_records(records, printer=name):
            state = str(record.get("status") or "").strip().lower()
            if state not in _dashboard._FINISHED:
                continue
            if record.get("printer_id") and record["printer_id"] != entry["id"]:
                continue  # another printer with the same name
            when = (_dashboard._epoch(record.get("completed_at"))
                    or _dashboard._epoch(record.get("started_at")) or 0.0)
            if best is None or when > best[0]:
                best = (when, record, state)
    if best is None:
        return None
    _when, record, state = best
    title = print_stats.display_title(
        record.get("title"), record.get("job_key") or record.get("gcode_file"))
    return {"title": title or "Untitled print", "status": state,
            "completed_at": record.get("completed_at")}


def printer_status(data, printer_id, *, read=None, hardware_for=None,
                   hardware_facts_func=None):
    """(http_code, body) for GET /api/printers/<id>/status (#664).

    The identity fields match the /api/status roster rows. An unknown id
    is a 404 in the Web UI's ``{ok, reason}`` shape. A known printer
    whose live read fails — unreachable, unconfigured, or on the
    ``offline`` connection — still answers 200 with
    ``status.state == "unavailable"`` and a detail: a consumer polling
    every printer must not lose the whole poll to one dead machine.
    ``read`` overrides the live read for tests.

    The body also carries a ``hardware`` object (#1548): the same
    nozzle and bed facts the dashboard panels show
    (``dashboard.hardware_facts`` over the printer's hardware record),
    so the Home Assistant integration reads the facts the Web UI
    shows. The facts are fail-soft: a hardware read or build that
    fails omits the key and never breaks the status answer.
    ``hardware_for`` overrides the record read and
    ``hardware_facts_func`` the facts builder, for tests.
    """
    try:
        entry = settings.by_id(printer_id, data)
    except settings.SettingsError:
        return 404, {"ok": False,
                     "reason": f"no printer with id {printer_id!r} is configured"}
    view = settings.view_for(printer_id, data)
    body = {
        "ok": True,
        "id": entry["id"],
        "name": entry.get("name") or "",
        "model": entry.get("model") or "",
        "vendor": view["printer"].get("vendor") or "",
        "connection": healthcheck.listener_connection(view),
        **_control_fields(data, entry["id"]),
    }
    read = read_live_status if read is None else read
    try:
        adapter = printers.get(entry["model"], view)
        live = read(adapter, view)
        normalized = {**_STATUS_DEFAULTS, **(live or {})}
    except Exception as exc:  # a dead printer is data, not a server error
        normalized = {**_STATUS_DEFAULTS, "state": "unavailable",
                      "detail": f"{type(exc).__name__}: {exc}"}
    body["status"] = normalized
    # Hardware facts (#1548): the dashboard's own facts, fail-soft.
    try:
        if hardware_facts_func is None:
            from . import dashboard as _dashboard
            hardware_facts_func = _dashboard.hardware_facts
        if hardware_for is None:
            from . import controls as _controls
            record = _controls._hardware_record(entry["id"])
        else:
            record = hardware_for(entry["id"])
        facts = hardware_facts_func(view, record)
        if isinstance(facts, dict):
            body["hardware"] = facts
    except Exception as exc:  # a hardware problem omits the key, never the status
        log.warning("printer status hardware facts failed for %s: %s",
                    printer_id, exc)
    # The last finished job (#1771) from the print records, so the
    # Printers card and API consumers name it while the printer is idle.
    body["last_job"] = None
    try:
        body["last_job"] = last_job(data, entry, view)
    except Exception as exc:  # a records problem is no last job, never a failed status
        log.warning("printer status last job failed for %s: %s", printer_id, exc)
    return 200, body


# The most printer reads one batch runs at once (#2036). A batch gets one
# thread per read up to this ceiling, so every read starts together and
# the batch waits for its slowest read instead of the sum of the hung
# ones: a hung printer costs one timeout however many printers there are.
# The largest batch is the dashboard's: three reads per printer (screen,
# status, spools). The Printers page schedules two and the bot's outage
# poll one. 256 covers an 85-printer roster on the dashboard, past any
# home or print-farm setup this project serves; it only stops a runaway
# batch from starting unbounded threads. A batch past it still waits for
# every read (#2074): the extra reads queue for a free thread and their
# results are kept, never dropped as timeouts for having queued. The reads
# are short blocking network calls, so the threads mostly wait, and they
# end with the batch.
_READ_WORKERS = 256


def _settle(call):
    try:
        return call(), None
    except Exception as exc:  # handed back for the caller's own handling
        return None, exc


def read_each(calls):
    """Run each zero-argument call side by side and return their outcomes
    in the order given: ``(value, None)``, or ``(None, exception)`` when
    the call raised. One call's failure never touches another's outcome.
    The calls must not share unlocked mutable state; callers keep that
    (the dashboard's temperature history, say) on their own thread.

    Every call is waited for in full, since each carries its own timeout.
    Up to ``_READ_WORKERS`` calls start at once; any past that ceiling
    start as threads free up, and their outcomes are kept like the rest."""
    calls = list(calls)
    if len(calls) < 2:
        return [_settle(call) for call in calls]
    workers = max(1, min(_READ_WORKERS, len(calls)))
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="webui-read")
    try:
        futures = [pool.submit(_settle, call) for call in calls]
        return [future.result() for future in futures]
    finally:
        pool.shutdown(wait=False)


def settled(outcome):
    """The value of one ``read_each`` outcome, or its exception raised
    again here, so the caller's existing ``except`` handles it."""
    value, exc = outcome
    if exc is not None:
        raise exc
    return value
