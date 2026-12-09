"""Start claims and abandoned starts, shared by every printer listener (#1320).

print-now claims a job's start announcement in a small shared file; every
listener reads it, keyed by the content-hashed remote file name, so the
listener does not post a second "Print started" beside the intake's.
``AbandonedStartWatch`` is the pure cold-window rule for a claimed start
that never became a print; the Moonraker listener and the family launch
lease settler (family_control.LaunchLeaseSettler) both run it.

Moved out of ``moonraker_event_listener`` so the Bambu Lab and family
listeners no longer import the Moonraker listener to reach them; that
module keeps every old name as a wrapper over these.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import _config, state_file

# Start claims stay shared on purpose: print-now writes them and every
# listener reads them, keyed by the content-hashed remote file name;
# a cross-process channel, not one listener's operational state (P1-82).
START_CLAIMS = _config.state_file("PRINT_HANDY_START_CLAIMS", "print_handy_start_claims.json")
START_CLAIM_TTL_S = float(_config.cfg()["listener"]["start_claim_ttl_s"])
# The printer each claim was made for (#1380): {remote: printer_id}, kept in the same file
# under this key. Claims for the single unnamed printer carry no entry. Every timestamp
# reader skips it, since its value is not a number. Files written before #2036 hold it;
# print-now now moves those claims under BY_PRINTER_KEY when it next writes the file.
PRINTERS_KEY = "_printers"
# Claims made for a named printer (#2036): {printer_id: {remote: ts}}. Two printers can
# start the same remote name (same title, plate and G-code), and a single {remote: ts}
# slot let the second claim take over the first printer's. Unnamed claims stay at the top.
BY_PRINTER_KEY = "_by_printer"


def _path(path):
    return START_CLAIMS if path is None else Path(path)


def _ttl(ttl_s):
    return START_CLAIM_TTL_S if ttl_s is None else float(ttl_s)


def _read(path):
    try:
        claims = json.loads(_path(path).read_text())
    except (OSError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def matches(filename, key):
    """Whether a claim recorded under key is this file's.

    print-now claims the uploaded name (X.gcode.3mf); the printer reports the path it runs, which
    for a ZMod 3MF is 3mf_print/X.gcode. Matching only the basename missed that and posted a
    second "Print started" beside the intake's (2026-10-31, Print #64).
    """
    from ..core.launch_state import same_remote
    name = str(filename or "")
    return key == Path(name).name or same_remote(name, key) or same_remote(Path(name).name, key)


def claim_entries(claims, printer_id=None):
    """(printer_id or None, remote, ts) for each timestamped claim in a claims file, either shape.

    With a printer_id, only that printer's claims, then the unnamed ones (a single-printer
    install's, and old files'); another printer's claim is never this printer's start.
    """
    legacy = claims.get(PRINTERS_KEY)
    legacy = legacy if isinstance(legacy, dict) else {}
    named = claims.get(BY_PRINTER_KEY)
    rows = [(str(legacy[key]) if legacy.get(key) else None, key, ts) for key, ts in claims.items()]
    if isinstance(named, dict):
        rows += [(str(pid), key, ts) for pid, by_name in named.items() if isinstance(by_name, dict)
                 for key, ts in by_name.items()]
    rows = [row for row in rows if isinstance(row[2], (int, float))]
    if not printer_id:
        return rows
    return ([row for row in rows if row[0] == str(printer_id)]
            + [row for row in rows if row[0] is None])


def without_claim(claims, filename, printer_id=None, match=matches):
    """The claims file with this file's claim dropped.

    With a printer_id, that printer's own claim, or the unnamed one when it has none;
    without, every claim of the file (the single-printer behavior).
    """
    pid = str(printer_id) if printer_id else None
    hits = [(owner, key) for owner, key, _ts in claim_entries(claims, pid) if match(filename, key)]
    if pid is not None:
        own = [hit for hit in hits if hit[0] == pid]
        hits = own or [hit for hit in hits if hit[0] is None]
    legacy = claims.get(PRINTERS_KEY)
    legacy = legacy if isinstance(legacy, dict) else {}
    top = {key for owner, key in hits if (str(legacy[key]) if legacy.get(key) else None) == owner}
    kept = {key: value for key, value in claims.items() if key not in top and key != BY_PRINTER_KEY}
    if top and PRINTERS_KEY in kept:
        # A dropped old-shape claim takes its owner entry along, so a later unnamed claim of
        # the same name is not read as that printer's.
        kept[PRINTERS_KEY] = {key: pid for key, pid in legacy.items() if key not in top}
        if not kept[PRINTERS_KEY]:
            del kept[PRINTERS_KEY]
    named = claims.get(BY_PRINTER_KEY)
    by_printer = {}
    for owner, by_name in (named.items() if isinstance(named, dict) else ()):
        if isinstance(by_name, dict):
            rest = {key: ts for key, ts in by_name.items() if (str(owner), key) not in hits}
            if rest:
                by_printer[owner] = rest
    if by_printer:
        kept[BY_PRINTER_KEY] = by_printer
    return kept


def start_claim_time(filename, now=None, *, path=None, ttl_s=None, printer_id=None):
    """When print-now claimed this job's start announcement, or None when unclaimed/expired.

    With a printer_id, that printer's claim (an unnamed one when it has none, #2036)."""
    now = time.time() if now is None else now
    live = [(key, ts) for _owner, key, ts in claim_entries(_read(path), printer_id)
            if 0 <= now - ts < _ttl(ttl_s)]
    found = [ts for key, ts in live if matches(filename, key)]
    if not printer_id:
        found = [ts for key, ts in live if key == Path(str(filename or "")).name] + found
    return found[0] if found else None


