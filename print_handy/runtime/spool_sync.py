# A shelf is a location, not evidence that a lane has been loaded.
"""Spoolman -> printer one-way spool sync and the /spool command logic.

Spoolman is the source of truth. Which spool sits in which slot lives in the
Spoolman extra field ``ph_slot`` (``<printer_id>:<slot>``, #798); ``location``
stays human-readable (`IFS Slot N` / `Shelf`) and is written but never read
as truth, and ``printer_hardware.json``'s ``filament_slots`` is a cache that
:func:`reconcile` rebuilds from Spoolman. The AD5X screen is *told* what
Spoolman says, through the Z-Mod `CHANGE_ZCOLOR SLOT= TYPE= HEX=` macro and
through the Moonraker ``lane_data`` record written on a bind (#791) — on
every family except the multi-tool Creator family, whose ``lane_data``
keys are ``T0``..``T3`` and which gets no IFS-shaped ``laneN`` record in
its namespace (#1304). The
inbound direction — screen-initiated changes read back from ``lane_data``
and converged through :func:`reconcile` — lives in ``lane_data_sync``.

Usage accounting: Moonraker charges extrusion to its active Spoolman spool.
`suspend_usage()` clears that so an unidentified mid-print swap charges no one
until a human says which spool is loaded; `resume_usage()` re-points it.
"""
from __future__ import annotations

import contextlib
import json
import logging
import urllib.error
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from .. import moonraker as _moonraker_transport
from .. import printers
from ..core import filament_color, spool_canon, spoolman_client
from . import _config

PENDING_ENV = "SCREEN_SYNC_PENDING"
MOONRAKER = _config.moonraker_url()
SPOOLMAN = _config.service_url("spoolman_url")
SHELF = "Shelf"
SLOTS = (1, 2, 3, 4)
# Stamped on every spool create_spool makes; the Spoolman new-spool watcher
# reads it to tell Print Handy's own spools from ones added elsewhere (#483).
CREATED_SPOOL_COMMENT = "added from Discord /spool new"

Client = Callable[[str, str, Any], Any]


class SpoolError(RuntimeError):
    """A refused /spool action. Nothing was changed when this is raised before a write."""


# ---------------------------------------------------------------- transports

# _http is the Moonraker transport only. Spoolman never goes through it: spoolman()
# below routes every Spoolman call through core.spoolman_client (#387, #798), and
# tests/pipeline/test_spoolman_wrapper_contract.py fails if _http is given a Spoolman base.
def _http(base: str, method: str, path: str, body: Any = None, timeout: float = 8) -> Any:
    if not base:
        raise SpoolError("the service for this request is not configured "
                         "(services.moonraker_url / services.spoolman_url in config/local.yaml)")
    # Through the one Moonraker transport (#1466), key included. A POST
    # with no body still sends "{}" exactly as before.
    data = {} if (method == "POST" and body is None) else body
    return _moonraker_transport.moonraker_json(base, path, method=method, data=data, timeout=timeout,
                                    headers={"Content-Type": "application/json"})


_SPOOL_GET = re.compile(r"/api/v1/spool/(\d+)")


def _unavailable_error(method: str, path: str, exc: Exception) -> SpoolError:
    """The /spool wording for a Spoolman that did not answer (#839).

    A 404 on a single-spool GET is not an outage: the id is wrong or the
    spool was deleted, so say that. Everything else names Spoolman, the
    configured URL, and the remedy — the raw transport string
    ("HTTP Error 502: Bad Gateway") named none of those.

    "Nothing changed" is promised only for a read: a GET writes nothing.
    A failed write is worded as unconfirmed instead — the request may
    have reached Spoolman before the failure, and a multi-write action
    (a bind patches the new spool before the replaced one, a swap
    patches both spools) may have partly applied, so the operator is
    told to check before retrying rather than told no reconciliation
    is needed.
    """
    match = _SPOOL_GET.fullmatch(path or "")
    if getattr(exc, "status", None) == 404 and str(method).upper() == "GET" and match:
        return SpoolError(f"Spoolman has no spool #{match.group(1)}. "
                          "Check the id with /spool list. Nothing changed")
    remedy = "Check that the Spoolman service is running and that services.spoolman_url points at it."
    # Never post credentials embedded in the URL (user:pass@host) to chat.
    where = f" at {re.sub(r'//[^/@]*@', '//', str(SPOOLMAN))}" if SPOOLMAN else ""
    if str(method).upper() == "GET":
        return SpoolError(f"Spoolman did not answer{where} ({exc}). Nothing changed. {remedy}")
    return SpoolError(f"Spoolman did not answer{where} ({exc}). This change may have partly "
                      "applied in Spoolman — check /spool list or run /spool sync before "
                      f"trying again. {remedy}")


def spoolman(method: str, path: str, body: Any = None) -> Any:
    """The /spool command layer's Spoolman transport: the one wrapper (#387).

    An unavailable Spoolman surfaces as SpoolError, this module's contract
    for a refused /spool action — the operator asked for a Spoolman
    operation, so the failure is reported, never swallowed.
    """
    try:
        return spoolman_client.request(method, path, body, base_url=SPOOLMAN, timeout=8)
    except spoolman_client.SpoolmanUnavailable as exc:
        raise _unavailable_error(method, path, exc) from exc


def moonraker(method: str, path: str, body: Any = None, timeout: float | None = None) -> Any:
    # The default stays read-sized (15s); a caller whose request Moonraker
    # answers only after long work (the firmware upgrade POST) passes an
    # upgrade-sized timeout instead.
    return _http(MOONRAKER, method, path, body, timeout=15 if timeout is None else timeout)


def moonraker_for(printer_id: str | None) -> Client:
    """A Moonraker client bound to one roster printer's Moonraker (#335); the configured one when no printer is named."""
    if not printer_id:
        return moonraker
    from print_handy import settings
    base = str(settings.view_for(printer_id)["services"]["moonraker_url"])

    def call(method: str, path: str, body: Any = None, timeout: float | None = None) -> Any:
        return _http(base, method, path, body, timeout=15 if timeout is None else timeout)

    return call


# ---------------------------------------------------------------- state file

def _hardware_path(path: Path | None = None, printer_id: str | None = None) -> Path:
    """The hardware record: an explicit path, else printer_state's one resolver (#334, #1817)."""
    if path is not None:
        return Path(path)
    from ..core import printer_state
    return printer_state.state_path(printer_id)


def load_state(path: Path | None = None, *, printer_id: str | None = None) -> dict[str, Any]:
    if path is None:
        # The resolved record: printer_state.load applies the load fix-ups
        # and refuses a record still stranded at the pre-2.4 root.
        from ..core import printer_state
        return printer_state.load(printer_id)
    state = json.loads(Path(path).read_text())
    # Same load fix-ups as printer_state.load: adopt the pre-#672 slot-map key,
    # then backfill slot color codes (a slot with no color code gets one from
    # its name; a valid hex is never touched).
    filament_color.adopt_renamed_slots_key(state)
    filament_color.fill_missing_slot_hexes(state)
    return state


def save_state(state: dict[str, Any], path: Path | None = None, *, printer_id: str | None = None) -> None:
    from ..core import printer_state
    printer_state.atomic_write_json(_hardware_path(path, printer_id), state)


def _load_required_state(path: Path | None, printer_id: str | None) -> dict[str, Any]:
    """A slot mutation may never invent the rest of a missing hardware record."""
    from ..state_layout import StrandedStateError
    try:
        return load_state(path, printer_id=printer_id)
    except StrandedStateError:
        raise
    except FileNotFoundError:
        raise SpoolError("No printer hardware record is available. Restore or initialize it "
                         "before changing slot assignments. Nothing changed") from None


def _hw_locked(fn):
    """Run a hardware-record read-modify-write under the record's interprocess lock."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        from ..core import printer_state
        target = _hardware_path(kwargs.get("state_path"), kwargs.get("printer_id"))
        with printer_state.hardware_lock(path=target):
            return fn(*args, **kwargs)
    return wrapper


def _loaded_spool_ids(state: dict[str, Any]) -> set[int]:
    """Every spool id a hardware record says is loaded: the active spool and the IFS slots."""
    ids = set()
    active = (state.get("spool") or {}).get("spoolman_id")
    if active is not None:
        ids.add(int(active))
    for rec in (state.get("filament_slots") or {}).values():
        sid = (rec or {}).get("spoolman_id")
        if sid is not None:
            ids.add(int(sid))
    return ids


class SpoolBusy(SpoolError):
    """Another printer's change holds the spool."""


def _printers_dir(target: Path) -> Path:
    """The folder of per-printer records a hardware record belongs with (spool_loaded_elsewhere)."""
    return target.parent.parent if target.parent.parent.name == "printers" else target.parent / "printers"


def _claim_folder(state_path: Path | None, printer_id: str | None) -> Path:
    return _printers_dir(_hardware_path(state_path, printer_id)).parent / "spool-claims"


def _claim_marks(state_path: Path | None, printer_id: str | None) -> dict[int, int]:
    """{spool id: when this install last finished changing who holds it}, for every spool ever changed."""
    marks = {}
    for path in _claim_folder(state_path, printer_id).glob("*.changed"):
        if path.stem.isdigit():
            marks[int(path.stem)] = path.stat().st_mtime_ns
    return marks


def _mark_claims(spool_ids: Any, state_path: Path | None, printer_id: str | None) -> None:
    """Record that these spools changed hands, so a Spoolman list read earlier is known to be old.

    Called while they are held (_spool_claims), after the record is saved.
    """
    for spool_id in spool_ids:
        path = _claim_folder(state_path, printer_id) / f"{spool_id}.changed"
        path.touch()
        now = max(time.time_ns(), path.stat().st_mtime_ns + 1)
        os.utime(path, ns=(now, now))


@contextlib.contextmanager
def _spool_claims(*spool_ids: Any, state_path: Path | None = None, printer_id: str | None = None,
                  timeout: float = 30.0, changes: bool = True):
    """Hold these spools against every other printer of this install, from the check to the save (#2230).

    A hardware record's lock covers one printer. Two printers loading the
    same spool at once each held their own, both found it loaded nowhere
    else, and both recorded it. The lock is one file per spool, so printers
    changing different spools never wait for each other. Several spools are
    taken in id order. Raises SpoolBusy when another change keeps a spool
    longer than ``timeout`` seconds. ``changes=False`` only looks: the
    spools are not marked as changed (_mark_claims) at the end.
    """
    from ..core import printer_state
    folder = _claim_folder(state_path, printer_id)
    spools = sorted({int(sid) for sid in spool_ids if sid is not None})
    with contextlib.ExitStack() as held:
        for spool_id in spools:
            try:
                held.enter_context(printer_state.hardware_lock(path=folder / str(spool_id), timeout=timeout))
            except TimeoutError:
                raise SpoolBusy(f"spool #{spool_id} is being changed for another printer right now. "
                                "Nothing changed; try again in a minute") from None
        try:
            yield
        finally:
            if changes:
                _mark_claims(spools, state_path, printer_id)


def _claims_its_spool(fn):
    """Run a bind holding its spool (_spool_claims)."""
    import functools

    @functools.wraps(fn)
    def wrapper(slot, spool_id, **kwargs):
        with _spool_claims(spool_id, state_path=kwargs.get("state_path"), printer_id=kwargs.get("printer_id")):
            return fn(slot, spool_id, **kwargs)
    return wrapper


def spool_loaded_elsewhere(spool_id: int, *, state_path: Path | None = None,
                           printer_id: str | None = None) -> str | None:
    """The id of another printer whose record already loads this spool, or None (#334).

    One physical spool sits on one printer. The scan covers every per-printer
    record under the state root the target record sits in, excluding the
    target printer's own record: <state>/printers/<id>/printer_hardware.json
    scans <state>/printers/, and an explicit record anywhere else scans the
    printers/ folder beside it (as before 2.4), never a different configured root.
    Best-effort: a record that cannot be read proves nothing and is skipped.
    """
    target = _hardware_path(state_path, printer_id)
    printers_dir = _printers_dir(target)
    for candidate in sorted(printers_dir.glob("*/printer_hardware.json")):
        if candidate == target:
            continue
        try:
            other = json.loads(candidate.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(other, dict):
            filament_color.adopt_renamed_slots_key(other)
        if isinstance(other, dict) and int(spool_id) in _loaded_spool_ids(other):
            return candidate.parent.name
    return None


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- mapping

def screen_hex(value: Any) -> str | None:
    """``RRGGBB`` for one hex color in any form filament_color.parse_hex reads, else None."""
    return filament_color.normalize_hex(value)


def screen_command(slot: int, material: str, hex_code: str, adapter=None) -> str:
    """CHANGE_ZCOLOR line for the printer screen; the printer's adapter builds it."""
    return (adapter or printers.current()).screen_command(slot, material, hex_code)


def screen_fallback_note(material: str, adapter=None) -> str | None:
    """'screen shows ABS for ASA' when the screen label is a stand-in for the material, else None (#798).

    Purely informational, so any failure to work it out reads as no note.
    """
    try:
        note = (adapter or printers.current()).screen_fallback_note(material)
    except Exception:
        return None
    return note if isinstance(note, str) and note else None


def _printer_adapter(printer_id: str | None):
    """One roster entry's adapter bound to its own settings view (#335); None when no printer is named."""
    if not printer_id:
        return None
    from print_handy import settings
    return printers.get(settings.by_id(printer_id)["model"], settings.view_for(printer_id))


def _lane_write_adapter(printer_id: str | None):
    """The adapter a ``lane_data`` write would be for, or None when unresolvable.

    An adapter that cannot be resolved keeps the #791 behavior everywhere
    it is consulted (the record is written), as on every family before
    the family skips existed.
    """
    try:
        return _printer_adapter(printer_id) if printer_id else printers.current()
    except Exception:
        return None


def _toolhead_lane_namespace(printer_id: str | None) -> bool:
    """True when the printer is the multi-tool (Creator) family, whose ``lane_data`` keys are ``T0``..``T3`` (#1304).

    Only that family skips the IFS-shaped ``laneN`` record on a bind. An
    adapter that cannot be resolved keeps the #791 behavior (the record is
    written), as on every other family.
    """
    return getattr(_lane_write_adapter(printer_id), "multi_tool", False) is True


def _lane_data_write_refusal(printer_id: str | None) -> str | None:
    """The named reason this printer's spool writes refuse ``lane_data``, or None.

    An adapter declares ``lane_data_write_refusal`` when the namespace
    is published by the printer itself and which publisher owns it is
    unverified (the OpenCreator models, #1490 tranche 3): the write is
    refused with that reason, so the bind outcome names why instead of
    the generic family skip.
    """
    refusal = getattr(_lane_write_adapter(printer_id), "lane_data_write_refusal", None)
    return refusal if isinstance(refusal, str) and refusal else None


def _pending_path(pending_path: Path | None, printer_id: str | None) -> Path:
    """The deferred-screen queue for one printer (#335): per-printer, so a queued
    update can never be flushed to another printer's screen. No printer named:
    the default printer's. $SCREEN_SYNC_PENDING, when set, wins."""
    if pending_path is not None:
        return Path(pending_path)
    if os.environ.get(PENDING_ENV):
        return Path(os.environ[PENDING_ENV])
    from ..core import printer_state
    return printer_state.state_root() / "printers" / str(printer_id or printer_state.default_printer_id()) / "screen_sync_pending.json"


# ---------------------------------------------------------------- printer side

def printer_state(mr: Client = moonraker) -> str:
    try:
        res = mr("GET", "/printer/objects/query?print_stats=state", None)
        return str(res["result"]["status"]["print_stats"]["state"])
    except Exception:
        return "unknown"


def push_screen(slot: int, material: str, hex_code: str, *, mr: Client = moonraker,
                pending_path: Path | None = None, adapter=None) -> str:
    """Tell the screen what Spoolman says. Deferred while printing; flushed when idle.

    Returns 'pushed', 'deferred', 'unsupported' (the printer has no screen), or raises SpoolError for unmappable data.
    """
    printer = adapter or printers.current()
    if not printer.multi_slot:
        return "unsupported"  # stock Klipper has no screen to tell
    command = screen_command(slot, material, hex_code, adapter=printer)
    if command is None:
        # A multi_slot adapter with no screen sync (Bambu AMS, #671): the class
        # alone no longer implies a screen, so say "unsupported" instead of
        # queueing or sending an empty command.
        return "unsupported"
    pending = _pending_path(pending_path, None)
    if printer_state(mr) in ("printing", "unknown"):
        queued = _read_json(pending)
        queued[str(slot)] = {"command": command, "queued_at": time.time()}
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(json.dumps(queued, indent=2) + "\n")
        return "deferred"
    res = mr("POST", "/printer/gcode/script?script=" + urllib.parse.quote(command), None)
    if res.get("result") != "ok":
        raise SpoolError(f"printer refused {command}: {res}")
    queued = _read_json(pending)
    if queued.pop(str(slot), None) is not None:
        pending.write_text(json.dumps(queued, indent=2) + "\n")
    return "pushed"


def flush_pending_screen(*, mr: Client = moonraker, pending_path: Path | None = None) -> list[int]:
    """Send screen updates that were deferred during a print. Safe to call often."""
    pending = _pending_path(pending_path, None)
    queued = _read_json(pending)
    if not queued or printer_state(mr) in ("printing", "unknown"):
        return []
    done = []
    for slot, item in sorted(queued.items()):
        res = mr("POST", "/printer/gcode/script?script=" + urllib.parse.quote(item["command"]), None)
        if res.get("result") == "ok":
            done.append(int(slot))
    remaining = {k: v for k, v in queued.items() if int(k) not in done}
    pending.write_text(json.dumps(remaining, indent=2) + "\n")
    return done


# ---------------------------------------------------------------- lane_data (#791)

LANE_DATA_NAMESPACE = "lane_data"
LANE_DATA_PATH = "/server/database/item?namespace=lane_data"


def read_lane_data(mr: Client = moonraker) -> dict[str, Any] | None:
    """The raw Moonraker ``lane_data`` namespace (``laneN`` -> record), or None when unknown.

    The namespace is shared and cooperative: HelixScreen and other writers
    keep one record per IFS lane there. Any failure — Moonraker unreachable,
    the namespace absent, a payload in an unexpected shape — reads as
    unknown (None), never as an empty namespace, so a caller must not
    converge slots toward "unloaded" from a None here.
    """
    try:
        res = mr("GET", LANE_DATA_PATH, None)
    except Exception:
        return None
    if not isinstance(res, dict):
        return None
    result = res.get("result")
    if not isinstance(result, dict):
        return None
    value = result.get("value")
    return value if isinstance(value, dict) else None


def lane_index0(slot: int) -> int:
    """The 0-based inner ``lane`` value for a 1-based slot (#1020 D2).

    THE conversion between the two bases, used in both directions:
    Print Handy writes it into ``lane_data`` records here, and
    :mod:`print_handy.runtime.lane_data_sync` converts back with
    :func:`slot_from_lane_index0` when it normalizes what it reads.
    Slot numbers everywhere else in Print Handy are 1-based; a value
    named ``*_index0`` is the only 0-based form.
    """
    return int(slot) - 1


def slot_from_lane_index0(index0: Any) -> int | None:
    """The 1-based slot for a 0-based inner ``lane`` value, or None.

    The inverse of :func:`lane_index0` (#1020 D2). Booleans, non-numeric
    values and indexes outside the IFS slots read as None (unknown),
    never as a slot.
    """
    if isinstance(index0, bool):
        return None
    if isinstance(index0, str) and index0.strip().isdigit():
        index0 = int(index0.strip())
    if not isinstance(index0, int):
        return None
    slot = index0 + 1
    return slot if slot in SLOTS else None


def build_lane_record(slot: int, spool: dict[str, Any], existing: dict[str, Any] | None = None,
                      *, name: str | None = None, now: float | None = None) -> dict[str, Any]:
    """The ``lane_data`` record Print Handy writes for one bound slot (#791).

    The outer key is ``lane<slot>`` (1-based); the inner ``lane`` field is
    0-based. ``spool_id`` is the Spoolman id. The ``helix_locked_*`` fields
    are written false — Print Handy declares nothing on the user's behalf —
    while every other ``helix_*`` key the screen already keeps on the record
    is preserved untouched.
    """
    slot = int(slot)
    filament = spool.get("filament") or {}
    vendor = filament.get("vendor") or {}
    vendor_id = filament.get("vendor_id") or (vendor.get("id") if isinstance(vendor, dict) else None)
    color = (screen_hex(filament.get("color_hex"))
             or screen_hex(first_hex_of(filament))
             or str(filament.get("name") or "").strip())
    material = str(filament.get("material") or "").strip()
    # The lane name Print Handy writes is the one spool label (#1788 phase B), built from the spool's
    # filament. The callers pass the slot record's own name, which is not the label ("Black PETG" for
    # "High Speed Matte Black PETG"), so it is only the fallback for a filament with nothing to label.
    from ..core import filament_type
    display = filament_type.spool_label(filament) or name
    record: dict[str, Any] = {}
    if isinstance(existing, dict):
        for key, value in existing.items():
            if isinstance(key, str) and key.startswith("helix_") \
                    and key not in ("helix_locked_color", "helix_locked_material"):
                record[key] = value
    record.update({
        "spool_id": int(spool["id"]),
        "spoolman_vendor_id": vendor_id,
        "lane": lane_index0(slot),
        "material": material,
        "color": color,
        "name": display or f"Spool #{spool['id']}",
        "scan_time": int(time.time() if now is None else now),
        "helix_locked_color": False,
        "helix_locked_material": False,
    })
    return record


def write_lane_record(slot: int, spool: dict[str, Any], *, mr: Client = moonraker,
                      name: str | None = None, now: float | None = None) -> dict[str, Any]:
    """Write one slot's ``lane_data`` record through Moonraker's database POST (#791).

    Best effort by the caller: this raises whatever Moonraker raises, and
    ``bind_slot`` turns that into a named "not updated" note rather than
    failing the bind. The ``CHANGE_ZCOLOR`` that clears a stale screen
    override is not sent here — ``push_screen`` already sends it on the
    bind path, beside this write.
    """
    slot = int(slot)
    existing = None
    raw = read_lane_data(mr)
    if isinstance(raw, dict) and isinstance(raw.get(f"lane{slot}"), dict):
        existing = raw[f"lane{slot}"]
    record = build_lane_record(slot, spool, existing, name=name, now=now)
    mr("POST", "/server/database/item",
       {"namespace": LANE_DATA_NAMESPACE, "key": f"lane{slot}", "value": record})
    return record


def build_cleared_lane_record(slot: int, *, now: float | None = None) -> dict[str, Any]:
    """The ``lane_data`` record Print Handy writes for a slot it emptied.

    An explicit empty record, not a deleted key: the watcher reads a
    vanished key beside ZMod's colliding ``orca_lanes`` writer as unknown
    (#852), while an empty screen-shaped record is an unambiguous clear.
    """
    return {"spool_id": None, "lane": lane_index0(slot), "material": "", "color": "",
            "name": "", "scan_time": int(time.time() if now is None else now),
            "helix_locked_color": False, "helix_locked_material": False}


def write_lane_side(slot: int, spool: dict[str, Any] | None, *, mr: Client = moonraker,
                    printer_id: str | None = None, name: str | None = None) -> str:
    """Bring one slot's ``lane_data`` record in step with a Print Handy slot write.

    Every Print Handy write that changes what a slot holds (bind, swap,
    unbind) rewrites the slot's record too, so the namespace never keeps
    naming the spool that left. A record left behind is not harmless: the
    screen rewrites it in place when the next CHANGE_ZCOLOR arrives,
    keeping the old ``spool_id``, and the lane_data watcher then reads it
    as a screen-side load and moves that spool back. Best effort, like the
    screen push: returns "written", "unsupported" (the Creator toolhead
    family keys the namespace T0..T3, #1304), an adapter's named refusal
    (the OpenCreator models, whose namespace is printer-published and
    unverified, #1490) or a named "not updated".
    """
    refusal = _lane_data_write_refusal(printer_id)
    if refusal is not None:
        return refusal
    if _toolhead_lane_namespace(printer_id):
        return "unsupported"
    try:
        if spool is None:
            mr("POST", "/server/database/item",
               {"namespace": LANE_DATA_NAMESPACE, "key": f"lane{int(slot)}",
                "value": build_cleared_lane_record(int(slot))})
        else:
            write_lane_record(slot, spool, mr=mr, name=name)
    except Exception:
        return "not updated — run `/spool sync` to try again"
    return "written"


def _lane_spool_id(mr: Client, slot: int) -> tuple[bool, Any]:
    """(readable, spool_id) of one slot's live ``lane_data`` record."""
    raw = read_lane_data(mr)
    if raw is None:
        return False, None
    rec = raw.get(f"lane{int(slot)}")
    return True, (rec.get("spool_id") if isinstance(rec, dict) else None)


def verify_lane_link(slot: int, spool: dict[str, Any], *, mr: Client = moonraker,
                     name: str | None = None) -> dict[str, Any]:
    """Read the slot's ``lane_data`` record back AFTER the screen command (#1788 replay).

    ``CHANGE_ZCOLOR`` makes the screen rewrite its own record in place and
    it can keep the old ``spool_id`` (the write that came before it is then
    lost), so a write's success says nothing about the link. This reads the
    record, rewrites the one lane key once when it still names another
    spool, and reads again. The namespace is shared and cooperative: only
    ``lane<slot>`` is written (never the whole namespace) and screen-owned
    ``helix_*`` fields are kept by :func:`build_lane_record`.

    Returns ``{"status": ..., "found": spool id or None}`` with status
    ``verified``, ``repaired``, ``stale`` (still names another spool after
    the rewrite) or ``unverified`` (the namespace could not be read).
    """
    want = int(spool["id"])
    try:
        readable, found = _lane_spool_id(mr, slot)
        if not readable:
            return {"status": "unverified", "found": None}
        if found is not None and str(found).isdigit() and int(found) == want:
            return {"status": "verified", "found": want}
        write_lane_record(slot, spool, mr=mr, name=name)
        readable, again = _lane_spool_id(mr, slot)
        if not readable:
            return {"status": "unverified", "found": None}
        if again is not None and str(again).isdigit() and int(again) == want:
            return {"status": "repaired", "found": want}
        return {"status": "stale", "found": again if again is not None else found}
    except Exception:
        # Advisory only: the bind itself is saved; report the link as unverified.
        logging.getLogger(__name__).warning(
            "Could not verify the screen lane link for slot %s", slot, exc_info=True)
        return {"status": "unverified", "found": None}


def lane_catalog_note(slot: int, material: str, mr: Client = moonraker) -> str | None:
    """Advisory when the screen's own catalog entry names another material family.

    ``helix_catalog_id`` / ``helix_product_name`` are screen-owned and kept
    on purpose; Print Handy only reports them (never edits them).
    """
    raw = read_lane_data(mr) or {}
    rec = raw.get(f"lane{int(slot)}")
    if not isinstance(rec, dict):
        return None
    catalog = str(rec.get("helix_product_name") or rec.get("helix_catalog_id") or "").strip()
    wanted = re.sub(r"[^a-z0-9]", "", str(material or "").casefold())
    if not catalog or not wanted:
        return None
    family = re.sub(r"^generic[-_ ]?", "", catalog.casefold())
    family = re.sub(r"[^a-z0-9]", "", family)
    if not family or family.startswith(wanted[:3]) or wanted.startswith(family[:3]):
        return None
    return (f"the screen's own catalog entry for slot {int(slot)} still says {catalog}; "
            f"pick {material} in the screen's material list if you want that to match")


def active_usage_spool(mr: Client = moonraker) -> int | None:
    return (mr("GET", "/server/spoolman/spool_id", None).get("result") or {}).get("spool_id")


def suspend_usage(mr: Client = moonraker) -> int | None:
    """Stop Moonraker charging any spool. Returns the spool that was being charged."""
    prior = active_usage_spool(mr)
    mr("POST", "/server/spoolman/spool_id", {})
    if active_usage_spool(mr) is not None:
        raise SpoolError("Moonraker still reports an active spool after clearing it")
    return prior


MULTISLOT_USAGE_NOTE = ("not moved to one spool: this multi-slot print charges each slot's "
                        "spool when it ends")


def running_multislot_print(mr: Client = moonraker) -> bool:
    """Whether the printer is running (or paused in) a multi-slot print (#1362).

    A multi-slot launch clears Moonraker's active spool and the listener
    charges each slot's launch spool when the print ends
    (multislot_usage.slot_plan). An unreadable printer is not one: the
    caller then behaves as it always did.
    """
    try:
        res = mr("GET", "/printer/objects/query?print_stats=state,filename", None)
        stats = res["result"]["status"]["print_stats"]
        if stats.get("state") not in ("printing", "paused") or not stats.get("filename"):
            return False
        from . import multislot_usage, print_records
        return multislot_usage.slot_plan(print_records.load_context(str(stats["filename"]))) is not None
    except Exception:
        return False


def resume_usage(spool_id: int, mr: Client = moonraker) -> bool:
    """Point Moonraker's usage at the spool, with verified readback. Returns whether it did.

    Never during a multi-slot print (#1362): Moonraker would charge every
    tool's filament to that one spool for the rest of the print, and the
    end charge then charges each slot's launch spool again. The pointer
    stays cleared and False is returned; the end charge covers the print.
    """
    if running_multislot_print(mr):
        return False
    mr("POST", "/server/spoolman/spool_id", {"spool_id": int(spool_id)})
    back = active_usage_spool(mr)
    if back != int(spool_id):
        raise SpoolError(f"Moonraker active spool readback {back!r} != #{spool_id}")
    return True


# ---------------------------------------------------------------- ph_slot (#798)

PH_SLOT_FIELD = "ph_slot"
PH_SLOT_FIELD_NAME = "Print Handy slot"


def _default_printer_id() -> str | None:
    """The default roster printer's id, derived from config like the rest of this module."""
    try:
        return str(_config.cfg()["printers"][0]["id"])
    except Exception:
        return None


def format_ph_slot(printer_id: str, slot: int) -> str:
    """The ``ph_slot`` value naming one slot of one printer: ``<printer_id>:<slot>``."""
    return f"{printer_id}:{int(slot)}"


def _decode_extra_value(raw: Any) -> str | None:
    """One Spoolman extra value as plain text.

    Spoolman stores extra values JSON-encoded (a text value ``ad5x:2`` comes
    back as the string ``'"ad5x:2"'``); decode when quoted, tolerate a raw
    string from a client or a hand edit.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith('"'):
        try:
            decoded = json.loads(text)
        except ValueError:
            decoded = None
        if isinstance(decoded, str):
            text = decoded.strip()
    return text or None


def parse_ph_slot(value: Any) -> tuple[str, int] | None:
    """(printer_id, slot) for a ``ph_slot`` value in any spelling Spoolman returns, else None."""
    text = _decode_extra_value(value)
    if not text:
        return None
    match = re.fullmatch(r"(.+):(\d+)", text)
    if not match:
        return None
    slot = int(match.group(2))
    if slot not in SLOTS:
        return None
    return match.group(1), slot


def spool_ph_slot(spool: dict[str, Any] | None) -> tuple[str, int] | None:
    """The (printer_id, slot) a spool record claims through ``ph_slot``, else None."""
    if not isinstance(spool, dict):
        return None
    extra = spool.get("extra")
    if not isinstance(extra, dict):
        return None
    return parse_ph_slot(extra.get(PH_SLOT_FIELD))


def spool_ph_slot_text(spool: dict[str, Any] | None) -> str | None:
    """The raw ``ph_slot`` text a spool record carries (even an unparseable one), else None."""
    if not isinstance(spool, dict):
        return None
    extra = spool.get("extra")
    if not isinstance(extra, dict):
        return None
    return _decode_extra_value(extra.get(PH_SLOT_FIELD))


def _call_client(client: Any, method: str, path: str, body: Any = None) -> Any:
    """Call a Spoolman client in whichever shape it offers (callable, or an object with ``request``)."""
    if callable(client):
        return client(method, path, body)
    request = getattr(client, "request", None)
    if callable(request):
        return request(method, path, body)
    raise TypeError(f"Spoolman client {client!r} is not callable")


def ensure_ph_slot_field(client: Client = spoolman) -> bool:
    """Create the ``ph_slot`` extra field definition in Spoolman when it is missing (#798).

    Best effort by design: returns True when the field is defined (or was
    just created), False when Spoolman did not answer or the client does not
    speak the field endpoints — and never raises into a caller, so a fake or
    partial client in a test, or a Spoolman without field support, costs
    only the field, never the bind or reconcile that asked.
    """
    try:
        fields = _call_client(client, "GET", "/api/v1/field/spool", None)
    except Exception:
        return False
    if not isinstance(fields, list):
        return False
    if any(isinstance(row, dict) and row.get("key") == PH_SLOT_FIELD for row in fields):
        return True
    try:
        _call_client(client, "POST", f"/api/v1/field/spool/{PH_SLOT_FIELD}",
                     {"name": PH_SLOT_FIELD_NAME, "field_type": "text"})
    except Exception:
        return False
    return True


PH_NICKNAME_FIELD = "ph_nickname"
PH_NICKNAME_FIELD_NAME = "Print Handy nickname"


def ensure_extra_field(client: Client, key: str, name: str) -> bool:
    """Define one text extra field on Spoolman spools when it is missing. Best effort."""
    log = __import__("logging").getLogger(__name__)
    try:
        fields = _call_client(client, "GET", "/api/v1/field/spool", None)
    except Exception:
        log.warning("Spoolman spool field list unavailable; %s field not ensured", key, exc_info=True)
        return False
    if not isinstance(fields, list):
        return False
    if any(isinstance(row, dict) and row.get("key") == key for row in fields):
        return True
    try:
        _call_client(client, "POST", f"/api/v1/field/spool/{key}",
                     {"name": name, "field_type": "text"})
    except Exception:
        log.warning("Spoolman refused to create the %s spool field", key, exc_info=True)
        return False
    return True


def spool_nickname(spool: Any) -> str | None:
    """The per-spool nickname Print Handy stored on this Spoolman spool, if any.

    The filament record's name is shared by every spool of that filament
    type, so a rename of one spool lives here instead (#1515). When the
    record carries no nickname, the local extras store is the fallback:
    an outside Spoolman that will not let Print Handy create the field
    keeps its nicknames there instead (#1536).
    """
    extra = spool.get("extra") if isinstance(spool, dict) else None
    value = _decode_extra_value(extra.get(PH_NICKNAME_FIELD)) if isinstance(extra, dict) else None
    if value:
        return value
    if isinstance(spool, dict) and spool.get("id") is not None:
        try:
            return local_nickname(int(spool["id"]))
        except (TypeError, ValueError):
            return None
    return None


# ------------------------------------------------- local extras store (#1536)
#
# An outside Spoolman is not Print Handy's to reconfigure: it may refuse
# to create the ph_nickname extra field (or refuse extra fields entirely).
# Print Handy's own features must keep working there, so a nickname that
# cannot be stored on the spool is kept in this local JSON store, keyed by
# spool id. It is a fallback only: whenever Spoolman accepts the field,
# the nickname lives on the spool record as before. Shelf and archive
# need no fallback: they use Spoolman's native location / archived
# fields, which an outside Spoolman accepts like the bundled one.

LOCAL_EXTRAS_ENV = "PRINT_HANDY_SPOOL_LOCAL_EXTRAS"
LOCAL_EXTRAS_NAME = "spool_local_extras.json"
_local_extras_cache: tuple[Any, dict[str, Any]] | None = None


def _local_extras_path() -> Path:
    return _config.state_file(LOCAL_EXTRAS_ENV, LOCAL_EXTRAS_NAME)


def _load_local_extras() -> dict[str, Any]:
    global _local_extras_cache
    path = _local_extras_path()
    try:
        stat = path.stat()
        identity: Any = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        identity = None
    if identity is not None and _local_extras_cache is not None and _local_extras_cache[0] == identity:
        return dict(_local_extras_cache[1])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    _local_extras_cache = (identity, data) if identity is not None else None
    return dict(data)


def _save_local_extras(data: dict[str, Any]) -> None:
    global _local_extras_cache
    path = _local_extras_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    _local_extras_cache = None


def local_nickname(spool_id: int) -> str | None:
    """The nickname the local extras store keeps for one spool, if any."""
    entry = _load_local_extras().get(str(int(spool_id)))
    value = entry.get(PH_NICKNAME_FIELD) if isinstance(entry, dict) else None
    return value if isinstance(value, str) and value else None


def _set_local_nickname(spool_id: int, text: str) -> None:
    data = _load_local_extras()
    if text:
        data[str(int(spool_id))] = {PH_NICKNAME_FIELD: text}
    else:
        data.pop(str(int(spool_id)), None)
    _save_local_extras(data)


def _set_ph_slot(client: Client, spool_id: int, value: str | None) -> bool:
    """Write (or, with None, clear) one spool's ``ph_slot``. Best effort: False on any failure."""
    ensure_ph_slot_field(client)
    try:
        _call_client(client, "PATCH", f"/api/v1/spool/{int(spool_id)}",
                     {"extra": {PH_SLOT_FIELD: json.dumps(value) if value is not None else None}})
    except Exception:
        return False
    return True


def _clear_ph_slot_claims(client: Client, printer_id: str, slot: int, *, keep_spool_id: int | None) -> list[int]:
    """Clear the ``ph_slot`` claim on (printer, slot) from every spool except ``keep_spool_id``.

    Best effort: a Spoolman that does not answer the list call leaves the
    claims alone (reconcile names them later); returns the spool ids cleared.
    """
    cleared: list[int] = []
    try:
        rows = _call_client(client, "GET", "/api/v1/spool?allow_archived=true", None)
    except Exception:
        return cleared
    if not isinstance(rows, list):
        return cleared
    for row in rows:
        if not isinstance(row, dict) or row.get("id") is None:
            continue
        if keep_spool_id is not None and int(row["id"]) == int(keep_spool_id):
            continue
        if spool_ph_slot(row) == (printer_id, int(slot)):
            if _set_ph_slot(client, int(row["id"]), None):
                cleared.append(int(row["id"]))
    return cleared


_SLOT_LOCATION = re.compile(r"IFS Slot ([1-4])")


def slot_location(spool: dict[str, Any] | None) -> int | None:
    """The IFS slot a spool's Spoolman ``location`` names ("IFS Slot 3" -> 3), or None (#1888).

    The location is what the bind writes for a loaded spool. It names a
    slot, not a printer, and it is not the assignment (``ph_slot`` is): a
    location can outlive the load it described.
    """
    match = _SLOT_LOCATION.fullmatch(str((spool or {}).get("location") or "").strip())
    return int(match.group(1)) if match else None


def _location_names_slot_it_left(row: dict[str, Any], printer_id: str | None, slot: int, *,
                                 holder: int | None, held: set[int],
                                 state_path: Path | None) -> bool:
    """True when a live spool's location names ``slot`` but nothing says it is still loaded (#1888).

    Not stray: the slot's own spool (``holder``), a spool this printer's
    record holds in any slot (``held``), a spool that claims any slot
    through ``ph_slot`` other than (this printer, ``slot``) — another
    printer's "IFS Slot 3" reads the same — and a spool another printer's
    record loads.
    """
    if not isinstance(row, dict) or row.get("id") is None or row.get("archived"):
        return False
    sid = int(row["id"])
    if sid == holder or sid in held or slot_location(row) != int(slot):
        return False
    claim = spool_ph_slot(row)
    if claim is not None and claim != (printer_id, int(slot)):
        return False
    return spool_loaded_elsewhere(sid, state_path=state_path, printer_id=printer_id) is None


def shelve_slot_leftovers(client: Client, printer_id: str | None, slot: int, *,
                          holder: int | None, held: set[int] | frozenset[int] = frozenset(),
                          state_path: Path | None = None) -> list[int]:
    """Put back on the shelf every spool whose location still names a slot it left (#1888).

    A spool replaced in a slot kept its "IFS Slot N" location whenever the
    write that replaced it only knew the slot's recorded spool or its
    ``ph_slot`` claim (2026-11-21: spool 22 stayed at IFS Slot 3 beside
    spool 24 after a screen-side change). This moves every such spool to
    the shelf, with or without a claim, and clears a claim it still holds
    on this slot. Best effort: a Spoolman that does not answer leaves the
    locations alone (``/spool sync`` names them). Returns the spool ids
    shelved.
    """
    shelved: list[int] = []
    try:
        rows = _call_client(client, "GET", "/api/v1/spool?allow_archived=true", None)
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Could not read Spoolman to shelve spools left at IFS Slot %s: %s", slot, exc)
        return shelved
    if not isinstance(rows, list):
        return shelved
    for row in rows:
        if not _location_names_slot_it_left(row, printer_id, slot, holder=holder, held=set(held),
                                            state_path=state_path):
            continue
        body: dict[str, Any] = {"location": SHELF}
        if printer_id and spool_ph_slot(row) == (printer_id, int(slot)):
            body["extra"] = {PH_SLOT_FIELD: None}
        try:
            _call_client(client, "PATCH", f"/api/v1/spool/{int(row['id'])}", body)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Could not shelve spool #%s left at IFS Slot %s: %s", row["id"], slot, exc)
            continue
        shelved.append(int(row["id"]))
    return shelved


def forget_cached_slot(slot: int, *, state_path: Path | None = None,
                       printer_id: str | None = None) -> None:
    """Drop one slot from the local cache so a no-claim seed cannot write it back.

    A screen unload clears the Spoolman claim and then reconciles. Seeding
    runs whenever this printer has no claims left, so a stale cache entry
    would be written straight back. Same reason ``unbind_slot`` removes the
    cache record before anything can reconcile.
    """
    from ..core import printer_state
    target = _hardware_path(state_path, printer_id)
    with printer_state.hardware_lock(path=target):
        try:
            state = load_state(state_path, printer_id=printer_id)
        except FileNotFoundError:
            return
        slots = state.get("filament_slots")
        if not isinstance(slots, dict) or str(int(slot)) not in slots:
            return
        slots.pop(str(int(slot)), None)
        save_state(state, state_path, printer_id=printer_id)


# ---------------------------------------------------------------- slot binding

def _slot_record(slot: int, spool: dict[str, Any], old: dict[str, Any] | None, note: str) -> dict[str, Any]:
    filament = spool.get("filament") or {}
    remaining = spool.get("remaining_weight")
    raw_multi = filament.get("multi_color_hexes")
    multi_color = isinstance(raw_multi, str) and "," in raw_multi
    same_spool = (old or {}).get("spoolman_id") == spool.get("id")
    raw_name = str(filament.get("name") or ((old or {}).get("color") if same_spool else None) or "unknown").strip()
    material = str(filament.get("material") or ((old or {}).get("material") if same_spool else None) or "unknown").strip()
    # A trailing material token, or a name that is only that token, is not a color.
    # "Pink PLA" + PLA -> Pink; "PLA" + PLA stays one PLA, not "PLA PLA".
    if material and raw_name.casefold() == material.casefold():
        color = ""
    elif material:
        color = re.sub(rf"\s+{re.escape(material)}$", "", raw_name, flags=re.IGNORECASE).strip()
    else:
        color = raw_name
    display_name = " ".join(x for x in (color, material) if x)
    # An exact material name has no color token. Do not store the material as the color.
    stored_color = color.lower() if color else ((old or {}).get("color") if same_spool else "") or ""
    # A null/invalid Spoolman color is not permission to reuse cached color: that
    # can silently assign another spool's swatch to the physical slot. The
    # color code comes from this spool alone: Spoolman's color_hex, else the
    # first of its multi_color_hexes (a multi-color spool's representative
    # swatch), else its color name, else the neutral default — which
    # hex_source records and chat says out loud. A slot is never left without
    # a code: slicing used to die on exactly that.
    # An invalid color_hex ("0C6283FF" was one, "#abc" still is not six digits
    # to old readers) must not hide a valid multi_color_hexes: resolve() takes
    # them as separate candidates.
    hex_code, hex_source = filament_color.resolve(
        None, spoolman_hex=filament.get("color_hex"), spoolman_multi=raw_multi,
        name=raw_name, material=material, warn_label=f"Spool #{spool.get('id')}")
    return {
        "slot": slot,
        "material": material,
        "color": stored_color,
        "hex": hex_code,
        "hex_source": hex_source,
        "spoolman_id": int(spool["id"]),
        "name": display_name or f"Spool #{spool['id']}",
        "remaining_grams": round(float(remaining), 1) if isinstance(remaining, (int, float)) else None,
        "quantity_status": "spoolman",
        "weight_confidence": "spoolman",
        "physical_color_verified": bool(hex_code),
        "multi_color": multi_color,
        # The blend's full color list rides on the record (#838): the launch
        # color check accepts a screen set to any of these as the same spool,
        # where the representative hex alone would warn or refuse.
        "multi_color_hexes": raw_multi if isinstance(raw_multi, str) and raw_multi.strip() else None,
        "representative_swatch": multi_color,
        "physical_loading_verified": True,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "verification_note": note,
    }


@_hw_locked
@_claims_its_spool
def bind_slot(slot: int, spool_id: int, *, client: Client = spoolman, mr: Client = moonraker,
              state_path: Path | None = None, pending_path: Path | None = None,
              prior_disposition: str = "shelf", note: str = "Bound from Discord /spool",
              push_screen_update: bool = True, printer_id: str | None = None,
              expected_prior_spool_id: int | None = None) -> dict[str, Any]:
    """Make `spool_id` the spool in `slot`, everywhere, with Spoolman winning.

    prior_disposition: 'shelf' puts the replaced spool on the shelf; 'keep' leaves
    its Spoolman record alone (the caller already handled it, e.g. depleted);
    'archive' archives the replaced spool; 'depleted' archives it with 0 g
    left at the 'depleted' location (the runout pattern); 'delete' removes
    the replaced spool's Spoolman record entirely (#512). The guided change
    flow (#475) and the conversational intake (#512) only pass
    archive/depleted/delete after the operator picked that fate on a button.
    `printer_id` binds in that printer's own hardware record (#334) and refuses
    a spool another printer's record already loads.
    `expected_prior_spool_id` is the replaced spool the operator's confirmation
    named: when a flow supplies it, the slot's current mapping is re-checked
    before any write and the bind aborts on a mismatch, so a slot rebound
    while the confirmation was open can never make a disposition — above all
    'delete' — land on a different spool than the one confirmed (#515).
    """
    if prior_disposition not in ("shelf", "keep", "archive", "depleted", "delete"):
        raise SpoolError(f"unknown prior disposition {prior_disposition!r}. Nothing changed")
    slot = int(slot)
    if slot not in SLOTS:
        raise SpoolError(f"slot {slot} is not 1-4")
    spool = client("GET", f"/api/v1/spool/{int(spool_id)}", None)
    if not isinstance(spool, dict) or spool.get("id") is None:
        raise SpoolError(f"Spoolman has no spool #{spool_id}. Check the id with /spool list. Nothing changed")
    if spool.get("archived"):
        raise SpoolError(f"spool #{spool_id} is archived (used up); pick a live one")
    state = load_state(state_path, printer_id=printer_id)
    slots = state.setdefault("filament_slots", {})
    for key, rec in slots.items():
        if str(key) != str(slot) and (rec or {}).get("spoolman_id") == int(spool_id):
            raise SpoolError(f"spool #{spool_id} is already mapped to slot {key}. Move that slot first. Nothing changed")
    elsewhere = spool_loaded_elsewhere(int(spool_id), state_path=state_path, printer_id=printer_id)
    if elsewhere is not None:
        raise SpoolError(f"spool #{spool_id} is already loaded on {elsewhere}. "
                         "One spool cannot be loaded on two printers. Nothing changed")
    old = slots.get(str(slot)) or {}
    prior = old.get("spoolman_id")
    if expected_prior_spool_id is not None and \
            int(prior or 0) != int(expected_prior_spool_id):
        actual = f"spool #{prior}" if prior else "no spool"
        raise SpoolError(f"slot {slot} was expected to hold spool "
                         f"#{int(expected_prior_spool_id)} (the spool in the confirmation), "
                         f"but it now holds {actual}. Nothing changed — the confirmed "
                         "spool was not touched. Start the change again")
    # The ph_slot identity this bind writes (#798): the named printer, else
    # the default roster printer derived from config. No derivable printer
    # means no ph_slot writes — a value is never invented.
    effective_printer = printer_id or _default_printer_id()
    _prior_cache: dict[str, Any] = {}

    def prior_record() -> dict[str, Any]:
        """The replaced spool's Spoolman record, best effort ({} when it cannot be read)."""
        if "rec" not in _prior_cache:
            try:
                got = client("GET", f"/api/v1/spool/{int(prior)}", None)
            except Exception:
                got = None
            _prior_cache["rec"] = got if isinstance(got, dict) else {}
        return _prior_cache["rec"]

    def prior_claims_slot() -> bool:
        """True when the replaced spool still claims this slot through ph_slot."""
        return bool(effective_printer) and \
            spool_ph_slot(prior_record()) == (effective_printer, slot)

    client("PATCH", f"/api/v1/spool/{int(spool_id)}", {"location": f"IFS Slot {slot}"})
    if effective_printer:
        # Spoolman is the source of truth for the assignment: the new spool
        # claims the slot, and any stale claim by another spool for the same
        # printer:slot is cleared. Both are best effort — the location write
        # above is the bind's contract, and reconcile repairs a missed claim.
        _set_ph_slot(client, int(spool_id), format_ph_slot(effective_printer, slot))
        _clear_ph_slot_claims(client, effective_printer, slot, keep_spool_id=int(spool_id))
    if prior and int(prior) != int(spool_id) and prior_disposition == "shelf":
        prior_rec = prior_record()
        if isinstance(prior_rec, dict) and not prior_rec.get("archived") and \
                str(prior_rec.get("location") or "") in ("", f"IFS Slot {slot}"):
            body: dict[str, Any] = {"location": SHELF}
            if prior_claims_slot():
                body["extra"] = {PH_SLOT_FIELD: None}
            client("PATCH", f"/api/v1/spool/{int(prior)}", body)
        elif prior_claims_slot():
            _set_ph_slot(client, int(prior), None)
    if prior and int(prior) != int(spool_id) and prior_disposition == "archive":
        # The operator picked this fate in the guided change flow (#475):
        # the old spool leaves the live inventory, its record kept. An
        # archived spool must not keep claiming the slot (#798), so a claim
        # it holds is cleared in the same write.
        body = {"archived": True}
        if prior_claims_slot():
            body["extra"] = {PH_SLOT_FIELD: None}
        client("PATCH", f"/api/v1/spool/{int(prior)}", body)
    if prior and int(prior) != int(spool_id) and prior_disposition == "depleted":
        # Same shape as the runout pattern: archived, 0 g left, depleted.
        body = {"archived": True, "remaining_weight": 0, "location": "depleted"}
        if prior_claims_slot():
            body["extra"] = {PH_SLOT_FIELD: None}
        client("PATCH", f"/api/v1/spool/{int(prior)}", body)
    # The operator explicitly picked Delete for the replaced spool (#512):
    # its Spoolman record is removed, not archived. This is the one
    # destructive disposition, so no flow passes it by default. It runs
    # after the screen lane step below (#1885): a lane still naming the
    # spool must be relinked first, or the spool is archived instead.
    delete_prior = bool(prior) and int(prior) != int(spool_id) and prior_disposition == "delete"
    delete_prior_claims = delete_prior and prior_claims_slot()
    if prior and int(prior) != int(spool_id) and prior_disposition == "keep":
        # The caller already handled the replaced spool's fate; its ph_slot
        # claim on this slot is still Print Handy's to clear (#798).
        if prior_claims_slot():
            _set_ph_slot(client, int(prior), None)
    # Any other spool whose location still names this slot goes back on the
    # shelf (#1888): the prior spool above is only the one the record knew.
    held = {int(rec["spoolman_id"]) for key, rec in slots.items()
            if str(key) != str(slot) and isinstance(rec, dict) and rec.get("spoolman_id") is not None}
    if prior:
        held.add(int(prior))  # the replaced spool's fate is the disposition's, above
    shelve_slot_leftovers(client, effective_printer, slot, holder=int(spool_id), held=held,
                          state_path=state_path)
    record = _slot_record(slot, spool, old, note)
    slots[str(slot)] = record
    if (state.get("spool") or {}).get("spoolman_id") == prior and prior is not None:
        # The live hardware check compares this name with Spoolman: carry the new spool's facts,
        # not just its id, or a swapped spool reads as "Spoolman #7 is 'Coffee PLA+', state says 'Pink PLA'".
        filament = spool.get("filament") or {}
        old_spool = state["spool"]
        state["spool"] = {**old_spool, "spoolman_id": int(spool_id),
                          "name": filament.get("name") or old_spool.get("name"),
                          "material": filament.get("material") or old_spool.get("material"),
                          "density": filament.get("density") or old_spool.get("density"),
                          "diameter_mm": filament.get("diameter") or old_spool.get("diameter_mm")}
        # temps_c belonged to the previous spool: mark it so slicing resolves this one's (#692).
        state["temperature_resolution"] = {"source": "spool changed by slot sync; resolved per slice"}
    save_state(state, state_path, printer_id=printer_id)
    # The operator named the slot's spool: an open lane question is answered (#2186).
    _settle_lane_conflict_quietly(printer_id, slot, state_path)
    usage = "unchanged"
    try:
        if prior is not None and active_usage_spool(mr) == prior and int(prior) != int(spool_id):
            usage = (f"now charged to #{spool_id}" if resume_usage(int(spool_id), mr) is not False
                     else MULTISLOT_USAGE_NOTE)
    except Exception as exc:
        usage = "not updated — the spool change itself is saved; run `/spool sync` to fix the charging"
    lane_data = "not requested"
    lane_link: dict[str, Any] | None = None
    lane_note: str | None = None
    if push_screen_update:
        # The lane_data side of the screen converge (#791): write this
        # slot's record before the CHANGE_ZCOLOR push_screen sends below
        # (the gcode itself is not duplicated here). The Creator toolhead
        # family is skipped (its namespace is keyed T0..T3, #1304); a
        # Moonraker database failure names itself and never fails the bind.
        lane_data = write_lane_side(slot, spool, mr=mr, printer_id=printer_id,
                                    name=record["name"])
        try:
            if printer_id:
                screen = push_screen(slot, record["material"], record["hex"], mr=mr,
                                     pending_path=_pending_path(pending_path, printer_id),
                                     adapter=_printer_adapter(printer_id))
            else:
                screen = push_screen(slot, record["material"], record["hex"], mr=mr, pending_path=pending_path)
        except Exception as exc:
            screen = "not updated — run `/spool sync` to try again"
        if lane_data == "written" and screen == "pushed":
            lane_link = verify_lane_link(slot, spool, mr=mr, name=record["name"])
        if lane_data == "written":
            lane_note = lane_catalog_note(slot, record["material"], mr)
    else:
        screen = "not requested"
    screen_note = (screen_fallback_note(record["material"], _printer_adapter(printer_id))
                   if screen in ("pushed", "deferred") else None)
    disposition, disposition_note = prior_disposition, None
    if delete_prior:
        disposition, disposition_note = _delete_replaced_spool(
            slot, int(prior), spool, client=client, mr=mr, printer_id=printer_id,
            name=record["name"], clear_claim=delete_prior_claims)
    return {"slot": slot, "spool_id": int(spool_id), "prior_spool_id": prior, "record": record,
            "screen": screen, "screen_note": screen_note, "usage": usage,
            "lane_data": lane_data, "lane_link": lane_link, "lane_note": lane_note,
            "prior_disposition": disposition, "prior_disposition_note": disposition_note}


def _lane_keys_naming(mr: Client, spool_id: int) -> list[str] | None:
    """The ``lane_data`` keys whose record names ``spool_id``; None when the namespace is unreadable."""
    raw = read_lane_data(mr)
    if raw is None:
        return None
    return sorted(str(key) for key, rec in raw.items()
                  if isinstance(rec, dict) and str(rec.get("spool_id")) == str(int(spool_id)))


def _delete_replaced_spool(slot: int, prior: int, spool: dict[str, Any], *, client: Client,
                           mr: Client, printer_id: str | None, name: str | None,
                           clear_claim: bool) -> tuple[str, str | None]:
    """Delete the spool a bind replaced, never while a screen lane still names it (#1885).

    HelixScreen keeps its own copy of each lane and writes it back on the
    next screen command, so a lane naming a deleted spool points at nothing
    and every later poll asks about it (2026-11-21: lane 3 kept naming the
    deleted spool for 44 hours). Before the DELETE, this slot's lane is
    rewritten to the new spool when it still names the old one, and the
    namespace is read again. When any lane still names it, the spool is
    archived instead (its record kept, the slot claim cleared) and the
    returned note says why. A printer whose ``lane_data`` Print Handy does
    not write, or an unreadable namespace (no screen publishes one), keeps
    the plain delete. Returns (the disposition that happened, a note or None).
    """
    if _lane_data_write_refusal(printer_id) is None and not _toolhead_lane_namespace(printer_id):
        keys = _lane_keys_naming(mr, prior)
        if keys and f"lane{int(slot)}" in keys:
            try:
                write_lane_record(slot, spool, mr=mr, name=name)
            except Exception:
                logging.getLogger(__name__).warning(
                    "Could not relink screen lane %s before deleting spool #%s", slot, prior,
                    exc_info=True)
            reread = _lane_keys_naming(mr, prior)
            # A lane was seen naming the spool: a reread that cannot be read
            # proves nothing, so it is treated as still naming it (archive).
            keys = [f"lane{int(slot)}"] if reread is None else reread
        if keys:
            body: dict[str, Any] = {"archived": True}
            if clear_claim:
                body["extra"] = {PH_SLOT_FIELD: None}
            client("PATCH", f"/api/v1/spool/{int(prior)}", body)
            where = ", ".join(f"`{key}`" for key in keys)
            return "archive", (f"Spool #{prior} was archived instead of deleted: the screen's "
                               f"lane record {where} still names it, and deleting it would leave "
                               "that lane linked to nothing. Run `/spool sync` to relink the "
                               "lane, then delete the spool in Spoolman if you still want it gone.")
    client("DELETE", f"/api/v1/spool/{int(prior)}", None)
    return "delete", None


@_hw_locked
def unbind_slot(slot: int, *, client: Client = spoolman, mr: Client = moonraker,
                state_path: Path | None = None, pending_path: Path | None = None,
                printer_id: str | None = None,
                note: str = "Unbound from the Web UI spools page") -> dict[str, Any]:
    """Remove the spool in `slot`, everywhere, with Spoolman winning (#789).

    The unassign primitive the chat flows never needed (Discord changes a
    slot's spool; it never empties one): the spool's ``ph_slot`` claim is
    cleared and its location set to the shelf — the same two writes
    bind_slot makes for a replaced spool with the 'shelf' disposition —
    and the slot's record is removed from the local cache. That is the
    reconcile-consistent shape: Spoolman (``ph_slot``) is the source of
    truth, so the next reconcile rebuild keeps the slot empty, and the
    cache removal happens first so a reconcile that finds no claim for
    this printer cannot seed the assignment back from the stale cache.

    The spool the slot holds is read from the cache AND from Spoolman's
    claims for this printer and slot; when they name different spools the
    unassign refuses and names the conflict (run the sync first) instead
    of picking one. When the removed spool is also the record's active
    spool, that reference is cleared too (it is part of what "loaded"
    means), and Moonraker's charging pointer is suspended if it was
    charging the removed spool.
    """
    slot = int(slot)
    if slot not in SLOTS:
        raise SpoolError(f"slot {slot} is not 1-4")
    state = _load_required_state(state_path, printer_id)
    slots = state.setdefault("filament_slots", {})
    old = slots.get(str(slot)) or {}
    cached_id = old.get("spoolman_id")
    effective_printer = printer_id or _default_printer_id()
    claimed_ids: set[int] = set()
    spool_row: dict[str, Any] | None = None
    if effective_printer:
        try:
            rows = _call_client(client, "GET", "/api/v1/spool?allow_archived=true", None)
        except Exception:
            rows = None
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and row.get("id") is not None \
                        and spool_ph_slot(row) == (effective_printer, slot):
                    claimed_ids.add(int(row["id"]))
                    if cached_id is not None and int(row["id"]) == int(cached_id):
                        spool_row = row
    named = {int(cached_id)} if cached_id is not None else set()
    named |= claimed_ids
    if not named:
        raise SpoolError(f"slot {slot} has no spool assigned. Nothing changed")
    if len(named) > 1:
        ids = " and ".join(f"#{sid}" for sid in sorted(named))
        raise SpoolError(f"slot {slot} is claimed by spools {ids} — the local record and "
                         "Spoolman disagree, so nothing was changed. Run the spool sync "
                         "to name the conflict, fix it, and try again")
    spool_id = named.pop()
    if spool_row is None:
        try:
            got = client("GET", f"/api/v1/spool/{spool_id}", None)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Could not read spool #%s to move it from slot %s to the shelf: %s",
                spool_id, slot, exc)
            got = None
        spool_row = got if isinstance(got, dict) else {}
    if spool_row.get("id") is not None:
        body: dict[str, Any] = {"location": SHELF}
        if effective_printer and spool_ph_slot(spool_row) == (effective_printer, slot):
            body["extra"] = {PH_SLOT_FIELD: None}
        client("PATCH", f"/api/v1/spool/{spool_id}", body)
    slots.pop(str(slot), None)
    # The active-spool record is part of "loaded": leaving it naming the
    # removed spool would keep that spool classified as loaded forever
    # (_loaded_spool_ids includes it), blocking its use on another printer
    # and making the usage pointer look correct when it points at a
    # shelved spool. Clear the reference, and stop Moonraker charging the
    # removed spool — the same suspension an unidentified swap uses.
    usage = "unchanged"
    if (state.get("spool") or {}).get("spoolman_id") == spool_id:
        state["spool"] = {}
        try:
            if active_usage_spool(mr) == spool_id:
                suspend_usage(mr)
                usage = f"charging stopped: spool #{spool_id} is no longer loaded"
        except Exception:
            usage = ("not updated — the unassign itself is saved; run `/spool sync` "
                     "to fix the charging")
    save_state(state, state_path, printer_id=printer_id)
    _settle_lane_conflict_quietly(printer_id, slot, state_path)  # the slot is decided (#2186)
    # The slot's lane record is cleared with it: left naming the removed
    # spool, the next screen rewrite of that record would read to the
    # lane_data watcher as the spool being loaded back into this slot.
    lane_data = write_lane_side(slot, None, mr=mr, printer_id=printer_id)
    return {"slot": slot, "spool_id": spool_id, "record": old or None,
            "usage": usage, "note": note, "lane_data": lane_data}


def unbind_text(result: dict[str, Any]) -> str:
    return (f"Slot {result['slot']} no longer holds spool #{result['spool_id']}; "
            f"spool #{result['spool_id']} is on the shelf.")


@_hw_locked
def swap_slots(slot_a: int, slot_b: int, *, client: Client = spoolman, mr: Client = moonraker,
               state_path: Path | None = None, pending_path: Path | None = None,
               printer_id: str | None = None,
               note: str = "Swapped from the Web UI spools page") -> dict[str, Any]:
    """Swap the spools in two slots, everywhere, with Spoolman winning (#789).

    Two bind_slot calls cannot do this (each refuses a spool that is
    already mapped to the other slot), so the swap writes both sides
    itself in bind_slot's shape: each spool's location and ``ph_slot``
    claim move to its new slot, stale claims for the two slots are
    cleared, both cache records are rebuilt from the Spoolman records
    through _slot_record, and both screens are pushed through
    push_screen (which defers while printing, as a bind does). One side
    may be empty: the swap is then a move. Both empty refuses. A spool
    Spoolman no longer has, or an archived one, refuses by name before
    any write, as a bind does.
    """
    slot_a, slot_b = int(slot_a), int(slot_b)
    for slot in (slot_a, slot_b):
        if slot not in SLOTS:
            raise SpoolError(f"slot {slot} is not 1-4")
    if slot_a == slot_b:
        raise SpoolError(f"slot {slot_a} cannot be swapped with itself. Nothing changed")
    state = _load_required_state(state_path, printer_id)
    slots = state.setdefault("filament_slots", {})
    old_a = slots.get(str(slot_a)) or {}
    old_b = slots.get(str(slot_b)) or {}
    id_a, id_b = old_a.get("spoolman_id"), old_b.get("spoolman_id")
    effective_printer = printer_id or _default_printer_id()
    if effective_printer:
        # Validate against Spoolman's current claims before any write, as
        # unbind_slot does: the cache may be stale (the picker shows
        # Spoolman's claims), and swapping only the cached ids could move
        # a spool nobody picked and clear another spool's legitimate
        # claim. A disagreement refuses by name; a claim the cache has
        # not caught up with is the spool that moves.
        claims: dict[int, set[int]] = {slot_a: set(), slot_b: set()}
        try:
            rows = _call_client(client, "GET", "/api/v1/spool?allow_archived=true", None)
        except Exception:
            rows = None
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict) or row.get("id") is None:
                    continue
                parsed = spool_ph_slot(row)
                if parsed is not None and parsed[0] == effective_printer \
                        and parsed[1] in claims:
                    claims[parsed[1]].add(int(row["id"]))
            resolved: dict[int, int | None] = {}
            for slot, old in ((slot_a, old_a), (slot_b, old_b)):
                named = set(claims[slot])
                if old.get("spoolman_id") is not None:
                    named.add(int(old["spoolman_id"]))
                if len(named) > 1:
                    ids = " and ".join(f"#{sid}" for sid in sorted(named))
                    raise SpoolError(f"slot {slot} is claimed by spools {ids} — the local "
                                     "record and Spoolman disagree, so nothing was changed. "
                                     "Run the spool sync to name the conflict, fix it, "
                                     "and try again")
                resolved[slot] = named.pop() if named else None
            id_a, id_b = resolved[slot_a], resolved[slot_b]
            if id_a is not None and id_a == id_b:
                raise SpoolError(f"spool #{id_a} is claimed by both slot {slot_a} and "
                                 f"slot {slot_b} in Spoolman, so nothing was changed. "
                                 "Run the spool sync to name the conflict, fix it, "
                                 "and try again")
    if id_a is None and id_b is None:
        raise SpoolError(f"slots {slot_a} and {slot_b} are both empty. Nothing changed")
    with _spool_claims(id_a, id_b, state_path=state_path, printer_id=printer_id):
        spools: dict[int, dict[str, Any]] = {}
        for spool_id in (id_a, id_b):
            if spool_id is None:
                continue
            spool = client("GET", f"/api/v1/spool/{int(spool_id)}", None)
            if not isinstance(spool, dict) or spool.get("id") is None:
                raise SpoolError(f"Spoolman has no spool #{spool_id}. Check the id with /spool list. Nothing changed")
            if spool.get("archived"):
                raise SpoolError(f"spool #{spool_id} is archived (used up); pick a live one")
            elsewhere = spool_loaded_elsewhere(int(spool_id), state_path=state_path,
                                               printer_id=printer_id)
            if elsewhere is not None:
                raise SpoolError(f"spool #{spool_id} is already loaded on {elsewhere}. "
                                 "One spool cannot be loaded on two printers. Nothing changed")
            spools[int(spool_id)] = spool
        # (spool now in slot_a, spool now in slot_b) is (id_b, id_a).
        moves = ((slot_a, id_b, old_a), (slot_b, id_a, old_b))
        for new_slot, spool_id, _old in moves:
            if spool_id is None:
                continue
            client("PATCH", f"/api/v1/spool/{int(spool_id)}", {"location": f"IFS Slot {new_slot}"})
            if effective_printer:
                _set_ph_slot(client, int(spool_id), format_ph_slot(effective_printer, new_slot))
        if effective_printer:
            for new_slot, spool_id, _old in moves:
                _clear_ph_slot_claims(client, effective_printer, new_slot,
                                      keep_spool_id=int(spool_id) if spool_id is not None else None)
        records: dict[int, dict[str, Any] | None] = {}
        for new_slot, spool_id, old in moves:
            if spool_id is None:
                slots.pop(str(new_slot), None)
                records[new_slot] = None
                continue
            record = _slot_record(new_slot, spools[int(spool_id)], old, note)
            slots[str(new_slot)] = record
            records[new_slot] = record
        save_state(state, state_path, printer_id=printer_id)
    # Both lane records move with the spools, before either screen push:
    # the screen rewrites a slot's record in place on CHANGE_ZCOLOR, and a
    # record still naming the spool that left would read to the lane_data
    # watcher as a screen-side load of that spool, undoing the swap.
    lane_data: dict[int, str] = {}
    for new_slot, spool_id, _old in moves:
        lane_data[new_slot] = write_lane_side(
            new_slot, spools[int(spool_id)] if spool_id is not None else None, mr=mr,
            printer_id=printer_id,
            name=(records[new_slot] or {}).get("name"))
    screens: dict[int, str] = {}
    for new_slot, record in records.items():
        if record is None:
            screens[new_slot] = "not updated: the slot is empty"
            continue
        try:
            if printer_id:
                screens[new_slot] = push_screen(
                    new_slot, record["material"], record["hex"], mr=mr,
                    pending_path=_pending_path(pending_path, printer_id),
                    adapter=_printer_adapter(printer_id))
            else:
                screens[new_slot] = push_screen(new_slot, record["material"], record["hex"],
                                                mr=mr, pending_path=pending_path)
        except Exception:
            screens[new_slot] = "not updated — run `/spool sync` to try again"
    return {"slot_a": slot_a, "slot_b": slot_b,
            "spool_in_a": int(id_b) if id_b is not None else None,
            "spool_in_b": int(id_a) if id_a is not None else None,
            "records": records, "screens": screens, "lane_data": lane_data}


def swap_text(result: dict[str, Any]) -> str:
    def held(slot, spool_id):
        return f"slot {slot} holds spool #{spool_id}" if spool_id is not None \
            else f"slot {slot} is empty"
    return (f"Swapped: {held(result['slot_a'], result['spool_in_a'])}; "
            f"{held(result['slot_b'], result['spool_in_b'])}.")


@_hw_locked
def backfill_slot_colors(*, client: Client = spoolman, mr: Client = moonraker,
                          state_path: Path | None = None,
                          printer_id: str | None = None) -> list[dict[str, Any]]:
    """Give every loaded slot a color code from the best source that answers.

    Run at listener startup and on each reconnect, without user action.
    Fallback order: the slot's own valid hex (never overwritten), Spoolman's
    ``color_hex``, the hex the printer reports for the slot (ZMod
    ``zmod_color``), the color name, then the neutral default. A code this
    module derived earlier (``hex_source`` name/default) is upgraded when
    Spoolman or the printer now answers. A Spoolman filament with no color
    gets the slot's code filled in (never replaced). Spoolman and the
    printer are each best effort: one being down only narrows the sources.
    Returns the changes made (slot, hex, source, previous); saves only then.
    """
    path = _hardware_path(state_path, printer_id)
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    state = json.loads(json.dumps(raw))
    # A record written before the #672 rename carries only ifs_slots;
    # adopt it like both state loaders do, or legacy slots never
    # backfill (P2-268). The save below then writes the current name.
    filament_color.adopt_renamed_slots_key(state)
    slots = state.get("filament_slots") or {}
    pending = {str(key): rec for key, rec in slots.items() if isinstance(rec, dict) and rec.get("spoolman_id")
               and (not filament_color.normalize_hex(rec.get("hex"))
                    or rec.get("hex_source") in filament_color.DERIVED_SOURCES)}
    if not pending:
        return []
    spoolman_hexes: dict[Any, str] = {}
    filaments: dict[Any, dict[str, Any]] = {}
    for rec in pending.values():
        try:
            spool = client("GET", f"/api/v1/spool/{int(rec['spoolman_id'])}", None)
        except Exception:
            continue
        filament = (spool or {}).get("filament") or {}
        filaments[rec["spoolman_id"]] = filament
        hx = first_hex_of(filament)
        if hx:
            spoolman_hexes[rec["spoolman_id"]] = hx
    printer_hexes: dict[str, str] = {}
    try:
        reply = mr("GET", "/printer/objects/query?zmod_color", None) or {}
        printer_hexes = filament_color.printer_slot_hexes(
            ((reply.get("result") or {}).get("status") or {}).get("zmod_color"))
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            logging.getLogger(__name__).debug("Optional zmod_color object is unavailable")
        else:
            logging.getLogger(__name__).warning("Could not read optional zmod_color object", exc_info=True)
    except Exception:
        logging.getLogger(__name__).warning("Could not read optional zmod_color object", exc_info=True)
    changes = filament_color.fill_missing_slot_hexes(
        state, spoolman_hexes=spoolman_hexes, printer_hexes=printer_hexes)
    for change in changes:
        # The printer's own hex wins when it reports one (fill_missing_slot_hexes),
        # so the screen already shows this code. Any other source leaves the
        # screen label different from the record, and mapped launch would
        # refuse the slot ("live RGB mapping mismatch"). This runs at listener
        # startup, possibly mid-print, and is not a screen-sync point, so it
        # sends nothing: it flags the slot for the existing screen sync
        # (/spool sync, or the next bind), which defers while printing.
        change["screen"] = ("matches" if filament_color.same_color(printer_hexes.get(change["slot"]), change["hex"])
                            else "needs_sync")
    for change in changes:
        rec = slots.get(change["slot"]) or {}
        filament = filaments.get(rec.get("spoolman_id"))
        if (filament and filament.get("id") is not None and not first_hex_of(filament)
                and change["source"] in ("printer", "name")):
            try:
                client("PATCH", f"/api/v1/filament/{int(filament['id'])}", {"color_hex": change["hex"]})
            except Exception:
                __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    if state != raw:
        save_state(state, state_path, printer_id=printer_id)
    return changes


def set_remaining(spool_id: int, grams: float, *, client: Client = spoolman) -> dict[str, Any]:
    """Correct a spool's grams left in Spoolman (#1374); returns the before and after.

    Spoolman keeps the used weight as initial minus remaining, so the fix
    sticks: later prints subtract from the corrected value. A grams-left
    figure above the spool's starting weight is refused rather than
    silently making the spool heavier than it ever was.
    """
    if isinstance(grams, bool) or not isinstance(grams, (int, float)) or grams != grams or grams < 0:
        raise SpoolError("grams left must be a number of grams, 0 or more. Nothing changed")
    spool = client("GET", f"/api/v1/spool/{int(spool_id)}", None)
    if not isinstance(spool, dict) or spool.get("id") is None:
        raise SpoolError(f"Spoolman has no spool #{spool_id}. Check the id with /spool list. Nothing changed")
    initial = spool.get("initial_weight")
    if isinstance(initial, (int, float)) and not isinstance(initial, bool) and grams > initial:
        raise SpoolError(f"spool #{spool_id} started at {initial:g} g, so it cannot have "
                         f"{grams:g} g left. Nothing changed")
    before = spool.get("remaining_weight")
    client("PATCH", f"/api/v1/spool/{int(spool_id)}", {"remaining_weight": round(float(grams), 2)})
    # The operator's figure is the truth: the end-of-print usage check
    # never rewrites a weight set during the print (#1374).
    from . import multislot_usage
    multislot_usage.note_weight_set(spool_id)
    filament = spool.get("filament") or {}
    return {"spool_id": int(spool_id), "before": before, "after": round(float(grams), 2),
            "archived": bool(spool.get("archived")),
            "label": " ".join(str(filament.get(k) or "").strip() for k in ("name", "material")).strip()}


def _spool_or_refuse(spool_id: int, client: Client) -> dict[str, Any]:
    spool = client("GET", f"/api/v1/spool/{int(spool_id)}", None)
    if not isinstance(spool, dict) or spool.get("id") is None:
        raise SpoolError(f"Spoolman has no spool #{spool_id}. Check the id with /spool list. Nothing changed")
    return spool


def rename_spool(spool_id: int, nickname: str, *, client: Client = spoolman) -> dict[str, Any]:
    """Give one spool its own name (#1515): the per-spool ``ph_nickname``.

    The chat twin of the Web UI rename. Spoolman keeps the name on the
    filament record, which every spool of that filament shares, so the
    nickname lives on the spool's extra field instead. An empty
    nickname clears it and the filament name shows again. When Spoolman
    will not accept the extra field (an outside Spoolman, #1536), the
    nickname is kept in the local extras store instead of refusing;
    the result's "stored" says which happened.
    """
    text = " ".join(str(nickname or "").split())
    if len(text) > 60:
        raise SpoolError("a spool name must be 60 characters or fewer. Nothing changed")
    _spool_or_refuse(spool_id, client)
    if ensure_extra_field(client, PH_NICKNAME_FIELD, PH_NICKNAME_FIELD_NAME):
        client("PATCH", f"/api/v1/spool/{int(spool_id)}",
               {"extra": {PH_NICKNAME_FIELD: json.dumps(text) if text else None}})
        return {"spool_id": int(spool_id), "nickname": text, "stored": "spoolman"}
    # An outside Spoolman may not let Print Handy create extra fields
    # (#1536): the rename must not refuse there, so the nickname is kept
    # in the local extras store instead. It is local to this install —
    # another Print Handy pointed at the same Spoolman will not see it.
    _set_local_nickname(int(spool_id), text)
    return {"spool_id": int(spool_id), "nickname": text, "stored": "local"}


def rename_spool_text(spool_id: int, nickname: str, *, client: Client = spoolman) -> str:
    """The chat reply for /spool rename."""
    try:
        result = rename_spool(spool_id, nickname, client=client)
    except SpoolError as exc:
        return f"{exc}."
    local_note = (" It is stored on this install only, because that Spoolman does not "
                  "accept Print Handy's nickname field."
                  if result.get("stored") == "local" else "")
    if result["nickname"]:
        return (f"Spool #{result['spool_id']} is now called {result['nickname']!r}. "
                "Only this spool changed; other spools of the same filament keep their name."
                + local_note)
    return (f"Spool #{result['spool_id']}'s own name is cleared; it shows its filament name again."
            + local_note)


def set_archived(spool_id: int, archived: bool, *, client: Client = spoolman,
                 state_path: Path | None = None, printer_id: str | None = None) -> dict[str, Any]:
    """Archive or unarchive one spool in Spoolman (#1515).

    A spool still loaded in a slot is refused: put it back on the shelf
    (or replace it) first, so no slot keeps pointing at an archived
    spool. Unarchiving puts the spool back on the shelf list.
    """
    spool = _spool_or_refuse(spool_id, client)
    if archived:
        state = load_state(state_path, printer_id=printer_id)
        if int(spool_id) in _loaded_spool_ids(state):
            raise SpoolError(f"spool #{spool_id} is loaded in a slot. Put it back on the shelf "
                             "or replace it first, then archive it. Nothing changed")
    was = bool(spool.get("archived"))
    if was != bool(archived):
        client("PATCH", f"/api/v1/spool/{int(spool_id)}", {"archived": bool(archived)})
    return {"spool_id": int(spool_id), "archived": bool(archived), "changed": was != bool(archived),
            "label": spool_nickname(spool) or " ".join(
                str((spool.get("filament") or {}).get(k) or "").strip() for k in ("name", "material")).strip()}


def set_archived_text(spool_id: int, archived: bool, *, client: Client = spoolman,
                      state_path: Path | None = None, printer_id: str | None = None) -> str:
    """The chat reply for /spool archive and /spool unarchive."""
    try:
        result = set_archived(spool_id, archived, client=client, state_path=state_path,
                              printer_id=printer_id)
    except SpoolError as exc:
        return f"{exc}."
    label = f" ({result['label']})" if result["label"] else ""
    if not result["changed"]:
        return (f"Spool #{result['spool_id']}{label} was already "
                f"{'archived' if archived else 'not archived'}. Nothing changed.")
    if archived:
        return f"Spool #{result['spool_id']}{label} is archived. `/spool unarchive {result['spool_id']}` brings it back."
    return f"Spool #{result['spool_id']}{label} is back on the shelf."


def set_remaining_text(spool_id: int, grams: float, *, client: Client = spoolman) -> str:
    """The chat reply for /spool weight: what changed, or the named refusal."""
    try:
        result = set_remaining(spool_id, grams, client=client)
    except SpoolError as exc:
        return f"{exc}."
    label = f" ({result['label']})" if result["label"] else ""
    before = result["before"]
    was = f" (was {before:g} g)" if isinstance(before, (int, float)) and not isinstance(before, bool) else ""
    note = (f" It is archived; `/spool unarchive {result['spool_id']}` brings it back."
            if result["archived"] else "")
    return f"Spool #{result['spool_id']}{label} now has {result['after']:g} g left{was}.{note}"


def bind_text(result: dict[str, Any]) -> str:
    r = result["record"]
    grams = f", {r['remaining_grams']:g} g left" if r.get("remaining_grams") is not None else ""
    prior = result.get("prior_spool_id")
    moved = ""
    if prior and prior != result["spool_id"]:
        disposition = result.get("prior_disposition") or "shelf"
        if disposition == "archive":
            moved = f" Spool #{prior} was archived."
        elif disposition == "depleted":
            moved = f" Spool #{prior} was marked as depleted (0 g left)."
        elif disposition == "delete":
            moved = f" Spool #{prior} was deleted from Spoolman."
        elif disposition == "shelf":
            moved = f" Spool #{prior} went back to the shelf."
        if result.get("prior_disposition_note"):
            moved = f" {result['prior_disposition_note']}"
    screen = {"pushed": "Printer screen color and label command accepted.",
              "deferred": "Printer screen will update when this print ends."}.get(result["screen"],
                                                                                   f"Printer screen {result['screen']}.")
    if result.get("screen_note"):
        screen = screen[:-1] + f" ({result['screen_note']})."
    usage = "" if result["usage"] == "unchanged" else f" Filament usage {result['usage']}."
    return (f"Slot {result['slot']} → spool #{result['spool_id']} ({r['name']}{grams}).{moved} "
            f"{screen}{_lane_link_text(result)}{usage}")


def _lane_link_text(result: dict[str, Any]) -> str:
    """What was verified about the screen's lane binding, apart from its label and color."""
    link = result.get("lane_link") or {}
    status = link.get("status")
    slot = result["slot"]
    text = ""
    if status in ("verified", "repaired"):
        text = f" Screen lane {slot} link to spool #{result['spool_id']} confirmed" \
               + (" after one rewrite." if status == "repaired" else ".")
    elif status == "stale":
        text = (f" Screen lane {slot} still names spool #{link.get('found')}, not #{result['spool_id']}, "
                f"after a rewrite: the screen may keep the old link. Advisory only; "
                f"`/spool sync` retries, or pick the material on the screen.")
    elif status == "unverified":
        text = f" Screen lane {slot} link was not verified (the screen's lane record could not be read)."
    if result.get("lane_note"):
        text += f" Note: {result['lane_note']}."
    return text


# ---------------------------------------------------------------- lane conflicts (#2186)
#
# A slot whose screen lane names one live spool while Print Handy records
# another is a question only the operator can answer: either the record or
# the lane is stale, and nothing on either side says which. The conflict is
# kept per printer beside its hardware record until it is answered, so the
# background reconcile and /spool sync follow one rule: neither side is
# rewritten until the operator says which spool is loaded. A lane naming a
# spool Spoolman no longer has (or has archived) is not a question: that
# spool cannot be loaded, so /spool sync relinks it as before (#1885).

LANE_CONFLICTS_FILE = "lane_conflicts.json"


def _lane_conflicts_path(printer_id: str | None, state_path: Path | None = None) -> Path:
    """The open lane conflicts of one printer, kept beside its hardware record."""
    return _hardware_path(state_path, printer_id).with_name(LANE_CONFLICTS_FILE)


def _load_lane_conflicts(printer_id: str | None, state_path: Path | None = None) -> dict[str, Any]:
    try:
        data = json.loads(_lane_conflicts_path(printer_id, state_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        logging.getLogger(__name__).warning("lane conflict record unreadable; treated as empty",
                                            exc_info=True)
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _save_lane_conflicts(printer_id: str | None, data: dict[str, Any],
                         state_path: Path | None = None) -> None:
    from ..core import printer_state
    path = _lane_conflicts_path(printer_id, state_path)
    if not data and not path.exists():
        return
    printer_state.atomic_write_json(path, data)


def _spool_facts(spool_id: int, spool: dict[str, Any] | None) -> dict[str, Any]:
    """What the question names for one candidate: number, color name, material, color code."""
    filament = (spool or {}).get("filament") or {}
    hex_code = first_hex_of(filament)
    return {"spool_id": int(spool_id),
            "name": str(filament.get("name") or "").strip() or None,
            "material": str(filament.get("material") or "").strip() or None,
            "hex": hex_code.upper() if hex_code else None}


def spool_facts_label(facts: dict[str, Any] | None) -> str:
    """'spool #16 (Matte White, PLA, #FFFFFF)', with unknown parts said in place."""
    facts = facts or {}
    parts = [facts.get("name") or "color unknown", facts.get("material") or "material unknown",
             f"#{facts['hex']}" if facts.get("hex") else "no color code"]
    return f"spool #{facts.get('spool_id')} ({', '.join(parts)})"


def _live_spool(spool: Any) -> bool:
    return isinstance(spool, dict) and spool.get("id") is not None and not spool.get("archived")


def open_lane_conflict(printer_id: str | None, slot: int, *, lane_spool: dict[str, Any],
                       recorded_spool: dict[str, Any], state_path: Path | None = None,
                       ask_again: bool = False) -> dict[str, Any]:
    """Record (or keep) one slot's lane/record conflict; returns the stored entry.

    The same conflict found again keeps its entry, so it is asked once
    however often reconcile runs; ``ask_again`` (an explicit /spool sync)
    re-arms the question. A different conflict for the slot replaces it.
    """
    slot = int(slot)
    lane_id, recorded_id = int(lane_spool["id"]), int(recorded_spool["id"])
    data = _load_lane_conflicts(printer_id, state_path)
    entry = data.get(str(slot))
    same = isinstance(entry, dict) and entry.get("lane_spool_id") == lane_id \
        and entry.get("recorded_spool_id") == recorded_id
    if not same:
        entry = {"slot": slot, "printer_id": printer_id, "lane_spool_id": lane_id,
                 "recorded_spool_id": recorded_id, "since": int(time.time()),
                 "asked": False, "skipped": False}
    # A spool Spoolman could not be asked about keeps the facts already named.
    if lane_spool.get("filament") is not None or "lane" not in entry:
        entry["lane"] = _spool_facts(lane_id, lane_spool)
    if recorded_spool.get("filament") is not None or "recorded" not in entry:
        entry["recorded"] = _spool_facts(recorded_id, recorded_spool)
    if ask_again:
        entry["asked"] = False
    data[str(slot)] = entry
    _save_lane_conflicts(printer_id, data, state_path)
    return dict(entry)


def open_lane_conflicts(printer_id: str | None = None, *,
                        state_path: Path | None = None) -> dict[int, dict[str, Any]]:
    """The printer's unanswered lane conflicts, by slot (Skip leaves one open)."""
    return {int(k): dict(v) for k, v in _load_lane_conflicts(printer_id, state_path).items()
            if k.isdigit()}


def lane_conflicts_due(printer_id: str | None = None, *,
                       state_path: Path | None = None) -> list[dict[str, Any]]:
    """Open conflicts whose question has not been posted yet, by slot."""
    return [entry for _slot, entry in sorted(open_lane_conflicts(printer_id, state_path=state_path).items())
            if not entry.get("asked")]


def _matches(entry: Any, conflict: dict[str, Any] | None) -> bool:
    return isinstance(entry, dict) and (conflict is None or (
        entry.get("lane_spool_id") == conflict.get("lane_spool_id")
        and entry.get("recorded_spool_id") == conflict.get("recorded_spool_id")))


def mark_lane_conflict_asked(printer_id: str | None, slot: int, conflict: dict[str, Any], *,
                             state_path: Path | None = None) -> None:
    data = _load_lane_conflicts(printer_id, state_path)
    entry = data.get(str(int(slot)))
    if _matches(entry, conflict):
        entry["asked"] = True
        _save_lane_conflicts(printer_id, data, state_path)


def lane_conflict_current(printer_id: str | None, slot: int, conflict: dict[str, Any], *,
                          state_path: Path | None = None) -> bool:
    """True while this exact conflict is still open for the slot (an answer is not stale)."""
    return _matches(_load_lane_conflicts(printer_id, state_path).get(str(int(slot))), conflict)


def skip_lane_conflict(printer_id: str | None, slot: int, conflict: dict[str, Any], *,
                       state_path: Path | None = None) -> bool:
    """Skip: neither side changes and the conflict stays open, not asked again on its own."""
    data = _load_lane_conflicts(printer_id, state_path)
    entry = data.get(str(int(slot)))
    if not _matches(entry, conflict):
        return False
    entry["skipped"] = True
    entry["asked"] = True
    _save_lane_conflicts(printer_id, data, state_path)
    return True


def settle_lane_conflict(printer_id: str | None, slot: int, *,
                         state_path: Path | None = None) -> bool:
    """Close the slot's conflict: answered, or the slot was bound or emptied since."""
    data = _load_lane_conflicts(printer_id, state_path)
    if data.pop(str(int(slot)), None) is None:
        return False
    _save_lane_conflicts(printer_id, data, state_path)
    return True


def _settle_lane_conflict_quietly(printer_id: str | None, slot: int,
                                  state_path: Path | None) -> None:
    """Best effort for the slot writers: a stale conflict file never fails a bind."""
    try:
        settle_lane_conflict(printer_id, slot, state_path=state_path)
    except Exception:
        logging.getLogger(__name__).warning("Could not settle the lane conflict for slot %s",
                                            slot, exc_info=True)


def recheck_lane_conflict(printer_id: str | None, slot: int, conflict: dict[str, Any], *,
                          mr: Client, client: Client,
                          state_path: Path | None = None) -> str | None:
    """Re-read the live lane before an answer writes anything (#2186 review).

    The stored conflict says what the lane named when the question was
    posted; the screen can have moved on since (another load, a fix at the
    printer). None means the lane still names the question's screen spool
    and the answer may proceed. Otherwise nothing is written for the
    answer, the stored conflict is brought up to date (a new question for
    a lane naming another live spool, which the listener posts; closed when
    the lane now agrees with the record or names no loadable spool; kept
    and asked again when the lane cannot be read), and the refusal is
    returned for the operator.
    """
    slot = int(slot)
    asked_id = int(conflict.get("lane_spool_id") or 0)
    recorded_id = int(conflict.get("recorded_spool_id") or 0)
    readable, found = _lane_spool_id(mr, slot)
    if not readable:
        data = _load_lane_conflicts(printer_id, state_path)
        if _matches(data.get(str(slot)), conflict):
            data[str(slot)]["asked"] = False
            _save_lane_conflicts(printer_id, data, state_path)
        return (f"Slot {slot}'s screen lane could not be read, so it could not be confirmed "
                f"that it still names spool #{asked_id}. Nothing was changed; the slot question "
                "is asked again.")
    found_id = None
    if found is not None and str(found).isdigit():
        try:
            found_id = int(str(found))
        except ValueError:
            found_id = None
    if found_id == asked_id:
        return None
    lead = (f"Slot {slot} changed after the question was asked: the screen lane now names "
            + (f"spool #{found_id}" if found_id is not None else "no spool")
            + f", not spool #{asked_id}. Nothing was changed.")
    if found_id == recorded_id:
        settle_lane_conflict(printer_id, slot, state_path=state_path)
        return f"{lead} It now agrees with Print Handy's record, so there is nothing left to ask."
    spools = _spools_by_id(client)
    lane_spool = (spools or {}).get(found_id) if found_id is not None else None
    recorded = (spools or {}).get(recorded_id)
    if found_id is not None and (spools is None or _live_spool(lane_spool)) and _live_spool(recorded):
        open_lane_conflict(printer_id, slot, lane_spool=lane_spool or {"id": found_id},
                           recorded_spool=recorded, state_path=state_path)
        return f"{lead} A new question naming spool #{found_id} is posted."
    settle_lane_conflict(printer_id, slot, state_path=state_path)
    return (f"{lead} The lane names no spool that can be loaded, so there is no question; run "
            f"`/spool sync` to relink it to spool #{recorded_id}.")


def lane_conflict_line(entry: dict[str, Any]) -> str:
    """The one wording reconcile, /spool sync and the Web UI use for an open conflict."""
    slot = entry.get("slot")
    return (f"Slot {slot}: the screen lane names {spool_facts_label(entry.get('lane'))}, "
            f"while Print Handy records {spool_facts_label(entry.get('recorded'))}. Neither "
            "was changed because the actual filament needs operator confirmation: answer the "
            f"slot question in the printer channel, or run `/spool change {slot} <spool#>` "
            "with the spool that is loaded.")


def lane_conflict_question(entry: dict[str, Any]) -> str:
    """The question posted once per conflict to the printer channel."""
    slot = entry.get("slot")
    lane, recorded = entry.get("lane") or {}, entry.get("recorded") or {}
    return (f"**Which spool is in slot {slot}?** The printer screen's lane names "
            f"{spool_facts_label(lane)}, but Print Handy records {spool_facts_label(recorded)}. "
            "Nothing was changed on either side. Pick the spool that is really loaded: the "
            "other side is corrected to match. Skip leaves both as they are. Without buttons: "
            f"`/spool change {slot} {recorded.get('spool_id')}` or "
            f"`/spool change {slot} {lane.get('spool_id')}`.")


# ---------------------------------------------------------------- reconcile (#798)

def _reconcile_lock(printer_id: str):
    """The existing per-printer control lock for one printer, or None when it cannot be built.

    Same discipline as print_control._lock_for: the shared flock-backed lock
    from core.control_lock, keyed by printer under this install's state dir,
    so a reconcile never interleaves with a print start, a slot load or
    another reconcile for the same printer in another process.
    """
    try:
        from ..core import control_lock as _cl
        return _cl.control_lock(str(printer_id), state_dir=_config.state_dir())
    except Exception:
        return None


def reconcile(printer_id: str | None = None, *, client: Client = spoolman, mr: Client = moonraker,
              state_path: Path | None = None, pending_path: Path | None = None) -> dict[str, Any]:
    """Make Spoolman, the local slot cache and the screen agree, with Spoolman winning (#798).

    The single writer of the ``filament_slots`` cache: slot assignments are
    read from the Spoolman ``ph_slot`` extra field, never from ``location``.
    While Spoolman holds no ``ph_slot`` claim for this printer and the local
    cache names spools (a newly added printer, or one never reconciled), the
    cache seeds Spoolman instead. Conflicts
    (two spools claiming one slot, a slot claimed by an archived spool, a
    local record naming a spool Spoolman no longer has, an identity
    cross-check mismatch) are named in the result, never silently picked.
    Screens are converged through push_screen (which defers while printing)
    and Moonraker's usage pointer through repair_usage_spool.

    Idempotent: a second run over the same facts writes nothing. Runs under
    the per-printer control lock; a held lock is a named busy result, not a
    queue. An unreachable Spoolman is a named failure and the local cache is
    left untouched. Never raises for a Spoolman or printer failure.

    The hardware-record lock is held only around the local read-modify-write,
    never across a Spoolman or printer round trip (#1147): the spool list is
    read first, the Spoolman writes the rebuild decides go out after the record
    is saved, the seeding writes go out with no record lock held, and the
    screen and usage repairs run after. A slow Spoolman therefore never holds up
    a launch or a slot write that needs the record.
    """
    pid = printer_id or _default_printer_id()
    result: dict[str, Any] = {"ok": False, "printer_id": pid, "seeded": False,
                              "assignments": {}, "conflicts": [], "screens": [],
                              "usage": None, "error": None, "changed": False}
    if not pid:
        result["error"] = ("Spool reconcile: no printer could be derived from the "
                           "configuration, so nothing was changed")
        return result
    lock = _reconcile_lock(pid)
    if lock is not None:
        try:
            acquired = lock.acquire(blocking=False)
        except Exception:
            acquired, lock = True, None  # a lock that cannot be taken must not block the reconcile
        if not acquired:
            result["error"] = (f"Spool reconcile for {pid}: another printer control action is "
                               "in flight, so nothing was changed — run it again when the printer is free")
            return result
    try:
        return _reconcile_locked(pid, result, client=client, mr=mr,
                                 state_path=state_path, pending_path=pending_path)
    finally:
        if lock is not None:
            try:
                lock.release()
            except Exception:
                __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)


def _reconcile_locked(pid: str, result: dict[str, Any], *, client: Client, mr: Client,
                      state_path: Path | None, pending_path: Path | None) -> dict[str, Any]:
    """The reconcile under the control lock; the hardware lock only around record I/O (#1147)."""
    from ..core import printer_state

    def record_lock():
        return printer_state.hardware_lock(path=_hardware_path(state_path, pid))

    # Spoolman first, with no record lock held.
    ensure_ph_slot_field(client)
    from ..state_layout import StrandedStateError
    try:
        for _read in range(RECONCILE_READS):
            # What the list must be newer than: the last change of each spool on any printer, and of
            # this printer's own slots (#2230).
            marks = _claim_marks(state_path, pid)
            with record_lock():
                known_slots = _recorded_slots(state_path, pid)
            try:
                rows = _call_client(client, "GET", "/api/v1/spool?allow_archived=true", None)
            except Exception as exc:
                logging.getLogger(__name__).warning("Spool reconcile for %s: Spoolman did not answer: %s", pid, exc)
                rows = None
            if not isinstance(rows, list):
                result["error"] = ("Spool reconcile: Spoolman did not answer, so the local slot "
                                   "record was left unchanged")
                return result
            spools = [row for row in rows if isinstance(row, dict) and row.get("id") is not None]
            by_id = {int(row["id"]): row for row in spools}
            deferred_clears: list[int] = []
            try:
                with record_lock():
                    assignments = _reconcile_record(pid, result, spools=spools, by_id=by_id, marks=marks,
                                                    known_slots=known_slots,
                                                    state_path=state_path, deferred_clears=deferred_clears)
                break
            except _ListOutdated as exc:
                with _spool_claims(*exc.spools, state_path=state_path, printer_id=pid, changes=False):
                    pass  # an unfinished change is waited out here, with this printer's record free
        else:
            raise SpoolBusy("the same spools kept changing during the sync; run the sync again")
    except StrandedStateError as exc:
        result["error"] = f"Spool reconcile: nothing was changed. {exc}"
        return result
    except SpoolError as exc:
        result["error"] = f"Spool reconcile refused: {exc}. Nothing was changed."
        return result
    except FileNotFoundError:
        result["error"] = ("Spool reconcile: no hardware record is available; nothing was changed. "
                           "Restore or initialize the printer record before syncing slots")
        return result
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        result["error"] = ("Spool reconcile: the local hardware record is unreadable; "
                           "nothing was changed. Restore or repair it before syncing slots")
        return result
    except ValueError as exc:
        reason = " ".join(str(exc).split()) or "invalid hardware record data"
        result["error"] = f"Spool reconcile refused: {reason}. Nothing was changed."
        return result
    if assignments is None:
        # Spoolman holds no claim for this printer: the cache seeds it, with no lock held.
        assignments = _reconcile_seed(pid, result, client=client, by_id=by_id,
                                      old_slots=result.pop("_old_slots"), state_path=state_path)
    for spool_id in deferred_clears:
        _set_ph_slot(client, spool_id, None)  # archived spools' stale claims, decided by the rebuild
    return _reconcile_finish(pid, result, assignments, by_id=by_id, mr=mr,
                             state_path=state_path, pending_path=pending_path)


RECONCILE_READS = 4  # Spoolman list reads in one reconcile while its spools are being changed


class _ListOutdated(Exception):
    """Spoolman must be listed again: ``spools`` or this printer's slots changed since the list was read."""

    def __init__(self, spools: list[int]):
        super().__init__(spools)
        self.spools = spools


def _recorded_slots(state_path: Path | None, printer_id: str) -> Any:
    """The slot map in this printer's record, as it is now."""
    state = load_state(state_path, printer_id=printer_id)
    return state.get("filament_slots") if isinstance(state, dict) else None


def _reconcile_record(pid: str, result: dict[str, Any], *, spools: list[dict[str, Any]],
                      by_id: dict[int, dict[str, Any]], state_path: Path | None,
                      deferred_clears: list[int], marks: dict[int, int],
                      known_slots: Any) -> dict[int, int] | None:
    """Read the record and rebuild it from Spoolman's claims, under the hardware lock; no network.

    Returns the assignments, or None when Spoolman holds no claim for this
    printer and the cache names spools to seed it with (the cache is left in
    ``result["_old_slots"]`` for _reconcile_seed). A spool newly
    loaded here is held (_spool_claims) from this check to the save. Raises
    _ListOutdated, with nothing changed, when the list may be older than the
    truth: another printer is changing such a spool now or finished changing
    it since ``marks`` was read, or this printer's slots are no longer
    ``known_slots``. Both were read just before the list.
    """
    state = load_state(state_path, printer_id=pid)
    if not isinstance(state, dict):
        raise ValueError("local hardware record must be a JSON object")
    slots = state.get("filament_slots")
    if slots is not None and not isinstance(slots, dict):
        raise ValueError("local filament_slots field must be a JSON object")
    if slots != known_slots:
        raise _ListOutdated([])
    # Slicing requires a recorded nozzle diameter; a slot map alone is not a
    # usable hardware record and must not be rebuilt as if it were one.
    from ..core import printer_state
    if printer_state.recorded_nozzle_diameter(state) is None:
        raise SpoolError("local hardware record is incomplete: a valid nozzle diameter is missing")
    old_slots = {str(key): dict(rec) for key, rec in (slots or {}).items()
                 if isinstance(rec, dict)}
    claims: dict[int, list[dict[str, Any]]] = {}
    for row in spools:
        parsed = spool_ph_slot(row)
        if parsed is not None and parsed[0] == pid:
            claims.setdefault(parsed[1], []).append(row)
    # Seeding is decided per printer from Spoolman's claims for this printer
    # alone (another printer sharing this Spoolman may already have claims).
    # A slot the operator cleared leaves no claim and no cache entry, so an
    # empty cache never seeds anything back.
    if not claims and any(rec.get("spoolman_id") is not None for rec in old_slots.values()):
        result["_old_slots"] = old_slots
        return None
    held = _loaded_spool_ids({"filament_slots": old_slots})
    new = sorted({int(row["id"]) for rows in claims.values() for row in rows if not row.get("archived")} - held)
    try:
        # Never waits: this printer's record is locked, and a launch may need it (#1147).
        with _spool_claims(*new, state_path=state_path, printer_id=pid, timeout=0, changes=False):
            now = _claim_marks(state_path, pid)
            if any(now.get(sid) != marks.get(sid) for sid in new):
                raise _ListOutdated(new)
            assignments = _reconcile_rebuild(pid, result, state=state, old_slots=old_slots,
                                             claims=claims, by_id=by_id, state_path=state_path,
                                             deferred_clears=deferred_clears)
            _mark_claims(new, state_path, pid)
            return assignments
    except SpoolBusy:
        raise _ListOutdated(new) from None


def _reconcile_finish(pid: str, result: dict[str, Any], assignments: dict[int, int], *,
                      by_id: dict[int, dict[str, Any]], mr: Client, state_path: Path | None,
                      pending_path: Path | None) -> dict[str, Any]:
    """Screens and the usage pointer, after the record is saved and its lock released."""
    old_slots = result.pop("_finish_old_slots", {})
    result["assignments"] = {slot: assignments[slot] for slot in sorted(assignments)}
    # Converge the screens for the slots Spoolman settled (push_screen itself
    # defers while printing), then repair the usage pointer like /spool sync.
    try:
        adapter = _printer_adapter(pid)
    except Exception:
        adapter = None
    lane_checked: set[int] = set()
    lane_conflicted: set[int] = set()
    for slot in sorted(assignments):
        rec = (result.get("_records") or {}).get(str(slot)) or {}
        if not rec.get("hex"):
            spool = by_id.get(assignments[slot]) or {}
            rec = _slot_record(slot, spool, old_slots.get(str(slot)), "Reconciled from Spoolman")
        try:
            pushed = push_screen(slot, rec.get("material") or "", rec.get("hex") or "", mr=mr,
                                 pending_path=_pending_path(pending_path, pid), adapter=adapter)
            note = (screen_fallback_note(rec.get("material") or "", adapter)
                    if pushed in ("pushed", "deferred") else None)
            result["screens"].append(f"Slot {slot}: {pushed}" + (f" ({note})" if note else ""))
            # CHANGE_ZCOLOR may rewrite screen metadata while retaining a stale
            # spool_id. Detect that link disagreement, but do not overwrite it
            # during background reconciliation: the lane may reflect a physical
            # spool change that Print Handy cannot verify. An operator can use
            # the explicit /spool sync action after confirming the slot.
            if pushed == "pushed" and not _toolhead_lane_namespace(pid):
                try:
                    readable, linked_id = _lane_spool_id(mr, slot)
                except Exception:
                    logging.getLogger(__name__).warning(
                        "Could not verify lane spool ID for slot %s after reconciliation", slot,
                        exc_info=True)
                    readable, linked_id = False, None
                # Digit-like Unicode strings and oversized integers may fail
                # conversion. The lane check is advisory, not a screen failure.
                parsed_id = None
                if readable and linked_id is not None and str(linked_id).isdigit():
                    try:
                        parsed_id = int(str(linked_id))
                    except ValueError as exc:
                        logging.getLogger(__name__).debug(
                            "Could not parse lane spool ID for slot %s: %s", slot, exc)
                expected_id = assignments[slot]
                if readable:
                    lane_checked.add(slot)
                if parsed_id is not None and parsed_id != int(expected_id):
                    lane_spool = by_id.get(parsed_id)
                    if _live_spool(lane_spool) and _live_spool(by_id.get(int(expected_id))):
                        # Two live spools: only the operator knows which is loaded (#2186).
                        entry = open_lane_conflict(pid, slot, lane_spool=lane_spool,
                                                   recorded_spool=by_id[int(expected_id)],
                                                   state_path=state_path)
                        result["conflicts"].append(lane_conflict_line(entry))
                        result.setdefault("lane_conflicts", []).append(entry)
                        lane_conflicted.add(slot)
                    else:
                        # The lane names a spool that cannot be loaded: no question (#1885).
                        result["conflicts"].append(
                            f"Slot {slot}: screen lane still names spool #{linked_id}, which "
                            f"Spoolman no longer has live, while Print Handy records spool "
                            f"#{expected_id}. Run `/spool sync` to relink the lane to spool "
                            f"#{expected_id}.")
        except Exception:
            result["screens"].append(f"Slot {slot}: the screen could not be updated — try again")
    result.pop("_records", None)
    _settle_lane_conflicts_seen(pid, assignments, lane_checked - lane_conflicted, state_path)
    try:
        result["usage"] = repair_usage_spool(mr=mr, state_path=state_path, printer_id=pid)
    except Exception:
        result["usage"] = "Filament charging: could not be checked — try again"
    result["ok"] = True
    return result


def _settle_lane_conflicts_seen(pid: str, assignments: dict[int, int], agreed: set[int],
                                state_path: Path | None) -> None:
    """Close open conflicts the reconcile saw settled: the lane read back agreeing, or the
    slot now recorded with another spool. A slot it could not check keeps its conflict."""
    try:
        for slot, entry in open_lane_conflicts(pid, state_path=state_path).items():
            recorded = assignments.get(slot)
            if slot in agreed or (recorded is not None
                                  and int(recorded) != int(entry.get("recorded_spool_id") or 0)):
                settle_lane_conflict(pid, slot, state_path=state_path)
    except Exception:
        logging.getLogger(__name__).warning("Could not settle lane conflicts after reconcile",
                                            exc_info=True)


def _reconcile_seed(pid: str, result: dict[str, Any], *, client: Client,
                    by_id: dict[int, dict[str, Any]],
                    old_slots: dict[str, dict[str, Any]],
                    state_path: Path | None = None) -> dict[int, int]:
    """Write the local cache's assignments into Spoolman ``ph_slot`` (#798).

    Runs while Spoolman holds no claim for this printer, so a newly added
    printer's cache seeds Spoolman; once a claim exists, the rebuild wins.
    A spool Spoolman no longer has, an archived one, or one another slot or
    printer already claims is named and left alone (never taken over).
    A write that fails after another succeeded is rolled back: those
    ``ph_slot`` claims are cleared, nothing is reported seeded, and no
    assignments are returned, so the local cache is not treated as
    reconciled. A skip (missing, archived, or already claimed) is not a
    write failure and does not undo writes that succeeded.
    """
    assignments: dict[int, int] = {}
    records: dict[str, dict[str, Any]] = {}
    written: list[int] = []
    write_failed = False
    for key in sorted(old_slots, key=lambda k: int(k) if k.isdigit() else 0):
        rec = old_slots[key]
        sid = rec.get("spoolman_id")
        if sid is None or not key.isdigit():
            continue
        slot = int(key)
        spool = by_id.get(int(sid))
        if spool is None:
            result["conflicts"].append(
                f"Slot {slot}: the local record names spool #{sid}, which Spoolman no longer "
                "has — it was not written to Spoolman")
            continue
        if spool.get("archived"):
            result["conflicts"].append(
                f"Slot {slot}: the local record names spool #{sid}, which is archived in "
                "Spoolman — it was not written to Spoolman")
            continue
        # Another printer's first sync may have claimed the spool since the list was read (#2230):
        # its claim is read again, and this one written, while no other printer can claim it.
        claimed, claim_written = spool_ph_slot(spool), False
        try:
            if claimed is None:
                with _spool_claims(sid, state_path=state_path, printer_id=pid):
                    claimed = spool_ph_slot(_call_client(client, "GET", f"/api/v1/spool/{int(sid)}", None))
                    if claimed is None:
                        claim_written = _set_ph_slot(client, int(sid), format_ph_slot(pid, slot))
        except Exception as exc:
            logging.getLogger(__name__).warning("Could not claim spool #%s for %s:%s: %s", sid, pid, slot, exc)
        if claimed is not None:
            result["conflicts"].append(
                f"Slot {slot}: the local record names spool #{sid}, which Spoolman already "
                f"assigns to {format_ph_slot(*claimed)} — it was not taken over")
            continue
        if claim_written:
            assignments[slot] = int(sid)
            records[key] = rec
            written.append(int(sid))
        else:
            write_failed = True
            result["conflicts"].append(
                f"Slot {slot}: spool #{sid} could not be written to Spoolman — try the sync again")
    if write_failed and written:
        # The next reconcile rebuilds from whatever claims stuck. Clear the
        # ones this run wrote so a partial seed is not the printer's map.
        for sid in written:
            if not _set_ph_slot(client, sid, None):
                result["conflicts"].append(
                    f"Spool #{sid}: its slot claim from the partial seed could not be cleared "
                    "— try the sync again")
        assignments = {}
        records = {}
        result["conflicts"].append(
            "A slot write failed after another had succeeded, so those claims were cleared "
            "and nothing was seeded — try the sync again")
    elif assignments:
        result["seeded"] = True
        result["changed"] = True
    result["_records"] = records
    result["_finish_old_slots"] = old_slots
    return assignments


def _reconcile_rebuild(pid: str, result: dict[str, Any], *, state: dict[str, Any],
                       old_slots: dict[str, dict[str, Any]],
                       claims: dict[int, list[dict[str, Any]]], by_id: dict[int, dict[str, Any]],
                       state_path: Path | None, deferred_clears: list[int]) -> dict[int, int]:
    """Rebuild the local cache from Spoolman's ``ph_slot`` assignments (#798).

    Local only: an archived spool's stale claim is queued in ``deferred_clears``
    for the caller to clear in Spoolman once the record lock is released (#1147).
    """
    assignments: dict[int, int] = {}
    records: dict[str, dict[str, Any]] = {}
    new_slots: dict[str, dict[str, Any]] = {}
    for slot in sorted(claims):
        claimants = claims[slot]
        live = [row for row in claimants if not row.get("archived")]
        for row in claimants:
            if row.get("archived"):
                result["conflicts"].append(
                    f"Slot {slot}: spool #{row['id']} is archived but still claims this slot in "
                    "Spoolman — the claim was cleared and the slot was not taken from it")
                deferred_clears.append(int(row["id"]))
        if len(live) > 1:
            ids = " and ".join(f"#{row['id']}" for row in sorted(live, key=lambda r: int(r["id"])))
            result["conflicts"].append(
                f"Slot {slot}: spools {ids} both claim this slot in Spoolman — neither was "
                "picked; fix the claim in Spoolman and run the sync again")
            if str(slot) in old_slots:
                new_slots[str(slot)] = old_slots[str(slot)]
            continue
        if not live:
            continue
        spool = live[0]
        sid = int(spool["id"])
        old = old_slots.get(str(slot))
        record = _slot_record(slot, spool, old, "Rebuilt from Spoolman ph_slot by reconcile")
        if old is not None and old.get("spoolman_id") == sid:
            # Identity cross-check: the cache and Spoolman name the same spool
            # for this slot, so a material or color disagreement is a fact
            # worth naming — Spoolman's record still wins the rebuild.
            filament = spool.get("filament") or {}
            old_material = str(old.get("material") or "").strip()
            new_material = str(filament.get("material") or "").strip()
            if old_material and new_material and old_material.casefold() != new_material.casefold() \
                    and old_material.casefold() != "unknown" and new_material.casefold() != "unknown":
                result["conflicts"].append(
                    f"Slot {slot}: spool #{sid} is {new_material} in Spoolman but the local "
                    f"record said {old_material} — the Spoolman record was used")
            old_color = str(old.get("color") or "").strip()
            if old_color and record.get("color") and old_color.casefold() != str(record["color"]).casefold():
                result["conflicts"].append(
                    f"Slot {slot}: spool #{sid} is {record['color']} in Spoolman but the local "
                    f"record said {old_color} — the Spoolman record was used")
            # Idempotence: an unchanged assignment keeps its existing record
            # (and its timestamp) instead of being rewritten every run.
            if all(old.get(field) == record.get(field)
                   for field in ("spoolman_id", "name", "material", "color", "hex", "remaining_grams")):
                record = old
        assignments[slot] = sid
        records[str(slot)] = record
        new_slots[str(slot)] = record
    for key, rec in old_slots.items():
        sid = rec.get("spoolman_id")
        if sid is not None and int(sid) not in by_id and key not in new_slots:
            result["conflicts"].append(
                f"Slot {key}: the local record named spool #{sid}, which Spoolman no longer "
                "has (it may have been deleted) — the slot was rebuilt from Spoolman")
    if new_slots != old_slots:
        state["filament_slots"] = new_slots
        active = state.get("spool") or {}
        active_id = active.get("spoolman_id")
        replaced_by = None
        if active_id is not None and int(active_id) not in assignments.values():
            # The slot that held the active spool now holds a different one
            # in Spoolman: carry the replacement into the active record, as
            # bind_slot does, or usage repair keeps charging the displaced
            # spool because the stale active record still counts it loaded.
            for key, rec in old_slots.items():
                if rec.get("spoolman_id") == active_id and str(key).isdigit() \
                        and int(key) in assignments and assignments[int(key)] != int(active_id):
                    replaced_by = assignments[int(key)]
                    break
        target_id = replaced_by if replaced_by is not None else (
            int(active_id) if active_id is not None and int(active_id) in assignments.values() else None)
        if target_id is not None:
            spool = by_id.get(int(target_id)) or {}
            filament = spool.get("filament") or {}
            state["spool"] = {**active, "spoolman_id": int(target_id),
                              "name": filament.get("name") or active.get("name"),
                              "material": filament.get("material") or active.get("material"),
                              "density": filament.get("density") or active.get("density"),
                              "diameter_mm": filament.get("diameter") or active.get("diameter_mm")}
            if replaced_by is not None:
                # temps_c belonged to the displaced spool (#692, as in bind_slot).
                state["temperature_resolution"] = {"source": "spool changed by slot sync; resolved per slice"}
        save_state(state, state_path, printer_id=pid)
        result["changed"] = True
    result["_records"] = records
    result["_finish_old_slots"] = old_slots
    return assignments


def reconcile_text(result: dict[str, Any]) -> str:
    """The /spool sync and log wording for one reconcile result (#798)."""
    if result.get("error"):
        return str(result["error"])
    pid = result.get("printer_id") or "the printer"
    assignments = result.get("assignments") or {}
    if assignments:
        named = ", ".join(f"slot {slot} → spool #{assignments[slot]}" for slot in sorted(assignments))
        lead = f"Spool reconcile for {pid}: {named} (from Spoolman)."
    else:
        lead = f"Spool reconcile for {pid}: no spools are assigned to slots in Spoolman."
    if result.get("seeded"):
        lead += (" Spoolman held no slot assignments for this printer, so the local slot "
                 "record was written into Spoolman.")
    lines = [lead]
    for conflict in result.get("conflicts") or []:
        lines.append(f"Conflict: {conflict}")
    lines.extend(result.get("screens") or [])
    if result.get("usage"):
        lines.append(str(result["usage"]))
    return "\n".join(lines)


def external_spool_sync_plan(local_assignments: dict[Any, Any], external_spools: list[Any], *,
                             printer_id: str) -> dict[str, Any]:
    """Plan a two-way sync with an outside Spoolman (#1536). Pure: no writes.

    ``local_assignments`` maps slot -> spool id (or a record dict with
    ``spoolman_id`` / ``remaining_grams``) from the local hardware record;
    ``external_spools`` are the spool records the outside Spoolman holds,
    whose ``ph_slot`` claims say which spool it thinks is loaded where.

    The plan has three parts. ``slot_changes``: a slot exactly one side
    claims, with the side that has the claim as "source" (the other side
    converges to it). ``weight_updates``: a slot both sides agree on,
    where the outside record's remaining weight differs from the local
    record's, so the local side can converge on the outside figure (the
    side that charges is the authority for weight). ``conflicts``: a slot
    both sides claim for different spools, or two outside spools claim —
    named, never resolved by picking one (#1304's rule).
    """
    local: dict[int, tuple[int, float | None]] = {}
    for key, value in (local_assignments or {}).items():
        try:
            slot = int(key)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            sid, remaining = value.get("spoolman_id"), value.get("remaining_grams")
        else:
            sid, remaining = value, None
        if isinstance(sid, bool) or not isinstance(sid, int):
            continue
        grams = float(remaining) if isinstance(remaining, (int, float)) and not isinstance(remaining, bool) else None
        local[slot] = (int(sid), grams)
    claims: dict[int, list[int]] = {}
    remaining_by_id: dict[int, float | None] = {}
    for row in external_spools or []:
        if not isinstance(row, dict) or row.get("id") is None:
            continue
        sid = int(row["id"])
        grams = row.get("remaining_weight")
        remaining_by_id[sid] = (float(grams) if isinstance(grams, (int, float))
                                and not isinstance(grams, bool) else None)
        parsed = spool_ph_slot(row)
        if parsed is not None and parsed[0] == printer_id and not row.get("archived"):
            claims.setdefault(parsed[1], []).append(sid)
    plan: dict[str, Any] = {"slot_changes": [], "weight_updates": [], "conflicts": []}
    for slot in sorted(set(local) | set(claims)):
        claimants = claims.get(slot) or []
        local_sid = local.get(slot, (None, None))[0]
        if len(claimants) > 1:
            plan["conflicts"].append({
                "slot": slot, "local_spool_id": local_sid, "spoolman_spool_ids": sorted(claimants),
                "reason": f"slot {slot} is claimed by spools "
                          f"{' and '.join(f'#{sid}' for sid in sorted(claimants))} in Spoolman"})
            continue
        external_sid = claimants[0] if claimants else None
        if local_sid is not None and external_sid is not None and local_sid != external_sid:
            plan["conflicts"].append({
                "slot": slot, "local_spool_id": local_sid, "spoolman_spool_ids": [external_sid],
                "reason": f"slot {slot} holds spool #{local_sid} in the local record but "
                          f"spool #{external_sid} in Spoolman"})
            continue
        if external_sid is not None and local_sid is None:
            plan["slot_changes"].append({"slot": slot, "spool_id": external_sid, "source": "spoolman"})
        elif local_sid is not None and external_sid is None:
            plan["slot_changes"].append({"slot": slot, "spool_id": local_sid, "source": "local"})
        elif local_sid is not None and external_sid is not None:
            local_grams = local[slot][1]
            external_grams = remaining_by_id.get(external_sid)
            if local_grams is not None and external_grams is not None \
                    and abs(local_grams - external_grams) > 0.05:
                plan["weight_updates"].append({
                    "slot": slot, "spool_id": external_sid,
                    "local_remaining_g": local_grams, "spoolman_remaining_g": external_grams})
    return plan


def sync_external_spoolman(printer_id: str | None = None, *, client: Client = spoolman,
                           mr: Client = moonraker, state_path: Path | None = None,
                           pending_path: Path | None = None) -> dict[str, Any]:
    """Sync loaded spools and weights with the configured Spoolman (#1536).

    The configured Spoolman may be an outside one (another host, or the
    instance the printer's Moonraker points at): the default client
    already targets the configured services.spoolman_url for this
    process. The plan comes from external_spool_sync_plan; its
    non-conflicting half is applied — local-only claims are written to
    Spoolman as ph_slot, and the rest converges through reconcile
    (Spoolman wins the record rebuild, weights included, since the
    rebuild re-reads remaining weight from the Spoolman records).
    Conflicts are returned named in the plan, never overwritten.
    Fail-soft like reconcile: an unreachable Spoolman is a named error
    in the result and nothing is changed.
    """
    pid = printer_id or _default_printer_id()
    result: dict[str, Any] = {"ok": False, "printer_id": pid,
                              "plan": {"slot_changes": [], "weight_updates": [], "conflicts": []},
                              "reconcile": None, "error": None}
    if not pid:
        result["error"] = ("Outside Spoolman sync: no printer could be derived from the "
                           "configuration, so nothing was changed")
        return result
    try:
        rows = _call_client(client, "GET", "/api/v1/spool?allow_archived=true", None)
    except Exception as exc:
        __import__("logging").getLogger(__name__).warning(
            "Outside Spoolman sync: the spool list could not be read: %s", exc)
        rows = None
    if not isinstance(rows, list):
        result["error"] = ("Outside Spoolman sync: Spoolman did not answer, so nothing was changed")
        return result
    from ..state_layout import StrandedStateError
    try:
        state = load_state(state_path, printer_id=pid)
    except StrandedStateError as exc:
        result["error"] = f"Outside Spoolman sync: nothing was changed. {exc}"
        return result
    except Exception as exc:
        __import__("logging").getLogger(__name__).warning(
            "Outside Spoolman sync: the local slot record could not be read: %s", exc)
        state = {"filament_slots": {}}
    local = {int(key): rec for key, rec in (state.get("filament_slots") or {}).items()
             if isinstance(rec, dict) and str(key).isdigit()}
    plan = external_spool_sync_plan(local, rows, printer_id=pid)
    result["plan"] = plan
    result["pushed"], result["not_pushed"] = [], []
    live = {int(row["id"]): row for row in rows if isinstance(row, dict) and row.get("id") is not None}
    for change in plan["slot_changes"]:
        if change["source"] != "local":
            continue
        slot, sid = change["slot"], change["spool_id"]
        row = live.get(int(sid))
        # Only a spool Spoolman still has, and has not archived, gets the
        # local claim; anything else is named and the rebuild drops it.
        if row is None:
            result["not_pushed"].append({"slot": slot, "spool_id": sid,
                                         "reason": "Spoolman has no such spool"})
        elif row.get("archived"):
            result["not_pushed"].append({"slot": slot, "spool_id": sid,
                                         "reason": "the spool is archived in Spoolman"})
        elif _set_ph_slot(client, sid, format_ph_slot(pid, slot)):
            result["pushed"].append({"slot": slot, "spool_id": sid})
        else:
            result["not_pushed"].append({"slot": slot, "spool_id": sid,
                                         "reason": "Spoolman did not accept the slot claim"})
    result["reconcile"] = reconcile(pid, client=client, mr=mr,
                                     state_path=state_path, pending_path=pending_path)
    result["ok"] = bool((result["reconcile"] or {}).get("ok"))
    if result["ok"]:
        result["stray_locations"] = stray_slot_locations(
            rows, pid, (result["reconcile"] or {}).get("assignments") or {}, state_path=state_path)
    if not result["ok"] and result["reconcile"] and result["reconcile"].get("error"):
        result["error"] = str(result["reconcile"]["error"])
    return result


def stray_slot_locations(rows: list[Any], printer_id: str, assignments: dict[Any, Any], *,
                         state_path: Path | None = None) -> list[dict[str, Any]]:
    """Spools whose Spoolman location names an IFS slot they do not hold on this printer (#1888).

    ``assignments`` is the reconciled {slot: spool id}. A spool held in any
    slot here is named with the slot it holds; one held nowhere is a
    leftover location. Spools that claim another printer's slot, or that
    another printer's record loads, are not this printer's to report.
    """
    by_slot = {int(k): int(v) for k, v in (assignments or {}).items()
               if str(k).isdigit() and v is not None}
    held_in = {sid: slot for slot, sid in by_slot.items()}
    out: list[dict[str, Any]] = []
    for row in rows or []:
        named = slot_location(row) if isinstance(row, dict) else None
        if named is None or row.get("id") is None or row.get("archived"):
            continue
        sid = int(row["id"])
        holder = by_slot.get(named)
        if sid == holder:
            continue
        held_slot = held_in.get(sid)
        if held_slot is None and not _location_names_slot_it_left(
                row, printer_id, named, holder=holder, held=set(), state_path=state_path):
            continue
        out.append({"spool_id": sid, "slot": named, "holder": holder, "held_slot": held_slot})
    return sorted(out, key=lambda item: (item["slot"], item["spool_id"]))


def _stray_location_text(item: dict[str, Any]) -> str:
    sid, slot = item["spool_id"], item["slot"]
    if item.get("held_slot") is not None:
        where = f"it is loaded in slot {item['held_slot']}"
    elif item.get("holder") is not None:
        where = f"slot {slot} holds spool #{item['holder']}"
    else:
        where = f"slot {slot} is empty in Print Handy's record"
    return (f"Location: spool #{sid} is at IFS Slot {slot} in Spoolman, but {where}. Nothing was "
            f"changed; set its location in Spoolman, or load it with `/spool change <slot> {sid}`.")


def sync_external_text(result: dict[str, Any]) -> str:
    """The /spool sync and Web UI wording for one sync_external_spoolman result (#1536)."""
    if result.get("reconcile") is None:
        return str(result.get("error") or "Spool sync: nothing was changed")
    lines = []
    for item in result.get("pushed") or []:
        lines.append(f"Slot {item['slot']}: spool #{item['spool_id']} was only in Print Handy's "
                     "record, so it was written to Spoolman as loaded.")
    for item in result.get("not_pushed") or []:
        lines.append(f"Slot {item['slot']}: spool #{item['spool_id']} was not written to Spoolman "
                     f"({item['reason']}), so the slot follows Spoolman.")
    for conflict in (result.get("plan") or {}).get("conflicts") or []:
        lines.append(f"Conflict: {conflict['reason']}. Print Handy did not write its own claim, so "
                     "the slot follows Spoolman; rebind the slot if that is wrong.")
    lines.append(reconcile_text(result["reconcile"]))
    lines.extend(_stray_location_text(item) for item in result.get("stray_locations") or [])
    return "\n".join(lines)


def repair_usage_spool(*, mr: Client = moonraker, state_path: Path | None = None,
                       printer_id: str | None = None) -> str:
    """Re-point Moonraker's active spool at the recorded spool when the pointer is stale.

    The recovery bind_slot's failure message sends the user to (/spool sync,
    P2-179): the new slot mapping was saved but re-pointing usage failed, so
    Moonraker still charges a spool that is loaded nowhere. A pointer naming
    a spool no record loads is stale; the recorded active spool replaces it,
    with resume_usage's verified readback. A pointer that names a loaded
    spool is consistent and is left alone, an empty pointer charges no one
    and is left alone (a deliberate suspension is not sync's to undo), and
    nothing is touched while the printer is busy — re-pointing mid-print
    would corrupt the running print's accounting.
    """
    if printer_state(mr) in ("printing", "unknown"):
        return "Filament charging: left alone while the printer is busy"
    try:
        active = active_usage_spool(mr)
    except Exception:
        return "Filament charging: could not be checked — try again"
    if active is None:
        return "Filament charging: no spool is being charged"
    state = load_state(state_path, printer_id=printer_id)
    if active in _loaded_spool_ids(state):
        return f"Filament charging: spool #{active} — matches the record"
    target = (state.get("spool") or {}).get("spoolman_id")
    if not isinstance(target, int) or isinstance(target, bool):
        return (f"Filament charging: spool #{active} is no longer loaded and no replacement "
                "is recorded — load the new spool with `/spool change`")
    try:
        resume_usage(target, mr)
    except Exception:
        return f"Filament charging: could not be re-pointed to spool #{target} — try again"
    return f"Filament charging: was pointing at spool #{active} (no longer loaded); re-pointed to #{target}"


def sync_slot_screen(slot: int, *, printer_id: str | None = None) -> str:
    """Push one slot's Spoolman material and color to the printer screen (#795 'Set screen')."""
    rec = (load_state(printer_id=printer_id).get("filament_slots") or {}).get(str(slot)) or {}
    if not rec.get("spoolman_id") or not rec.get("hex"):
        return "unsupported"
    if printer_id:
        return push_screen(slot, rec.get("material") or "", rec["hex"], mr=moonraker_for(printer_id),
                           pending_path=_pending_path(None, printer_id), adapter=_printer_adapter(printer_id))
    return push_screen(slot, rec.get("material") or "", rec["hex"])


def _lane_names_other_live_spool(slot: int, spool_id: int, *, mr: Client,
                                 spools: dict[int, dict[str, Any]] | None) -> dict[str, Any] | None:
    """The live spool the slot's lane names when it is not ``spool_id``, else None (#2186).

    ``spools`` is Spoolman's list by id, archived included; None when the
    list could not be read, and then a lane naming another spool counts as
    live: Spoolman cannot say that spool is gone, so it may be loaded.
    """
    readable, found = _lane_spool_id(mr, slot)
    if not readable or found is None or not str(found).isdigit():
        return None
    try:
        found_id = int(str(found))
    except ValueError:
        return None
    if found_id == int(spool_id):
        return None
    if spools is None:
        return {"id": found_id}
    other = spools.get(found_id)
    return other if _live_spool(other) else None


def _spools_by_id(client: Client) -> dict[int, dict[str, Any]] | None:
    try:
        rows = _call_client(client, "GET", "/api/v1/spool?allow_archived=true", None)
    except Exception:
        logging.getLogger(__name__).warning("Spool list unreadable for the lane check", exc_info=True)
        return None
    if not isinstance(rows, list):
        return None
    return {int(row["id"]): row for row in rows if isinstance(row, dict) and row.get("id") is not None}


def repair_lane_links(state: dict[str, Any], *, mr: Client = moonraker, client: Client = spoolman,
                      printer_id: str | None = None, state_path: Path | None = None) -> list[str]:
    """Relink each bound slot's screen lane to Print Handy's record, from chat (print #137, #138).

    Reads the lane record, rewrites only ``lane<slot>`` when it names a
    spool that cannot be loaded (a deleted or archived one), and reads it
    back. A lane naming another live spool is the conflict reconcile asks
    the operator about (#2186): it is never relinked here; the conflict is
    opened (or kept) and its question asked again. Software only: no
    printer command and no screen-owned field is touched. Printers without
    a writable lane namespace report nothing.
    """
    if _lane_data_write_refusal(printer_id) is not None or _toolhead_lane_namespace(printer_id):
        return []
    out: list[str] = []
    open_conflicts = open_lane_conflicts(printer_id, state_path=state_path)
    spools: dict[int, dict[str, Any]] | None = None
    listed = False
    for slot in SLOTS:
        rec = (state.get("filament_slots") or {}).get(str(slot)) or {}
        sid = rec.get("spoolman_id")
        if not sid:
            continue
        try:
            spool = client("GET", f"/api/v1/spool/{int(sid)}", None)
            if not isinstance(spool, dict) or spool.get("archived"):
                continue
            if not listed:
                spools, listed = _spools_by_id(client), True
            other = _lane_names_other_live_spool(slot, int(sid), mr=mr, spools=spools)
            if other is not None:
                # /spool sync is an explicit request: the question is asked again.
                entry = open_lane_conflict(printer_id, slot, lane_spool=other,
                                           recorded_spool=spool, state_path=state_path,
                                           ask_again=True)
                out.append(lane_conflict_line(entry))
                continue
            if slot in open_conflicts:
                # The lane no longer names the other spool: nothing is left to ask.
                settle_lane_conflict(printer_id, slot, state_path=state_path)
            link = verify_lane_link(slot, spool, mr=mr)
        except Exception:
            # One slot's lookup failing must not stop the other slots' repair.
            logging.getLogger(__name__).warning(
                "Could not repair the screen lane link for slot %s", slot, exc_info=True)
            continue
        if link["status"] == "repaired":
            out.append(f"Slot {slot}: screen lane relinked to spool #{sid}")
        elif link["status"] == "stale":
            out.append(f"Slot {slot}: screen lane still names spool #{link.get('found')}; "
                       f"advisory, run `/spool sync` again")
    return out


def relink_slot_lane(slot: int, *, expected_spool_id: int | None = None, client: Client = spoolman,
                     mr: Client = moonraker, state_path: Path | None = None,
                     printer_id: str | None = None) -> dict[str, Any]:
    """Relink one slot's screen lane to the spool Print Handy records there (#1886 "Keep").

    The repair ``/spool sync`` makes for every slot, for one: the lane key
    is rewritten when it names another spool and read back, screen-owned
    fields kept, no printer command sent. ``expected_spool_id`` is the
    spool the notice named as recorded; when the slot holds another one
    now, nothing is written. Returns ``{"slot", "spool_id", "status"}``,
    where status is a :func:`verify_lane_link` status, ``changed`` (the
    record moved on), ``unsupported`` or ``unknown`` (no live spool).
    """
    slot = int(slot)
    rec = (load_state(state_path, printer_id=printer_id).get("filament_slots") or {}) \
        .get(str(slot)) or {}
    sid = rec.get("spoolman_id")
    out: dict[str, Any] = {"slot": slot, "spool_id": sid, "expected": expected_spool_id}
    if expected_spool_id is not None and (sid is None or int(sid) != int(expected_spool_id)):
        return {**out, "status": "changed"}
    if _lane_data_write_refusal(printer_id) is not None or _toolhead_lane_namespace(printer_id):
        return {**out, "status": "unsupported"}
    try:
        spool = client("GET", f"/api/v1/spool/{int(sid)}", None) if sid else None
    except Exception as exc:
        logging.getLogger(__name__).warning("Could not read spool #%s to relink slot %s: %s",
                                            sid, slot, exc)
        spool = None
    if not isinstance(spool, dict) or spool.get("archived"):
        return {**out, "status": "unknown"}
    return {**out, "status": verify_lane_link(slot, spool, mr=mr)["status"]}


def relink_text(out: dict[str, Any]) -> str:
    slot, sid, status = out["slot"], out.get("spool_id"), out["status"]
    if status in ("verified", "repaired"):
        return (f"Slot {slot}: kept spool #{sid}, Print Handy's record. The screen lane now names "
                "it; nothing was sent to the printer.")
    if status == "changed":
        now = f"spool #{sid}" if sid else "no spool"
        return (f"Slot {slot} now holds {now}, not spool #{out.get('expected')}, so the screen "
                "lane was left alone. Run `/spool sync` to relink it to the current record.")
    if status == "stale":
        return (f"Slot {slot}: kept spool #{sid}, but the screen lane still names another spool "
                "after a rewrite. Run `/spool sync` to try again.")
    if status == "unsupported":
        return f"Slot {slot}: kept spool #{sid}. This printer's screen lanes are not Print Handy's to write."
    return (f"Slot {slot}: kept the record, but its spool could not be read, so the screen lane "
            "was not relinked. Run `/spool sync` to try again.")


def move_spool(from_slot: int, to_slot: int, spool_id: int, *,
               expected_prior_spool_id: int | None = None, expect_empty: bool = False,
               client: Client = spoolman, mr: Client = moonraker, state_path: Path | None = None,
               printer_id: str | None = None) -> dict[str, Any]:
    """Move a bound spool from one slot to another, the replaced spool to the shelf (#1886 "Move").

    Both slots are re-checked before anything is written: ``from_slot``
    must still hold ``spool_id`` and ``to_slot`` the spool the operator's
    prompt named (``expected_prior_spool_id``), or nothing when
    ``expect_empty``. With neither, what ``to_slot`` holds was not known
    when the operator was asked, so nothing is moved. Then ``from_slot`` is
    unassigned (``unbind_slot``) and the spool is bound into ``to_slot``
    with the shelf disposition. Inventory only, like the insertion prompt:
    no printer command is sent.
    """
    from_slot, to_slot, spool_id = int(from_slot), int(to_slot), int(spool_id)
    if from_slot == to_slot:
        raise SpoolError(f"spool #{spool_id} is already in slot {to_slot}. Nothing changed")
    slots = load_state(state_path, printer_id=printer_id).get("filament_slots") or {}
    held = (slots.get(str(from_slot)) or {}).get("spoolman_id")
    if held is None or int(held) != spool_id:
        raise SpoolError(f"slot {from_slot} no longer holds spool #{spool_id}. Nothing changed")
    prior = (slots.get(str(to_slot)) or {}).get("spoolman_id")
    if expected_prior_spool_id is not None:
        if int(prior or 0) != int(expected_prior_spool_id):
            now = f"spool #{prior}" if prior else "no spool"
            raise SpoolError(f"slot {to_slot} now holds {now}, not spool #{expected_prior_spool_id}. "
                             "Nothing changed")
    elif expect_empty:
        if prior:
            raise SpoolError(f"slot {to_slot} now holds spool #{prior}; it was empty when you were "
                             "asked. Nothing changed")
    else:
        raise SpoolError(f"what slot {to_slot} holds was not known when you were asked, so "
                         "nothing was moved. Run `/spool sync` and try again. Nothing changed")
    unbound = unbind_slot(from_slot, client=client, mr=mr, state_path=state_path,
                          printer_id=printer_id, note=f"Moved to slot {to_slot} from chat")
    try:
        bound = bind_slot(to_slot, spool_id, client=client, mr=mr, state_path=state_path,
                          printer_id=printer_id, note=f"Moved from slot {from_slot} from chat",
                          push_screen_update=False,
                          expected_prior_spool_id=int(prior) if prior else None)
    except Exception as exc:
        raise SpoolError(f"slot {from_slot} was emptied and spool #{spool_id} is on the shelf, but "
                         f"binding it into slot {to_slot} failed: {exc} Load it with "
                         f"`/spool change {to_slot} {spool_id}`") from exc
    return {"from_slot": from_slot, "to_slot": to_slot, "spool_id": spool_id,
            "unbound": unbound, "bound": bound}


def move_text(result: dict[str, Any]) -> str:
    prior = result["bound"].get("prior_spool_id")
    shelf = f" Spool #{prior} went back to the shelf." if prior else ""
    return (f"Moved spool #{result['spool_id']} from slot {result['from_slot']} to slot "
            f"{result['to_slot']}; slot {result['from_slot']} is now empty.{shelf} Inventory "
            "updated; nothing was sent to the printer.")


def sync_all_screens(*, mr: Client = moonraker, state_path: Path | None = None,
                     pending_path: Path | None = None, printer_id: str | None = None,
                     client: Client | None = None) -> list[str]:
    state = load_state(state_path, printer_id=printer_id)
    out = []
    for slot in SLOTS:
        rec = (state.get("filament_slots") or {}).get(str(slot)) or {}
        if not rec.get("spoolman_id"):
            out.append(f"Slot {slot}: no spool mapped, screen left alone")
            continue
        try:
            if printer_id:
                pushed = push_screen(slot, rec.get('material') or '', rec.get('hex') or '', mr=mr,
                                      pending_path=_pending_path(pending_path, printer_id),
                                      adapter=_printer_adapter(printer_id))
            else:
                pushed = push_screen(slot, rec.get('material') or '', rec.get('hex') or '', mr=mr, pending_path=pending_path)
            note = (screen_fallback_note(rec.get('material') or '', _printer_adapter(printer_id))
                    if pushed in ("pushed", "deferred") else None)
            out.append(f"Slot {slot}: {pushed}" + (f" ({note})" if note else ""))
        except Exception as exc:
            out.append(f"Slot {slot}: the screen could not be updated — try again")
    out.extend(repair_lane_links(state, mr=mr, client=client or spoolman, printer_id=printer_id,
                                 state_path=state_path))
    # /spool sync is also the recovery bind_slot names when re-pointing usage
    # failed (P2-179): it must repair the charging, not just the screens.
    out.append(repair_usage_spool(mr=mr, state_path=state_path, printer_id=printer_id))
    return out


# ---------------------------------------------------------------- inventory

def list_text(*, client: Client = spoolman, state_path: Path | None = None,
              printer_id: str | None = None) -> str:
    state = load_state(state_path, printer_id=printer_id)
    spools = client("GET", "/api/v1/spool?allow_archived=false", None) or []
    by_id = {s.get("id"): s for s in spools if isinstance(s, dict)}
    lines = ["**Loaded**"]
    loaded = set()
    for slot in SLOTS:
        rec = (state.get("filament_slots") or {}).get(str(slot)) or {}
        sid = rec.get("spoolman_id")
        live = by_id.get(sid) or {}
        grams = live.get("remaining_weight")
        g = f"; {grams:.0f} g" if isinstance(grams, (int, float)) else ""  # the label has its own comma
        shown = spool_nickname(live) or rec.get('name') or '?'
        lines.append(f"Slot {slot}: #{sid} {shown}{g}" if sid else f"Slot {slot}: empty")
        if sid:
            loaded.add(sid)
    shelf = [s for s in spools if s.get("id") not in loaded]
    lines.append("**Shelf**")
    for s in sorted(shelf, key=lambda s: s.get("id") or 0):
        f = s.get("filament") or {}
        grams = s.get("remaining_weight")
        g = f"; {grams:.0f} g" if isinstance(grams, (int, float)) else ""  # the label has its own comma
        from .discord_print_summary import filament_label
        own = spool_nickname(s)
        label = f"{own} ({filament_label(f.get('name'), f.get('material'), '?')})" if own \
            else filament_label(f.get('name'), f.get('material'), '?')
        lines.append(f"#{s['id']} {label}{g}".rstrip())
    if not shelf:
        lines.append("(nothing on the shelf)")
    lines.append("Guided: `/spool` walks you through adding or changing a spool with buttons · "
                 "One-shot: `/spool change <slot> <spool#>` · `/spool new brand, material, color, grams[, hex]` · "
                 "`/spool shelve <slot>` · `/spool rename <spool#> <name>` · `/spool archive <spool#>`")
    return "\n".join(lines)


def _loaded_line(label: str, rec: dict[str, Any], live: dict[str, Any], amounts_known: bool) -> str:
    """One loaded location's line for loaded_text (#744).

    The live Spoolman spool wins for identity and amounts; the hardware
    record is the fallback for both, and is all there is when Spoolman
    did not answer. A percent is shown only when the spool's initial
    weight is known — it is never estimated from the record's snapshot.
    """
    from .discord_print_summary import filament_label
    sid = rec.get("spoolman_id")
    filament = live.get("filament") or {}
    brand = str((filament.get("vendor") or {}).get("name") or "").strip()
    name = filament_label(filament.get("name"), filament.get("material")) or str(rec.get("name") or "").strip()
    if not name and (rec.get("color") or rec.get("material")):
        name = filament_label(rec.get("color"), rec.get("material"))
    hex_code = screen_hex(filament.get("color_hex")) or screen_hex(rec.get("hex"))
    who = f"#{sid} " if sid is not None else ""
    if brand and name and brand.casefold() not in name.casefold():
        who += f"{brand} "
    line = f"{label}: {who}{name or 'spool'}"
    if hex_code:
        line += f" (#{hex_code})"
    if not amounts_known:
        return line + " — amount unavailable (Spoolman did not answer)"
    grams = live.get("remaining_weight")
    if not isinstance(grams, (int, float)):
        return line + " — amount unknown"
    line += f" — {grams:.0f} g left"
    initial = live.get("initial_weight")
    if isinstance(initial, (int, float)) and initial > 0:
        line += f" ({grams / initial * 100:.0f}% of {initial:.0f} g)"
    else:
        line += " (percent unknown: the spool's starting weight is not recorded)"
    return line


def _names_filament(rec: dict[str, Any]) -> bool:
    return bool(rec.get("name") or rec.get("material") or rec.get("color"))


def loaded_slot_text(slot: int, *, printer_id: str, client: Client | None = None) -> str:
    """One physical slot, using the same hardware record and formatter as loaded_text.

    Read only: disagreeing Spoolman claims are reported, not reconciled here.
    A cached binding is useful during an outage, but is not a live verification.
    """
    label = f"Slot {slot}"
    if slot < 1:
        return f"{label}: slot numbers start at 1."
    state = load_state(printer_id=printer_id)
    slots = state.get("filament_slots") or {}
    rec = slots.get(str(slot)) or {}
    sid = rec.get("spoolman_id")
    if isinstance(sid, bool) or not isinstance(sid, int) or sid < 1:
        sid = None
    try:
        spools = (client or spoolman)("GET", "/api/v1/spool?allow_archived=false", None) or []
    except Exception:
        # Fail-soft per #387, but never silent (#1467): the cause is logged.
        logging.getLogger(__name__).warning(
            "Spoolman lookup for %s on printer %s failed; answering from the cached record",
            label, printer_id, exc_info=True)
        if sid is not None:
            return _loaded_line(label, rec, {}, False) + " (cached binding, not verified live)"
        if _names_filament(rec):
            return f"{label}: filament recorded, but no spool ID is bound; Spoolman unavailable."
        return f"{label}: no cached spool binding; Spoolman unavailable."
    by_id = {s.get("id"): s for s in spools if isinstance(s, dict)}
    claims = {s["id"] for s in by_id.values()
              if isinstance(s.get("id"), int) and not isinstance(s["id"], bool)
              and spool_ph_slot(s) == (printer_id, slot)}
    if sid is not None:
        live = by_id.get(sid)
        other_claim = spool_ph_slot(live)
        if claims - {sid} or (other_claim and other_claim != (printer_id, slot)):
            ids = ", ".join(f"#{n}" for n in sorted(claims)) or "none"
            return (f"{label}: records disagree. Cached binding #{sid}; "
                    f"Spoolman slot claims: {ids}. Current spool not verified.")
        if live is None:
            return f"{label}: cached spool #{sid} is not in active Spoolman records; current spool not verified."
        return _loaded_line(label, rec, live, True)
    if claims:
        ids = ", ".join(f"#{n}" for n in sorted(claims))
        return (f"{label}: Spoolman claims {ids}, but the printer record has no matching binding. "
                "Current spool not verified.")
    if _names_filament(rec):
        return f"{label}: {rec.get('name') or rec.get('color') or rec.get('material')} is recorded, but no spool ID is bound."
    if str(slot) in slots or (slots and slot in SLOTS):
        return f"{label}: empty (no spool recorded)."
    return f"{label}: no slot record available; no spool ID verified."


def loaded_text(*, client: Client = spoolman, state_path: Path | None = None,
                printer_id: str | None = None) -> str:
    """What is loaded on one printer, where, and how much is left (#744).

    The loaded-only companion to list_text: no shelf, so the answer is
    not buried in inventory nobody asked about. Locations come from the
    hardware record Print Handy already keeps — the slot map (shown over
    the same SLOTS range as list_text once a map exists, extra recorded
    slots included) plus the active spool when it sits outside the map
    (a single-spool printer's one position). A slot whose record names
    filament but binds no spool is reported as loaded-but-unrecorded,
    never silently dropped. Fail-soft per #387: a Spoolman that does not
    answer costs the amounts, never the answer — locations and spools
    are still reported from the record, with amounts named unavailable.
    """
    state = load_state(state_path, printer_id=printer_id)
    amounts_known = True
    by_id: dict[Any, dict[str, Any]] = {}
    try:
        spools = client("GET", "/api/v1/spool?allow_archived=false", None) or []
        by_id = {s.get("id"): s for s in spools if isinstance(s, dict)}
    except Exception:
        amounts_known = False
    slots = state.get("filament_slots") or {}
    locations: list[tuple[str, dict[str, Any]]] = []
    if slots:
        keys = {int(k) for k in slots if str(k).isdigit()}
        for slot in sorted(set(SLOTS) | keys):
            locations.append((f"Slot {slot}", dict(slots.get(str(slot)) or {})))
    active = state.get("spool") or {}
    active_id = active.get("spoolman_id")
    bound_ids = {rec.get("spoolman_id") for _label, rec in locations}
    if active_id is not None and active_id not in bound_ids:
        locations.append(("Spool", dict(active)))
    elif active_id is None and not slots and _names_filament(active):
        # A single-spool printer whose record names its filament but binds no Spoolman spool
        # (the Bambu A1 fixture): report it as loaded, never as an empty printer.
        locations.append(("Spool", dict(active)))
    lines = ["**Loaded filament**"]
    if not locations:
        lines.append("Nothing is recorded as loaded on this printer.")
    for label, rec in locations:
        sid = rec.get("spoolman_id")
        if sid is None:
            if _names_filament(rec):
                from .discord_print_summary import filament_label
                what = (str(rec.get("name") or "").strip()
                        or filament_label(rec.get("color"), rec.get("material")) or "filament")
                hint = (f"`/spool change {label.rsplit(' ', 1)[-1]} <spool#>` records which one"
                        if label.startswith("Slot") else "record it with `/spool`")
                lines.append(f"{label}: {what} is recorded here, but no spool is bound to it, "
                             f"so the amount left is unknown — {hint}")
            else:
                lines.append(f"{label}: empty")
            continue
        lines.append(_loaded_line(label, rec, by_id.get(sid) or {}, amounts_known))
    lines.append("Full inventory, shelf included: `/spool list`")
    return "\n".join(lines)


def filament_types(*, client: Client = spoolman) -> list[dict[str, Any]]:
    """The filament types the Spoolman database already knows (#475).

    One entry per distinct (brand, material, colour): the guided new-spool
    flow offers these so a known type supplies its colour and hex from the
    database instead of asking the user to re-type them.
    """
    rows = client("GET", "/api/v1/filament", None) or []
    seen: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("id") is None:
            continue
        brand = str((row.get("vendor") or {}).get("name") or "").strip()
        material = str(row.get("material") or "").strip()
        color = str(row.get("name") or "").strip()
        key = (brand.casefold(), material.casefold(), color.casefold())
        if key in seen:
            continue
        seen[key] = {"filament_id": int(row["id"]), "brand": brand or None,
                     "material": material, "color": color,
                     "hex": screen_hex(row.get("color_hex"))}
    return sorted(seen.values(),
                  key=lambda t: ((t["brand"] or "").casefold(), t["material"].casefold(),
                                 t["color"].casefold()))


def next_spool_id(*, client: Client = spoolman) -> int:
    """The spool number the next created spool will get: max id + 1, archived included."""
    rows = client("GET", "/api/v1/spool?allow_archived=true", None) or []
    ids = [int(row["id"]) for row in rows
           if isinstance(row, dict) and isinstance(row.get("id"), int) and not isinstance(row.get("id"), bool)]
    return max(ids) + 1 if ids else 1


def shelf_spools(*, client: Client = spoolman, state_path: Path | None = None,
                 printer_id: str | None = None) -> list[dict[str, Any]]:
    """Live spools that are not loaded in any slot, sorted by number (#475)."""
    state = load_state(state_path, printer_id=printer_id)
    loaded = _loaded_spool_ids(state)
    rows = client("GET", "/api/v1/spool?allow_archived=false", None) or []
    out = []
    for row in rows:
        if not isinstance(row, dict) or row.get("id") is None or int(row["id"]) in loaded:
            continue
        filament = row.get("filament") or {}
        grams = row.get("remaining_weight")
        out.append({"spool_id": int(row["id"]),
                    "name": spool_nickname(row) or str(filament.get("name") or f"Spool #{row['id']}"),
                    "material": str(filament.get("material") or ""),
                    "remaining_grams": float(grams) if isinstance(grams, (int, float)) else None})
    return sorted(out, key=lambda s: s["spool_id"])


def parse_new(text: str) -> dict[str, Any]:
    parts = [p.strip() for p in str(text or "").split(",")]
    if len(parts) < 4:
        raise SpoolError("format: /spool new brand, material, color, grams[, hex]  e.g. Sunlu, PLA+, Matte White, 1000, FFFFFF")
    brand, material, color, grams = parts[:4]
    try:
        g = float(re.sub(r"[^0-9.]", "", grams))
    except ValueError:
        g = 0
    if not material or not color or g <= 0:
        raise SpoolError("material, color, and a positive full starting weight in grams are required")
    hx = screen_hex(parts[4]) if len(parts) > 4 else None
    if len(parts) > 4 and parts[4] and hx is None:
        raise SpoolError(f"{parts[4]!r} is not a hex color (e.g. 0C6283, #0C6283 or #FFF)")
    return {"brand": brand or None, "material": material, "color": color, "grams": round(g, 1), "hex": hx}


def spec_color(spec: dict[str, Any]) -> tuple[str | None, tuple[str, ...], str | None]:
    """The color code a new spool records: (hex, multi hexes, source).

    An explicit hex (typed, a picked swatch, a label read) wins; otherwise
    it is derived from the color name (the operator never
    types hex). A name that lists several colors ("rose red blue green")
    records its first color as the swatch plus every color as the
    multi-color list. Nothing derivable returns (None, (), None): the
    walkthrough asks with swatch buttons before it gets here, and a one-shot
    command leaves Spoolman's color empty rather than inventing one.
    """
    given = screen_hex(spec.get("hex"))
    if given:
        return given, (), "given"
    guess = filament_color.derive(spec.get("color"), spec.get("material"))
    if guess is None:
        return None, (), None
    return guess.hex, guess.multi_hexes, "name"


def create_spool(spec: dict[str, Any], *, client: Client = spoolman) -> dict[str, Any]:
    """Create a spool on the shelf, reusing a matching filament type when one exists.

    The new spool always gets a color code when one can be worked out
    (spec_color); a reused filament type that has none gets it filled in,
    never replaced.
    """
    # One spelling per material, color and brand, so no entry path mints a
    # near-duplicate filament type ("pla plus" next to "PLA+", "Black PLA"
    # next to "Black"). An unknown material is refused, not stored.
    try:
        spec = spool_canon.canonical_spec(spec)
    except spool_canon.SpecError as exc:
        raise SpoolError(str(exc)) from None
    color_hex, multi_hexes, color_source = spec_color(spec)
    if color_hex:
        spec = {**spec, "hex": color_hex}
    filaments = client("GET", "/api/v1/filament", None) or []
    match = spool_canon.find_filament(filaments, spec)
    reused = True
    if match is None:
        reused = False
        body = {"name": spec["color"], "material": spec["material"], "diameter": 1.75,
                "density": 1.24, "weight": spec["grams"]}
        # Label temperatures from a spool photo (#514) are recorded on the
        # filament as its Spoolman temperatures — data, not authority: the
        # temperature resolution already lets a filament's recorded temps
        # win over material defaults for every material, and the #512
        # variant adjustments never override recorded data. A reused
        # filament keeps the temps it already has; they are not rewritten.
        if spec.get("nozzle_temp") is not None:
            body["settings_extruder_temp"] = spec["nozzle_temp"]
        if spec.get("bed_temp") is not None:
            body["settings_bed_temp"] = spec["bed_temp"]
        if spec.get("hex"):
            body["color_hex"] = spec["hex"]
        if spec.get("brand"):
            vendors = client("GET", "/api/v1/vendor", None) or []
            # Compare canonical brand names, so an existing "Bambu" vendor is
            # reused for "Bambu Lab" rather than split into a second vendor
            # (review of #879; the same comparison find_filament uses).
            wanted = (spool_canon.canonical_brand(spec["brand"]) or spec["brand"]).casefold()
            vendor = next((v for v in vendors
                           if (spool_canon.canonical_brand(str(v.get("name") or "")) or "").casefold() == wanted), None)
            if vendor is None:
                vendor = client("POST", "/api/v1/vendor", {"name": spec["brand"]})
            body["vendor_id"] = vendor["id"]
        match = client("POST", "/api/v1/filament", body)
    if reused and color_hex and not first_hex_of(match):
        # A filament type created before color codes were always recorded:
        # fill the gap, best effort. A valid hex already there is left alone.
        try:
            client("PATCH", f"/api/v1/filament/{match['id']}", {"color_hex": color_hex})
        except Exception:
            __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    if not reused and len(multi_hexes) > 1:
        # A multi-color name also records every color, best effort: the
        # representative swatch above is what slicing and the screen use.
        try:
            client("PATCH", f"/api/v1/filament/{match['id']}",
                   {"multi_color_hexes": ",".join(multi_hexes), "multi_color_direction": "longitudinal"})
        except Exception:
            __import__("logging").getLogger(__name__).warning("Suppressed exception in best-effort runtime operation", exc_info=True)
    # A purchase intake (#801) records what the roll cost and where it was
    # bought: Spoolman's own price field, and the purchase URL appended to
    # the created-spool comment (the watcher reads that comment's head, so
    # a purchase spool is still recognized as Print Handy-made).
    comment = CREATED_SPOOL_COMMENT
    if spec.get("purchase_url"):
        comment = f"{CREATED_SPOOL_COMMENT}; purchased: {spec['purchase_url']}"
    body = {"filament_id": match["id"], "initial_weight": spec["grams"],
            "remaining_weight": spec["grams"],
            "location": SHELF, "lot_nr": spec.get("lot"), "comment": comment}
    if spec.get("price") is not None:
        body["price"] = spec["price"]
    created = client("POST", "/api/v1/spool", body)
    return {"spool_id": created["id"], "filament_id": match["id"], "reused_filament": reused,
            "hex": color_hex, "hex_source": color_source}


REFILL_SPOOL_COMMENT = "added from Discord: new roll of the same filament after a runout"


def fresh_spool_like(spool_id: int, *, client: Client = spoolman) -> dict[str, Any]:
    """A full new roll of the filament type ``spool_id`` uses (runout "Same type").

    The spool that ran out is empty, so continuing to charge it is wrong; the
    operator loaded another roll of the same product. Copies the filament type,
    starting weight and price; leaves the old spool alone (bind_slot depletes it).
    """
    old = client("GET", f"/api/v1/spool/{int(spool_id)}", None) or {}
    filament = old.get("filament") or {}
    if filament.get("id") is None:
        raise SpoolError(f"spool #{spool_id} has no filament type to copy; answer New spool instead")
    grams = old.get("initial_weight") or filament.get("weight")
    try:
        grams = float(grams)
    except (TypeError, ValueError):
        grams = 0.0
    if grams <= 0:
        raise SpoolError(f"spool #{spool_id} has no starting weight to copy; answer New spool instead")
    body = {"filament_id": filament["id"], "initial_weight": grams, "remaining_weight": grams,
            "location": SHELF, "comment": REFILL_SPOOL_COMMENT}
    if old.get("price") is not None:
        body["price"] = old["price"]
    created = client("POST", "/api/v1/spool", body)
    return {"spool_id": created["id"], "filament_id": filament["id"], "grams": grams}


def first_hex_of(filament: dict[str, Any] | None) -> str | None:
    """A filament's single color code: color_hex, else its first multi color."""
    filament = filament or {}
    return (filament_color.normalize_hex(filament.get("color_hex"))
            or filament_color.first_hex(filament.get("multi_color_hexes")))