def start_claimed(filename, now=None, *, path=None, ttl_s=None, printer_id=None):
    """True when model_job.py print-now already owns this job's start announcement."""
    return start_claim_time(filename, now, path=path, ttl_s=ttl_s, printer_id=printer_id) is not None


def claimed_start_filenames(now=None, *, path=None, ttl_s=None, printer_id=None,
                            include_unnamed=True):
    """The unexpired claimed start files, as print-now recorded them (the uploaded names).

    With a printer_id, only that printer's and the unnamed ones (#2036); without
    include_unnamed, only that printer's own (an unnamed claim is the default
    printer's, #2083)."""
    now = time.time() if now is None else now
    return list(dict.fromkeys(key for owner, key, ts in claim_entries(_read(path), printer_id)
                              if 0 <= now - ts < _ttl(ttl_s)
                              and (include_unnamed or owner is not None)))


def claim_printer(filename, *, path=None):
    """The printer id this start was claimed for, or None (unnamed, unknown or unreadable).

    When two printers claimed the same name, the first one recorded."""
    name = str(filename or "")
    owners = [owner for owner, key, _ts in claim_entries(_read(path)) if key == name and owner]
    if owners:
        return owners[0]
    legacy = _read(path).get(PRINTERS_KEY)
    pid = legacy.get(name) if isinstance(legacy, dict) else None
    return str(pid) if pid else None


def release_start_claim(filename, *, path=None, printer_id=None):
    """Drop this file's start claim (the listener's counterpart of model_job's release).

    Matching follows start_claim_time: print-now claims the uploaded name, the printer
    reports its own path for the same file. With a printer_id, only that printer's claim
    (or an unnamed one) goes; another printer's claim of the same name stays (#2036)."""
    # print-now's claims and every listener's releases rewrite this one file, so the read,
    # change and write hold the shared state-file lock print-now takes for its claims (#2036).
    try:
        with state_file.locked(_path(path)):
            claims = _read(path)
            if not claims:
                return
            kept = without_claim(claims, filename, printer_id)
            if kept != claims:
                state_file.write_atomic(_path(path), kept, indent=None)
    except OSError:
        __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)


# A claimed start that never became a print: print_stats reads standby/error with both heater
# targets at 0, sustained this long, before the listener calls it abandoned (#836). Shorter
# cold reads are just the gap between the start card and warmup.
ABANDONED_START_COLD_S = 60.0


class AbandonedStartWatch:
    """Tracks claimed starts that have not become prints, one cold window per claimed file.

    Pure observation in, one decision out: `observe` returns True exactly once per claim for
    a claimed file whose printer reads standby/error with both heater targets at 0 for
    ABANDONED_START_COLD_S. Each outstanding claim keeps its own window: the poll feeds every
    claim the same printer read (an empty reported filename matches them all), and one claim's
    reads must never reset another claim's window (#848 — with a single shared window, two
    outstanding claims alternately reset each other and neither was ever reported). Any
    heater target or an unreadable target restarts that claim's window only — neither is
    evidence a start was abandoned. A printing/paused read settles the claim for good: that
    start took, so its later idle reads (complete, then standby with cold heaters once the
    printer resets) are a finished print's story, not an abandoned start's (#1282: the old
    code dropped the window on the printing read, so the next cold read opened a fresh one
    and a print that ran to completion was reported as "never became a print"). `claimed_at`
    is the claim's own timestamp: a re-claim of the same file (a reprint) carries a new one
    and starts a fresh window. `retire` drops a claim the poll has released, and `retain`
    drops windows for claims that are no longer outstanding, so a later claim of the same
    file always starts a fresh window.
    """

    def __init__(self):
        # filename -> {"cold_since": float | None, "announced": bool, "took": bool,
        #              "claimed_at": float | None}
        self._claims = {}

    def observe(self, filename, state, extruder_target, bed_target, now=None, claimed_at=None):
        if not filename:
            return False
        now = time.time() if now is None else now
        claim = self._claims.get(filename)
        if claim is None or (claimed_at is not None and claim["claimed_at"] != claimed_at):
            claim = self._claims[filename] = {"cold_since": None, "announced": False,
                                              "took": False, "claimed_at": claimed_at}
        if state in ("printing", "paused"):
            claim["took"] = True  # this claim's start took: nothing later is an abandoned start
            claim["cold_since"] = None
            return False
        if claim["took"]:
            return False
        cold = (state in ("standby", "error")
                and extruder_target is not None and bed_target is not None
                and float(extruder_target) == 0.0 and float(bed_target) == 0.0)
        if not cold:
            claim["cold_since"] = None
            return False
        if claim["cold_since"] is None:
            claim["cold_since"] = now
            return False
        if not claim["announced"] and now - claim["cold_since"] >= ABANDONED_START_COLD_S:
            claim["announced"] = True
            return True
        return False

    def retire(self, filename):
        """Drop one claim's window (it fired, or its claim was released another way)."""
        self._claims.pop(filename, None)

    def retain(self, filenames):
        """Drop the windows of files that are no longer outstanding claims."""
        outstanding = set(filenames)
        for filename in list(self._claims):
            if filename not in outstanding:
                del self._claims[filename]
