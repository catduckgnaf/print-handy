"""Web UI spool management endpoints and page (#789).

``GET /api/printers/<id>/spools`` is the #744 loaded view as JSON: the
printer's slots with their assigned spool (id, name, material, color,
remaining weight and percent where known), plus the unassigned spools
on the shelf, from Spoolman. Slot assignment is read from the Spoolman
``ph_slot`` extra field (#798) — the reconciled state — with the local
slot cache as the fallback for assignments Spoolman does not hold yet
(the next reconcile seeds them), and duplicate or archived claims are named as
conflicts in the response instead of silently picking a winner.

``POST /api/printers/<id>/spools/{assign,swap,unassign,add,edit,sync}``
makes the changes, always through the operations Discord uses — never
a second state store:

- assign goes through :func:`print_handy.runtime.spool_sync.bind_slot`
  (a replaced spool goes back on the shelf, bind_slot's default);
- swap goes through ``spool_sync.swap_slots`` and unassign through
  ``spool_sync.unbind_slot``, the primitives beside ``bind_slot``;
- add reuses ``spool_sync.create_spool`` (the #512 creation path,
  without the chat walkthrough);
- edit writes the spool's Spoolman record through the Spoolman client:
  remaining weight and archive/unarchive on the spool itself, and
  name, material, color and brand/vendor on its filament record (the
  record Spoolman's own UI edits; every spool of that filament type
  shares it, which the response says out loud);
- sync runs ``spool_sync.sync_external_spoolman`` for that printer: a slot
  only the local record holds is written to Spoolman, then reconcile.

Guard posture mirrors the print controls (#708, controls.py): every
POST first checks ``[webui] controls_enabled`` and answers 403 with
the controls off reason while it is off, sending nothing; the server
additionally requires the ``X-WebUI-Token`` header for API POSTs (a
login session never authorizes one), exactly as for control POSTs.
Every operation names its printer in the path; there is no
default-printer fallback anywhere — an unknown id is a 404 on every
route. Refusals are named in the response: unknown spool or slot,
reconcile conflicts, and the SpoolError wording bind_slot itself uses.

Mid-print posture is Discord's, unchanged: the chat flows place no
extra refusal on an assignment change while a print runs — bind_slot
is an inventory write whose screen push defers while printing and
whose usage repair (in reconcile) leaves a busy printer alone — so
these endpoints inherit exactly that behavior by calling the same
functions, and invent no new rule.

The #801 hook: ``purchase/propose`` / ``purchase/create`` back the
Spools page's paste-a-link action. A link is proposed through
``purchase_intake.propose_from_link`` only when an AI route is
configured; with none, the action refuses plainly naming why (and the
page omits the form). Nothing is created by proposing: creation runs
``purchase_intake.create_purchase`` only after the page's explicit
Create action posts the proposed lines back.

Each function returns ``(http_code, body)`` in the Web UI's ``{ok,
reason}`` shape. ``client`` (the Spoolman transport), ``mr`` (the
Moonraker transport) and the state paths are injectable for tests,
which use fakes only.
"""
from __future__ import annotations


import html
import json
import logging
import math
from urllib.parse import quote

from .. import settings
from ..runtime import purchase_intake, spool_sync
from . import controls as controls_module
from . import shell
from . import swatch as swatch_module

log = logging.getLogger(__name__)

ACTIONS = ("assign", "swap", "unassign", "add", "edit", "sync")
PURCHASE_ACTIONS = ("purchase/propose", "purchase/create")
SLOTS = spool_sync.SLOTS

NO_AI_REASON = ("purchase link intake needs an AI route, and none is configured: "
                "set vision.ai_enabled to true and configure the one AI endpoint "
                "([llm] chat_url and model) to use it. Nothing was created.")


class SpoolsError(Exception):
    """A refusal with its HTTP code; nothing was changed."""

    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code
        self.reason = reason


# ------------------------------------------------------------------ plumbing

def _client(client):
    return spool_sync.spoolman if client is None else client


def _mr(mr, printer_id):
    return spool_sync.moonraker_for(printer_id) if mr is None else mr


def _resolve_read(data, printer_id):
    try:
        return settings.by_id(printer_id, data)
    except settings.SettingsError:
        raise SpoolsError(404, f"no printer with id {printer_id!r} is configured") from None


def _resolve_write(data, printer_id):
    """The #708 guard, in controls.py's order: the off switch first,
    then the named printer (an unknown id is a 404, never a fallback)."""
    if not controls_module.controls_enabled(data):
        raise SpoolsError(403, controls_module.OFF_REASON)
    return _resolve_read(data, printer_id)


def _call(func, *args, **kwargs):
    """Run one spool operation, mapping its refusals onto HTTP codes.

    spool_sync.SpoolError is a named refusal (unknown spool, archived
    spool, slot conflicts): 409, with its own wording. Any other failure
    from the Spoolman or Moonraker transports is a 502 naming that
    nothing was changed by this call's own bookkeeping layer.
    """
    try:
        return func(*args, **kwargs)
    except spool_sync.SpoolError as refusal:
        raise SpoolsError(409, str(refusal)) from None
    except SpoolsError:
        raise
    except Exception as exc:
        # The exception class/repr is operator noise (#840): it goes to
        # the log, and the wording the operator sees stays plain.
        log.warning("spool operation failed: %s: %s", type(exc).__name__, exc)
        raise SpoolsError(502, "the spool operation did not complete. "
                               "Run the spool sync to converge the slot state.") from None


def _int_field(body, name, *, required=True):
    value = body.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and value == int(value):
            value = int(value)
        elif required:
            raise SpoolsError(400, f"{name} must be a whole number. Nothing changed.")
        else:
            return None
    return int(value)


def _slot_field(body, name="slot"):
    slot = _int_field(body, name)
    if slot not in SLOTS:
        raise SpoolsError(400, f"{name} {slot} is not a slot (slots are "
                               f"{SLOTS[0]}-{SLOTS[-1]}). Nothing changed.")
    return slot


def _body(body):
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise SpoolsError(400, "the request body must be a JSON object. Nothing changed.")
    return body


# ------------------------------------------------------------------ summaries

def spool_summary(row, cache_rec=None):
    """One spool record as the API and the page show it.

    The Spoolman filament record supplies identity (its name is the
    color name, as everywhere in Print Handy); the local slot record
    is the fallback when Spoolman has no row for a cached assignment.
    A percent is given only when the spool's starting weight is
    recorded — never estimated (#744's rule).
    """
    filament = (row or {}).get("filament") or {}
    cache_rec = cache_rec or {}
    remaining = (row or {}).get("remaining_weight")
    if not isinstance(remaining, (int, float)) or isinstance(remaining, bool):
        remaining = cache_rec.get("remaining_grams")
    initial = (row or {}).get("initial_weight")
    percent = None
    if isinstance(remaining, (int, float)) and isinstance(initial, (int, float)) \
            and initial > 0:
        percent = round(remaining / initial * 100, 1)
    vendor = filament.get("vendor") or {}
    color = str(filament.get("name") or cache_rec.get("color") or "").strip()
    material = str(filament.get("material") or cache_rec.get("material") or "").strip()
    from ..runtime.discord_print_summary import filament_label
    name = filament_label(color, material) or str(cache_rec.get("name") or "").strip()
    spool_id = (row or {}).get("id", cache_rec.get("spoolman_id"))
    nickname = spool_sync.spool_nickname(row)
    return {
        "id": int(spool_id) if spool_id is not None else None,
        "name": nickname or name or f"Spool #{spool_id}",
        "nickname": nickname,
        "color": color,
        "material": material,
        "brand": str(vendor.get("name") or "").strip() or None,
        "color_hex": spool_sync.screen_hex(filament.get("color_hex"))
                     or spool_sync.screen_hex(cache_rec.get("hex")),
        "remaining_weight": float(remaining) if isinstance(remaining, (int, float)) else None,
        "initial_weight": float(initial) if isinstance(initial, (int, float)) else None,
        "remaining_percent": percent,
        "archived": bool((row or {}).get("archived")),
        "location": (row or {}).get("location"),
    }


def _load_cache(printer_id, state_path):
    try:
        return spool_sync.load_state(state_path, printer_id=printer_id)
    except Exception:  # no readable cache: Spoolman's claims are the whole view
        return {"filament_slots": {}}


# What the Spools page says when it cannot list spools. Spoolman is a
# separate inventory app, so "not set up" and "set up but not answering"
# get different words and the same way forward: the Spools settings.
NOT_CONFIGURED_REASON = ("Spoolman is not set up yet. Print Handy keeps track of "
                         "your spools in Spoolman, a separate filament inventory app. "
                         "Add your Spoolman address in Settings to use this page.")
UNREACHABLE_REASON = ("Spoolman did not answer, so your spools cannot be listed "
                      "right now.")
SPOOL_SETTINGS_URL = "/config?section=spools"


def spoolman_configured(data, printer_id):
    """True when a Spoolman address is set for this printer (or globally)."""
    try:
        view = settings.view_for(printer_id, data)
    except settings.SettingsError:
        view = data or {}
    return bool(str(((view or {}).get("services") or {}).get("spoolman_url") or "").strip())


def spools_view(data, printer_id, *, client=None, state_path=None):
    """(code, body) for GET /api/printers/<id>/spools."""
    try:
        entry = _resolve_read(data, printer_id)
        if client is None and not spoolman_configured(data, printer_id):
            raise SpoolsError(503, NOT_CONFIGURED_REASON)
        client = _client(client)
        try:
            rows = client("GET", "/api/v1/spool?allow_archived=true", None)
        except Exception as exc:
            log.warning("spool view: Spoolman did not answer: %s: %s",
                        type(exc).__name__, exc)
            raise SpoolsError(502, UNREACHABLE_REASON) from None
        if not isinstance(rows, list):
            log.warning("spool view: Spoolman answered with %s, not a spool list",
                        type(rows).__name__)
            raise SpoolsError(502, UNREACHABLE_REASON)
        spools = [row for row in rows if isinstance(row, dict) and row.get("id") is not None]
        by_id = {int(row["id"]): row for row in spools}
        state = _load_cache(printer_id, state_path)
        cache_slots = state.get("filament_slots") or {}
        claims: dict[int, list[dict]] = {}
        claimed_anywhere: set[int] = set()
        for row in spools:
            parsed = spool_sync.spool_ph_slot(row)
            if parsed is None:
                continue
            claimed_anywhere.add(int(row["id"]))
            if parsed[0] == printer_id:
                claims.setdefault(parsed[1], []).append(row)
        conflicts: list[str] = []
        slot_views = []
        cache_loaded: set[int] = set()
        for slot in SLOTS:
            cache_rec = cache_slots.get(str(slot)) or {}
            if cache_rec.get("spoolman_id") is not None:
                cache_loaded.add(int(cache_rec["spoolman_id"]))
            claimants = claims.get(slot) or []
            live = [row for row in claimants if not row.get("archived")]
            for row in claimants:
                if row.get("archived"):
                    conflicts.append(
                        f"Slot {slot}: spool #{row['id']} is archived but still claims "
                        "this slot in Spoolman — run the sync to clear the claim")
            spool_view = None
            if len(live) > 1:
                ids = " and ".join(f"#{row['id']}" for row in
                                    sorted(live, key=lambda r: int(r["id"])))
                conflicts.append(
                    f"Slot {slot}: spools {ids} both claim this slot in Spoolman — "
                    "neither was picked; run the sync to name the conflict")
            elif len(live) == 1:
                spool_view = spool_summary(live[0], cache_rec)
            elif cache_rec.get("spoolman_id") is not None:
                cached = by_id.get(int(cache_rec["spoolman_id"]))
                spool_view = spool_summary(cached, cache_rec)
            slot_views.append({"slot": slot, "spool": spool_view})
        # The slot question reconcile asked in the printer channel (#2186):
        # assigning the right spool here answers it as well.
        try:
            lane_questions = spool_sync.open_lane_conflicts(printer_id, state_path=state_path)
        except Exception:
            log.warning("spool view: open lane conflicts unreadable", exc_info=True)
            lane_questions = {}
        for _slot, question in sorted(lane_questions.items()):
            conflicts.append(spool_sync.lane_conflict_line(question))
        shelf = [spool_summary(row) for row in
                 sorted(spools, key=lambda r: int(r["id"]))
                 if not row.get("archived") and int(row["id"]) not in claimed_anywhere
                 and int(row["id"]) not in cache_loaded]
        all_spools = [spool_summary(row) for row in
                      sorted(spools, key=lambda r: int(r["id"]))]
    except SpoolsError as refusal:
        return refusal.code, {"ok": False, "reason": refusal.reason}
    return 200, {"ok": True, "id": entry["id"], "name": entry.get("name"),
                 "model": entry.get("model"), "slots": slot_views, "shelf": shelf,
                 "spools": all_spools, "conflicts": conflicts}


# ------------------------------------------------------------------ actions

def assign(data, printer_id, body=None, *, client=None, mr=None,
           state_path=None, pending_path=None):
    """(code, body) for POST /api/printers/<id>/spools/assign.

    Body: ``{"slot": <1-4>, "spool_id": <id>}``. Through bind_slot with
    its default disposition: a replaced spool goes back on the shelf.
    """
    try:
        entry = _resolve_write(data, printer_id)
        body = _body(body)
        slot = _slot_field(body)
        spool_id = _int_field(body, "spool_id")
        result = _call(spool_sync.bind_slot, slot, spool_id,
                       client=_client(client), mr=_mr(mr, printer_id),
                       state_path=state_path, pending_path=pending_path,
                       printer_id=printer_id,
                       note="Bound from the Web UI spools page")
    except SpoolsError as refusal:
        return refusal.code, {"ok": False, "reason": refusal.reason}
    return 200, {"ok": True, "id": entry["id"], "action": "assign", "slot": slot,
                 "spool_id": spool_id, "detail": spool_sync.bind_text(result)}


def swap(data, printer_id, body=None, *, client=None, mr=None,
         state_path=None, pending_path=None):
    """(code, body) for POST /api/printers/<id>/spools/swap.

    Body: ``{"slot_a": <1-4>, "slot_b": <1-4>}``; through swap_slots.
    """
    try:
        entry = _resolve_write(data, printer_id)
        body = _body(body)
        slot_a = _slot_field(body, "slot_a")
        slot_b = _slot_field(body, "slot_b")
        result = _call(spool_sync.swap_slots, slot_a, slot_b,
                       client=_client(client), mr=_mr(mr, printer_id),
                       state_path=state_path, pending_path=pending_path,
                       printer_id=printer_id,
                       note="Swapped from the Web UI spools page")
    except SpoolsError as refusal:
        return refusal.code, {"ok": False, "reason": refusal.reason}
    return 200, {"ok": True, "id": entry["id"], "action": "swap",
                 "slot_a": slot_a, "slot_b": slot_b,
                 "spool_in_a": result["spool_in_a"], "spool_in_b": result["spool_in_b"],
                 "detail": spool_sync.swap_text(result)}


def unassign(data, printer_id, body=None, *, client=None, mr=None,
             state_path=None, pending_path=None):
    """(code, body) for POST /api/printers/<id>/spools/unassign.

    Body: ``{"slot": <1-4>}``; through unbind_slot (clear ph_slot +
    location Shelf + remove the cache record, Spoolman first).
    """
    try:
        entry = _resolve_write(data, printer_id)
        body = _body(body)
        slot = _slot_field(body)
        result = _call(spool_sync.unbind_slot, slot,
                       client=_client(client), mr=_mr(mr, printer_id),
                       state_path=state_path, pending_path=pending_path,
                       printer_id=printer_id,
                       note="Unbound from the Web UI spools page")
    except SpoolsError as refusal:
        return refusal.code, {"ok": False, "reason": refusal.reason}
    return 200, {"ok": True, "id": entry["id"], "action": "unassign", "slot": slot,
                 "spool_id": result["spool_id"],
                 "detail": spool_sync.unbind_text(result)}


def add(data, printer_id, body=None, *, client=None, mr=None,
        state_path=None, pending_path=None):
    """(code, body) for POST /api/printers/<id>/spools/add.

    Body: ``{"brand": ..., "material": ..., "color": ..., "grams": ...,
    "hex": ..., "slot": ...}`` (brand, hex and slot optional). Creates
    one spool through create_spool, the #512 creation path. With a
    ``slot`` the new spool is then loaded into it through bind_slot, the
    assign path (#1374: adding an active spool is one step); without
    one it stays on the shelf.
    """
    try:
        entry = _resolve_write(data, printer_id)
        body = _body(body)
        slot = _slot_field(body) if body.get("slot") not in (None, "") else None
        material = str(body.get("material") or "").strip()
        color = str(body.get("color") or "").strip()
        grams = body.get("grams")
        if isinstance(grams, bool) or not isinstance(grams, (int, float)) or grams != grams \
                or grams <= 0:
            raise SpoolsError(400, "grams must be a positive full starting weight in grams. "
                                   "Nothing was created.")
        if not material or not color:
            raise SpoolsError(400, "material and color are required. Nothing was created.")
        from ..core import spool_canon
        if spool_canon.canonical_material(material) is None:
            raise SpoolsError(400, f"{material!r} is not a known material (pick one of "
                                   f"{', '.join(spool_canon.MATERIALS)}). Nothing was created.")
        material = spool_canon.canonical_material(material)
        hex_code = None
        if body.get("hex"):
            hex_code = spool_sync.screen_hex(body.get("hex"))
            if hex_code is None:
                raise SpoolsError(400, f"{body.get('hex')!r} is not a hex color "
                                       "(e.g. 0C6283). Nothing was created.")
        spec = {"brand": str(body.get("brand") or "").strip() or None,
                "material": material, "color": color, "grams": round(float(grams), 1),
                "hex": hex_code}
        made = _call(spool_sync.create_spool, spec, client=_client(client))
    except SpoolsError as refusal:
        return refusal.code, {"ok": False, "reason": refusal.reason}
    reused = " (existing filament type reused)" if made["reused_filament"] else ""
    reply = {"ok": True, "id": entry["id"], "action": "add",
             "spool_id": made["spool_id"], "filament_id": made["filament_id"],
             "reused_filament": made["reused_filament"]}
    if slot is None:
        reply["detail"] = (f"Created spool #{made['spool_id']} on the shelf{reused}. "
                           "Load it with an assign to a slot.")
        return 200, reply
    try:
        bound = _call(spool_sync.bind_slot, slot, made["spool_id"],
                      client=_client(client), mr=_mr(mr, printer_id),
                      state_path=state_path, pending_path=pending_path,
                      printer_id=printer_id, note="Added and loaded from the Web UI spools page")
    except SpoolsError as refusal:
        # The spool exists; only the load failed. Say both, never hide the new spool.
        return refusal.code, {**reply, "ok": False,
                              "reason": f"Created spool #{made['spool_id']} on the shelf, but "
                                        f"loading it into slot {slot} failed: {refusal.reason}"}
    reply["slot"] = slot
    reply["detail"] = (f"Created spool #{made['spool_id']}{reused} and loaded it into slot {slot}. "
                       + spool_sync.bind_text(bound))
    return 200, reply


def edit(data, printer_id, body=None, *, client=None, mr=None,
         state_path=None, pending_path=None):
    """(code, body) for POST /api/printers/<id>/spools/edit.

    Body: ``{"spool_id": <id>, ...}`` plus any of ``name``, ``material``,
    ``color`` (a color name, or a hex code), ``color_hex``, ``brand``
    (or ``vendor``), ``remaining_weight`` and ``archived``. Only the
    fields present are written. Remaining weight and archived go to
    the spool record; the rest go to its filament record — the record
    Spoolman's own UI edits, shared by every spool of that filament
    type, which the response names.
    """
    try:
        entry = _resolve_write(data, printer_id)
        body = _body(body)
        spool_id = _int_field(body, "spool_id")
        client = _client(client)
        spool = _call(client, "GET", f"/api/v1/spool/{spool_id}", None)
        if not isinstance(spool, dict) or spool.get("id") is None:
            raise SpoolsError(404, f"Spoolman has no spool #{spool_id}. Nothing changed.")
        spool_patch: dict = {}
        filament_patch: dict = {}
        if "remaining_weight" in body:
            weight = body["remaining_weight"]
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) \
                    or weight != weight or weight < 0:
                raise SpoolsError(400, "remaining_weight must be a number of grams, "
                                       "0 or more. Nothing changed.")
            spool_patch["remaining_weight"] = float(weight)
        if "archived" in body:
            if not isinstance(body["archived"], bool):
                raise SpoolsError(400, "archived must be true or false. Nothing changed.")
            spool_patch["archived"] = body["archived"]
        if "nickname" in body:
            nickname = str(body["nickname"] or "").strip()
            if len(nickname) > 60:
                raise SpoolsError(400, "nickname must be 60 characters or fewer. Nothing changed.")
            # An empty nickname clears it; the filament name shows again.
            spool_patch["extra"] = {spool_sync.PH_NICKNAME_FIELD:
                                    json.dumps(nickname) if nickname else None}
        for key in ("name", "material"):
            if key in body:
                text = str(body[key] or "").strip()
                if not text:
                    raise SpoolsError(400, f"{key} must not be empty. Nothing changed.")
                if key == "material":
                    from ..core import spool_canon
                    canon = spool_canon.canonical_material(text)
                    if canon is None:
                        raise SpoolsError(400, f"{text!r} is not a known material (pick one of "
                                               f"{', '.join(spool_canon.MATERIALS)}). Nothing changed.")
                    text = canon
                filament_patch[key] = text
        hex_code = None
        if "color_hex" in body and body["color_hex"] not in (None, ""):
            hex_code = spool_sync.screen_hex(body["color_hex"])
            if hex_code is None:
                raise SpoolsError(400, f"{body['color_hex']!r} is not a hex color "
                                       "(e.g. 0C6283). Nothing changed.")
        if "color" in body and body["color"] not in (None, ""):
            color_hex = spool_sync.screen_hex(body["color"])
            if color_hex is not None:
                if hex_code is not None and color_hex != hex_code:
                    raise SpoolsError(400, "color and color_hex name different color "
                                           "codes. Nothing changed.")
                hex_code = color_hex
            else:
                color_name = str(body["color"]).strip()
                if "name" in filament_patch and filament_patch["name"] != color_name:
                    raise SpoolsError(400, "name and color name different colors: in "
                                           "Spoolman the filament name is the color name, "
                                           "so give only one. Nothing changed.")
                filament_patch["name"] = color_name
        if hex_code is not None:
            filament_patch["color_hex"] = hex_code
        brand = body.get("brand", body.get("vendor"))
        if brand is not None and str(brand).strip():
            brand = str(brand).strip()
            vendors = _call(client, "GET", "/api/v1/vendor", None) or []
            vendor = next((v for v in vendors if isinstance(v, dict)
                           and str(v.get("name") or "").casefold() == brand.casefold()), None)
            if vendor is None:
                vendor = _call(client, "POST", "/api/v1/vendor", {"name": brand})
            filament_patch["vendor_id"] = vendor["id"]
        if not spool_patch and not filament_patch:
            raise SpoolsError(400, "give at least one field to change: nickname, name, material, "
                                   "color, color_hex, brand, remaining_weight or archived. "
                                   "Nothing changed.")
        filament = spool.get("filament") or {}
        filament_id = filament.get("id") or spool.get("filament_id")
        if filament_patch and filament_id is None:
            raise SpoolsError(400, f"spool #{spool_id} has no filament record to edit. "
                                   "Nothing changed.")
        if filament_patch:
            _call(client, "PATCH", f"/api/v1/filament/{int(filament_id)}", filament_patch)
        if spool_patch:
            if "extra" in spool_patch and not spool_sync.ensure_extra_field(
                    client, spool_sync.PH_NICKNAME_FIELD, spool_sync.PH_NICKNAME_FIELD_NAME):
                raise SpoolsError(502, "Spoolman did not accept the nickname field. Nothing changed.")
            _call(client, "PATCH", f"/api/v1/spool/{spool_id}", spool_patch)
            if "remaining_weight" in spool_patch:
                # The end-of-print usage check never rewrites a weight the
                # operator set during the print (#1374).
                from ..runtime import multislot_usage
                multislot_usage.note_weight_set(spool_id)
        updated = _call(client, "GET", f"/api/v1/spool/{spool_id}", None)
    except SpoolsError as refusal:
        return refusal.code, {"ok": False, "reason": refusal.reason}
    detail = f"Spool #{spool_id} updated in Spoolman."
    from ..core.filament_type import format_grams
    if "remaining_weight" in spool_patch:
        detail = f"Spool #{spool_id} now has {format_grams(spool_patch['remaining_weight'])} left in Spoolman."
    if "extra" in spool_patch:
        detail = (f"Spool #{spool_id} renamed to {body['nickname'].strip()!r}; only this spool changed."
                  if str(body.get("nickname") or "").strip() else
                  f"Spool #{spool_id}'s nickname cleared; it shows its filament name again.")
    if filament_patch:
        detail += (" The name, material, color and brand live on the filament record, "
                   "so every spool of that filament type shows the change.")
    return 200, {"ok": True, "id": entry["id"], "action": "edit", "spool_id": spool_id,
                 "spool": spool_summary(updated if isinstance(updated, dict) else spool),
                 "detail": detail}


def sync(data, printer_id, body=None, *, client=None, mr=None,
         state_path=None, pending_path=None):
    """(code, body) for POST /api/printers/<id>/spools/sync: the two-way sync (#1536).

    A slot only the local record holds is written to Spoolman first, then
    reconcile rebuilds from Spoolman's claims (spool_sync.sync_external_spoolman).
    """
    try:
        entry = _resolve_write(data, printer_id)
        synced = _call(spool_sync.sync_external_spoolman, printer_id,
                       client=_client(client), mr=_mr(mr, printer_id),
                       state_path=state_path, pending_path=pending_path)
        result = synced.get("reconcile") or {}
        if synced.get("reconcile") is None or result.get("error"):
            raise SpoolsError(502, str(result.get("error") or synced.get("error")))
    except SpoolsError as refusal:
        return refusal.code, {"ok": False, "reason": refusal.reason}
    plan_conflicts = [c["reason"] for c in (synced.get("plan") or {}).get("conflicts") or []]
    return 200, {"ok": True, "id": entry["id"], "action": "sync",
                 "assignments": result.get("assignments") or {},
                 "conflicts": (result.get("conflicts") or []) + plan_conflicts,
                 "pushed": synced.get("pushed") or [],
                 "not_pushed": synced.get("not_pushed") or [],
                 "detail": spool_sync.sync_external_text(synced)}


# ------------------------------------------------------------------ #801 hook

def _default_ai_call():
    """The AI call for purchase intake, on the one AI endpoint.

    The Web UI twin of the chat handler's ``_purchase_ai_call``: a
    screenshot goes through the shared vision extraction; page text goes
    to the same endpoint as a text-only call on ai_routes' small tier
    (#1731) — ai_routes.call is the only code that posts to a model
    endpoint. An unconfigured endpoint or a missing key reads as no
    answer (None), exactly as the old route's missing-key case did.
    """
    from .. import ai_routes
    from ..runtime import visual_watch

    def call(*, prompt, image=None, text=None):
        if image is not None:
            return visual_watch.visual_extract(
                image, prompt,
                context="Filament purchase screenshot or order. Reply with JSON only.")
        full = prompt if text is None else f"{prompt}\n\nPage text:\n{text}"
        try:
            content, _served_by = ai_routes.call(
                "small", [{"role": "user", "content": full}],
                max_tokens=800, temperature=0)
        except (ai_routes.AINotConfigured, ai_routes.AIKeyMissing):
            return None
        content = visual_watch._strip_json_fence(content)
        try:
            return json.loads(content)
        except ValueError:
            return content

    return call


def purchase_available(*, ai_configured=None):
    """True when the purchase-link action may be offered at all (#801's gate)."""
    check = purchase_intake.ai_route_configured if ai_configured is None else ai_configured
    try:
        return bool(check())
    except Exception:
        return False


def propose_purchase(data, printer_id, body=None, *, ai_configured=None,
                     propose=None, ai_call=None):
    """(code, body) for POST /api/printers/<id>/spools/purchase/propose.

    Body: ``{"url": <shop/order link>}``. Proposes only — creates
    nothing — and only when an AI route is configured (#801's gate);
    structured page data still resolves inside propose_from_link
    without an AI call when it is complete.
    """
    try:
        entry = _resolve_write(data, printer_id)
        body = _body(body)
        url = str(body.get("url") or "").strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            raise SpoolsError(400, "url must be an http(s) shop or order link. "
                                   "Nothing was created.")
        if not purchase_available(ai_configured=ai_configured):
            raise SpoolsError(403, NO_AI_REASON)
        propose = propose or purchase_intake.propose_from_link
        try:
            if propose is purchase_intake.propose_from_link:
                lines = propose(url, ai_call=ai_call or _default_ai_call())
            else:
                lines = propose(url)
        except purchase_intake.PurchaseError as refusal:
            raise SpoolsError(400, str(refusal)) from None
    except SpoolsError as refusal:
        return refusal.code, {"ok": False, "reason": refusal.reason}
    return 200, {"ok": True, "id": entry["id"], "action": "purchase/propose",
                 "lines": lines, "detail": purchase_intake.confirm_text(lines)}


def create_purchase_spools(data, printer_id, body=None, *, client=None,
                           create_purchase=None):
    """(code, body) for POST /api/printers/<id>/spools/purchase/create.

    Body: ``{"lines": [<proposed line>, ...]}`` — the explicit confirm
    step. The lines are re-validated through purchase_intake's own
    validation before anything is created, then created on the shelf
    through create_purchase / create_spool.
    """
    try:
        entry = _resolve_write(data, printer_id)
        body = _body(body)
        raw_lines = body.get("lines")
        if not isinstance(raw_lines, list) or not raw_lines:
            raise SpoolsError(400, "lines must be the proposed purchase lines to create. "
                                   "Nothing was created.")
        purchase_url = body.get("purchase_url") or next(
            (line.get("purchase_url") for line in raw_lines if isinstance(line, dict)), None)
        try:
            lines = purchase_intake.validate_purchase_answer(
                {"items": raw_lines}, purchase_url=purchase_url)
        except purchase_intake.PurchaseError as refusal:
            raise SpoolsError(400, str(refusal)) from None
        create = create_purchase or purchase_intake.create_purchase
        try:
            if create is purchase_intake.create_purchase:
                created = create(lines, create_spool=lambda spec: spool_sync.create_spool(
                    spec, client=_client(client)))
            else:
                created = create(lines)
        except purchase_intake.PartialCreationError as partial:
            return 409, {"ok": False, "reason": str(partial),
                         "created": [{"spool_id": made["spool_id"]} for made in partial.created]}
    except SpoolsError as refusal:
        return refusal.code, {"ok": False, "reason": refusal.reason}
    return 200, {"ok": True, "id": entry["id"], "action": "purchase/create",
                 "created": [{"spool_id": made["spool_id"],
                              "filament_id": made["filament_id"],
                              "reused_filament": made["reused_filament"]}
                             for made in created],
                 "detail": purchase_intake.created_text(created)}


def spool_action(data, printer_id, action, body=None, **deps):
    """Dispatch one POST action: (code, body), controls.py's shape."""
    handlers = {"assign": assign, "swap": swap, "unassign": unassign, "add": add,
                "edit": edit, "sync": sync, "purchase/propose": propose_purchase,
                "purchase/create": create_purchase_spools}
    handler = handlers.get(action)
    if handler is None:
        return 404, {"ok": False,
                     "reason": "try /api/printers/<id>/spools/assign, swap, unassign, "
                               "add, edit, sync, purchase/propose or purchase/create"}
    accepted = {"purchase/propose": ("ai_configured", "propose", "ai_call"),
                "purchase/create": ("client", "create_purchase")}
    keys = accepted.get(action, ("client", "mr", "state_path", "pending_path"))
    kwargs = {key: deps[key] for key in keys if key in deps}
    return handler(data, printer_id, body, **kwargs)


# ------------------------------------------------------------------ the page

def _esc(value):
    return html.escape(str(value), quote=True)


# The #1719 card layout: loaded slots and spools as Home Assistant
# style cards — a big color disc, the name, a remaining bar — instead
# of wide tables. Scoped to .spools-page and riding in the page head,
# so the shared stylesheet is untouched (the data_page pattern).
CSS = """
.spools-page .sp-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(15rem, 1fr));
  gap: 0.75rem; margin: 0.75rem 0;
}
.spools-page .sp-card {
  background: var(--color-surface); border: 1px solid var(--color-line);
  border-radius: var(--radius-card); padding: 0.875rem 1rem; min-width: 0;
}
.spools-page .sp-card .sp-head { display: flex; align-items: center; gap: 0.75rem; }
.spools-page .sp-card .sp-head > div { min-width: 0; flex: 1 1 auto; }
.spools-page .sp-card .sp-name { font-weight: 600; overflow-wrap: anywhere; min-width: 0; }
.spools-page .sp-card .sp-where { color: var(--color-muted); font-size: 0.8125rem; }
.spools-page .sp-card .sp-amount { margin: 0.5rem 0 0; }
.spools-page .sp-bar {
  height: 0.5rem; border-radius: 999px; background: var(--color-line);
  overflow: hidden; margin: 0.375rem 0 0;
}
.spools-page .sp-bar > i { display: block; height: 100%; background: var(--color-ok); }
.spools-page .sp-bar.low > i { background: var(--color-warn, #d97706); }
.spools-page .sp-card .sp-actions { margin-top: 0.5rem; }
.spools-page .sp-card .sp-actions form { margin: 0.25rem 0; }
.spools-page .sp-card.empty { border-style: dashed; }
/* A long spool label in a picker wraps inside its card instead of pushing
   the card (and the page) wider than the screen. */
.spools-page form.inline label {
  display: inline-flex; flex-wrap: wrap; align-items: center;
  gap: 0.25rem 0.5rem; max-width: 100%; min-width: 0;
}
.spools-page form.inline select { min-width: 0; max-width: 100%; }
"""


def _page(title, body, *, theme=shell.DEFAULT_THEME, head_extra=""):
    """Through the one shell (#813); the header chrome carries the nav."""
    return shell.page(title, body, path="/spools", theme=theme, head_extra=head_extra)


def render_spools_index(entries, *, theme=shell.DEFAULT_THEME):
    """GET /spools: one link per configured printer — no default is picked."""
    items = "".join(
        f'<li><a href="/spools/{quote(str(entry["id"]), safe="")}">{_esc(entry.get("name") or entry["id"])}</a>'
        f' ({_esc(entry["id"])}, {_esc(entry.get("model") or "")})</li>'
        for entry in entries)
    return _page("spools", "<p>Spools are managed per printer. Pick the printer:</p>"
                           f"<ul>{items}</ul>", theme=theme)


def _amount_text(spool):
    """Grams and percent as the #744 loaded view words them."""
    from print_handy.core.filament_type import format_grams
    grams = spool.get("remaining_weight")
    shown = format_grams(grams)
    if shown is None:
        return "amount unknown"
    text = f"{shown} left"
    if spool.get("remaining_percent") is not None:
        initial = format_grams(spool.get("initial_weight")) or "unknown"
        text += f" ({spool['remaining_percent']:.0f}% of {initial})"
    else:
        text += " (percent unknown: the spool's starting weight is not recorded)"
    return text


def _picker_label(spool):
    from ..runtime.discord_print_summary import spool_picker_label
    base = spool_picker_label(spool.get("color"), spool.get("material"),
                              spool.get("id"), spool.get("remaining_weight"),
                              filament=spool.get("filament"))
    nick = str((spool or {}).get("nickname") or "").strip()
    if nick and nick not in base:
        return f"{nick} — {base}"
    return base


def _exact_grams(spool):
    """' (exactly 865.722 g)' when the stored weight is not a whole number, else ''.

    Only the Advanced edit shows it (#1766); cards and pickers round.
    """
    grams = spool.get("remaining_weight")
    if (isinstance(grams, bool) or not isinstance(grams, (int, float))
            or not math.isfinite(grams) or float(grams).is_integer()):
        return ""
    # repr() is the shortest text that reads back as the stored number; a fixed precision would
    # round a longer weight and still call it exact.
    return f" (exactly {float(grams)!r} g)"


def _remaining_bar(spool):
    """The remaining-filament bar for one spool card, or "" when the
    percent is not recorded (the amount text already says so)."""
    percent = spool.get("remaining_percent")
    if not isinstance(percent, (int, float)) or isinstance(percent, bool):
        return ""
    width = max(0, min(100, round(percent)))
    low = " low" if width <= 20 else ""
    return (f'<div class="sp-bar{low}" role="img" '
            f'aria-label="{width}% remaining"><i style="width:{width}%"></i></div>')


def _spool_card(spool, *, where_text, actions):
    """One spool as a card: big disc, name, where it is, amount, bar, actions."""
    disc = swatch_module.swatch(spool.get("color_hex"), size="large", empty=True)
    return (f'<article class="sp-card"><div class="sp-head">{disc}'
            f'<div><div class="sp-name">{_esc(_picker_label(spool))}</div>'
            f'<div class="sp-where">{_esc(where_text)}</div></div></div>'
            f'<p class="sp-amount">{_esc(_amount_text(spool))}</p>'
            f'{_remaining_bar(spool)}'
            f'<div class="sp-actions">{actions}</div></article>')


def _options(items, *, selected=None, placeholder=None):
    head = ""
    if placeholder is not None:
        head = f'<option value="" selected>{_esc(placeholder)}</option>'
    body = "".join(
        f'<option value="{_esc(value)}"'
        + ("" if placeholder is not None else
           (" selected" if selected is not None and str(value) == str(selected) else ""))
        + f'>{_esc(label)}</option>' for value, label in items)
    return head + body


_OTHER = "__other__"
_COMMON_COLORS = ("Black", "White", "Gray", "Red", "Orange", "Yellow", "Green", "Blue",
                  "Purple", "Pink", "Brown", "Beige", "Gold", "Silver", "Transparent")


def _material_select(name, *, required, blank=None):
    """Material picker: primary types as groups, their subtypes inside.

    Only canonical materials can be chosen, so the form can never mint a
    new material spelling.
    """
    from ..core import spool_canon
    head = f'<option value="">{_esc(blank)}</option>' if blank else ""
    groups = []
    for primary, subtypes in spool_canon.MATERIAL_TREE.items():
        label = spool_canon.PRIMARY_LABELS.get(primary, primary)
        inner = "".join(f'<option value="{_esc(m)}">{_esc(m if m != primary or len(subtypes) == 1 else m + " (plain)")}</option>'
                        for m in subtypes)
        groups.append(f'<optgroup label="{_esc(label)}">{inner}</optgroup>')
    return (f'<select name="{name}"{" required" if required else ""}>{head}{"".join(groups)}</select>')


def _known_select(name, values, *, blank, other_label):
    """A picker of known values plus an Other that needs a typed value and an explicit yes."""
    seen, items = set(), []
    for value in values:
        text = str(value or "").strip()
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            items.append((text, text))
    head = f'<option value="">{_esc(blank)}</option>' if blank is not None else ""
    return (f'<select name="{name}">{head}{_options(items)}'
            f'<option value="{_OTHER}">{_esc(other_label)}</option></select>')


def _picked(first, name, what):
    """The picked value, or the typed one when Other was chosen with an explicit yes."""
    value = first(name)
    if value != _OTHER:
        return value
    typed = first(f"{name}_new")
    if not typed:
        raise SpoolsError(400, f"Other {what} was picked but nothing was typed. Nothing changed.")
    if first("confirm_new") != "true":
        raise SpoolsError(400, f"“{typed}” is not in the {what} list. Tick “Add new values” "
                               f"to add it as a new {what}. Nothing changed.")
    return typed


def _form(form_token, printer_id, action, inner, attrs=""):
    """One picker form. ``attrs`` carries extra form attributes (the
    shell script's data-confirm, #840); it is a code-side literal,
    never operator input."""
    return (f'<form method="post" action="/spools/{quote(str(printer_id), safe="")}"'
            f'{" " + attrs if attrs else ""}>'
            f'<input type="hidden" name="_csrf" value="{_esc(form_token)}">'
            f'<input type="hidden" name="spool_action" value="{_esc(action)}">'
            f"{inner}</form>")


def render_spools_error(printer_id, code, reason, *, theme=shell.DEFAULT_THEME):
    """The browser error page for a failed spools view (#840): the
    shell, the plain reason, and the way forward — Configuration for a
    Spoolman outage (502), the printer picker for anything else. The
    caller keeps its status code; only the JSON API keeps the
    ``{ok, reason}`` body for this failure."""
    settings_link = (f'<p><a class="button" href="{SPOOL_SETTINGS_URL}">'
                     'Open Spools settings</a></p>')
    if code == 503:
        # Not set up is a state to explain, not an error to alarm about.
        body = (f'<div class="card"><h2>Set up Spoolman to manage spools</h2>'
                f'<p>{_esc(reason)}</p>'
                '<p>In Settings, open the Spoolman tab and enter the Spoolman URL '
                '(the address you open Spoolman at in a browser, for example <code>http://spoolman.local:7912</code>), then come back '
                'here.</p>' + settings_link + '</div>')
    elif code == 502:
        body = (f'<p class="error">{_esc(reason)}</p>'
                '<p>Check that Spoolman is running and that the Spoolman URL in '
                'Settings is right, then reload this page.</p>' + settings_link)
    else:
        body = f'<p class="error">{_esc(reason)}</p><p><a href="/spools">Pick a printer</a>.</p>'
    return _page("spools", body, theme=theme)


def _weight_form(form_token, pid, spool):
    """One-step remaining-weight correction for one spool (#1374).

    The box starts on the whole grams the card shows (#1766). The exact
    stored weight is only in the Advanced edit.
    """
    grams = spool.get("remaining_weight")
    whole = isinstance(grams, (int, float)) and not isinstance(grams, bool) and math.isfinite(grams)
    value = f' value="{round(grams)}"' if whole else ""
    return _form(form_token, pid, "edit",
                 f'<input type="hidden" name="spool_id" value="{_esc(spool["id"])}">'
                 f'<label>Grams left <input name="remaining_weight" type="number" step="any" '
                 f'min="0" required{value}></label> '
                 '<button type="submit" class="secondary">Set</button>', attrs='class="inline"')


def _load_form(form_token, pid, spool_id, slot_options, *, label="Load into"):
    """One-step load of a spool into an empty slot. Occupied slots are not listed."""
    if not slot_options:
        return ""
    return _form(form_token, pid, "assign",
                 f'<input type="hidden" name="spool_id" value="{_esc(spool_id)}">'
                 f'<label>{_esc(label)} <select name="slot" required>'
                 f'{_options(slot_options, placeholder="Choose an empty slot")}</select></label> '
                 '<button type="submit" class="secondary">Load</button>', attrs='class="inline"')


def _replace_form(form_token, pid, slot, shelf_options, *, label, confirm=""):
    """One-step swap of what a slot holds for a spool from the shelf."""
    attrs = 'class="inline"'
    if confirm:
        attrs += f' data-confirm="{_esc(confirm)}"'
    return _form(form_token, pid, "assign",
                 f'<input type="hidden" name="slot" value="{_esc(slot)}">'
                 f'<label>{_esc(label)} <select name="spool_id" required>'
                 f'{_options(shelf_options, placeholder="Choose a spool")}</select></label> '
                 '<button type="submit" class="secondary">Load</button>', attrs=attrs)


def _spool_cards(view, form_token, pid, slot_options, *, show_archived):
    """Every spool as a card (#1719): where it is, and its one-step actions."""
    esc = _esc
    where = {int(row["spool"]["id"]): row["slot"] for row in view["slots"]
             if row["spool"] and row["spool"].get("id") is not None}
    shelf = {spool["id"] for spool in view["shelf"]}
    cards = []
    for spool in view["spools"]:
        if spool["archived"] and not show_archived:
            continue
        sid = spool["id"]
        if sid in where:
            continue
        if spool["archived"]:
            place = "Archived"
        elif sid in shelf:
            place = "Shelf"
        else:
            place = f"Loaded elsewhere ({spool.get('location') or 'another printer'})"
        actions = _weight_form(form_token, pid, spool)
        if spool["archived"]:
            actions += _form(form_token, pid, "edit",
                             f'<input type="hidden" name="spool_id" value="{esc(sid)}">'
                             '<input type="hidden" name="unarchive" value="true">'
                             '<button type="submit" class="secondary">Unarchive</button>',
                             attrs='class="inline"')
        elif sid in shelf:
            actions += _load_form(form_token, pid, sid, slot_options)
        cards.append(_spool_card(spool, where_text=place, actions=actions))
    return cards


def render_spools_page(view, *, form_token, notice=None, error=None, proposed=None,
                       purchase_ready=False, theme=shell.DEFAULT_THEME, printers=None,
                       show_archived=False, controls_enabled=True):
    """The per-printer Spools page: the #744 loaded view, the spool list,
    and the assign/swap/unassign/add/edit/sync forms with pickers.

    Each loaded slot and each spool carries its one-step actions (#1374):
    set the grams left, load a shelf spool into a slot (replacing what is
    there), and the add form can load the new spool straight into a slot.
    Archived spools are hidden unless ``show_archived`` (``?archived=1``).

    ``printers`` (the configured roster) adds a printer switcher when
    there is more than one printer (#875)."""
    esc = _esc
    pid = view["id"]
    parts = []
    if printers and len(printers) > 1:
        links = " ".join(
            (f'<strong>{esc(entry.get("name") or entry["id"])}</strong>'
             if str(entry["id"]) == str(pid) else
             f'<a href="/spools/{quote(str(entry["id"]), safe="")}">'
             f'{esc(entry.get("name") or entry["id"])}</a>')
            for entry in printers)
        parts.append(f'<nav class="switcher" aria-label="Printer">Printer: {links}</nav>')
    if notice:
        parts.append(f'<p class="notice">{esc(notice)}</p>')
    if error:
        parts.append(f'<p class="error">{esc(error)}</p>')
    slot_options = [(row["slot"], f"Slot {row['slot']}") for row in view["slots"]]
    empty_slot_options = [(row["slot"], f"Slot {row['slot']}")
                          for row in view["slots"] if not row["spool"]]
    loaded_slot_options = [
        (row["slot"], f"Slot {row['slot']}: {_picker_label(row['spool'])}")
        for row in view["slots"] if row["spool"]]
    shelf_options = [(spool["id"], _picker_label(spool)) for spool in view["shelf"]]
    all_options = [(spool["id"], _picker_label(spool) + (" (archived)" if spool["archived"] else ""))
                   for spool in view["spools"] if show_archived or not spool["archived"]]
    loaded_cards = []
    for row in view["slots"]:
        spool = row["spool"]
        if spool:
            actions = _weight_form(form_token, pid, spool) if spool.get("id") is not None else ""
        else:
            actions = ""
        if controls_enabled and shelf_options:
            named = _picker_label(spool) if spool else ""
            confirm = f"Replace {named} in slot {row['slot']}?" if spool else ""
            actions += _replace_form(form_token, pid, row["slot"], shelf_options,
                                     label="Replace with" if spool else "Load",
                                     confirm=confirm)
        more = ""
        if controls_enabled and spool:
            more += _form(form_token, pid, "edit",
                f'<input type="hidden" name="spool_id" value="{esc(spool["id"])}">'
                '<label>Rename <input name="nickname" maxlength="60" required></label> '
                '<button type="submit" class="secondary">Rename</button>', attrs='class="inline"')
            more += _form(form_token, pid, "unassign",
                f'<input type="hidden" name="slot" value="{row["slot"]}">'
                '<button type="submit" class="secondary">Put back on shelf</button>', attrs='class="inline"')
            more += _form(form_token, pid, "edit",
                f'<input type="hidden" name="spool_id" value="{esc(spool["id"])}">'
                '<input type="hidden" name="archived" value="true">'
                '<button type="submit" class="secondary">Archive</button>', attrs='class="inline"')
        if more:
            actions += ('<details class="disclosure"><summary>More</summary>'
                        f'{more}</details>')
        if spool:
            disc = swatch_module.swatch(spool.get("color_hex"), size="large", empty=True)
            loaded_cards.append(
                f'<article class="sp-card" id="slot-{row["slot"]}">'
                f'<div class="sp-head">{disc}<div>'
                f'<div class="sp-name">Slot {row["slot"]}</div>'
                f'<div class="sp-where">{_esc(_picker_label(spool))}</div></div></div>'
                f'<p class="sp-amount">{esc(_amount_text(spool))}</p>'
                f'{_remaining_bar(spool)}'
                f'<div class="sp-actions">{actions}</div></article>')
        else:
            disc = swatch_module.swatch(None, size="large", empty=True)
            loaded_cards.append(
                f'<article class="sp-card empty" id="slot-{row["slot"]}">'
                f'<div class="sp-head">{disc}<div>'
                f'<div class="sp-name">Slot {row["slot"]}</div>'
                f'<div class="sp-where">empty</div></div></div>'
                f'<div class="sp-actions">{actions}</div></article>')
    picker_help = (" Replace with loads a shelf spool into the slot; the spool that was there "
                   "goes back on the shelf. Rename gives this one spool a nickname (other spools of the same filament keep theirs), Put back on shelf "
                   "empties the slot and keeps the spool, and Archive retires it."
                   if controls_enabled else
                   " Printer controls are off, so slots are read only.")
    parts.append(f'<h2>Loaded</h2><div class="sp-grid">{"".join(loaded_cards)}</div>'
                 '<p class="help">Set corrects the grams left on the spool in Spoolman.'
                 f"{picker_help}</p>")
    archived_count = sum(1 for spool in view["spools"] if spool["archived"])
    base = f"/spools/{quote(str(pid), safe='')}"
    if show_archived:
        toggle = f'<a href="{base}">Hide archived spools</a>'
    elif archived_count:
        toggle = f'<a href="{base}?archived=1">Show archived spools ({archived_count})</a>'
    else:
        toggle = ""
    spool_cards = _spool_cards(view, form_token, pid, empty_slot_options, show_archived=show_archived)
    parts.append("<h2>Spools</h2>" + (f"<p>{toggle}</p>" if toggle else ""))
    if spool_cards:
        parts.append(f'<div class="sp-grid">{"".join(spool_cards)}</div>')
    else:
        parts.append("<p>(no spools yet: add one below)</p>")
    if view.get("conflicts"):
        items = "".join(f"<li>{esc(conflict)}</li>" for conflict in view["conflicts"])
        parts.append(f"<h2>Conflicts</h2><ul>{items}</ul>"
                     "<p>Run the sync below to have the conflict named and the "
                     "slot state converged from Spoolman.</p>")
    parts.append("<h2>Assign a spool to a slot</h2>")
    if shelf_options:
        parts.append(_form(form_token, pid, "assign",
                           f'<label>Slot <select name="slot" required>'
                           f'{_options(empty_slot_options, placeholder="Choose an empty slot")}</select></label> '
                           f'<label>Spool <select name="spool_id" required>'
                           f'{_options(shelf_options, placeholder="Choose a spool")}</select></label> '
                           '<button type="submit">Assign</button>'
                           "<p>A spool already in the slot goes back on the shelf.</p>"))
    else:
        parts.append("<p>Nothing on the shelf to assign. Add a spool below first.</p>")
    parts.append("<h2>Swap two slots</h2>")
    if len(loaded_slot_options) >= 1 and len(slot_options) >= 2:
        parts.append(_form(form_token, pid, "swap",
                           f'<label>First slot <select name="slot_a" required>'
                           f'{_options(loaded_slot_options, placeholder="Choose a slot")}</select></label> '
                           f'<label>Second slot <select name="slot_b" required>{_options(slot_options, placeholder="Choose a slot")}</select></label> '
                           '<button type="submit">Swap</button>',
                           attrs='data-confirm="Swap the spools in these two slots?"'))
    else:
        parts.append("<p>No loaded slot to swap yet.</p>")
    parts.append("<h2>Unassign a slot</h2>")
    if loaded_slot_options:
        parts.append(_form(form_token, pid, "unassign",
                           f'<label>Slot <select name="slot">{_options(loaded_slot_options)}</select></label> '
                           '<button type="submit">Unassign</button>'
                           "<p>The spool goes back on the shelf.</p>",
                           attrs='data-confirm="Unassign this slot? '
                                 'Its spool goes back on the shelf."'))
    else:
        parts.append("<p>No slot has a spool to unassign.</p>")
    from ..core import spool_canon
    known_brands = sorted({b for b in (s.get("brand") for s in view["spools"])
                           if spool_canon.canonical_brand(b)}, key=str.casefold)
    known_colors = sorted({str(s.get("color") or "").strip() for s in view["spools"]} - {""},
                          key=str.casefold)
    color_values = [*_COMMON_COLORS, *known_colors]
    new_fields = ('<label>Other brand <input name="brand_new"></label> '
                  '<label>Other color <input name="color_new"></label> '
                  '<label>Add new values <input name="confirm_new" type="checkbox" value="true"></label> ')
    # Loading the new spool into an occupied slot shelves what is there,
    # so that option names the spool and carries the same confirm as the
    # card's Replace with; the shell script asks it when it is picked.
    add_slot_options = []
    for row in view["slots"]:
        slot = row["slot"]
        if row["spool"]:
            named = _picker_label(row["spool"])
            add_slot_options.append(
                f'<option value="{slot}" data-confirm="{esc(f"Replace {named} in slot {slot}?")}">'
                f'{esc(f"Slot {slot}: {named}")}</option>')
        else:
            add_slot_options.append(f'<option value="{slot}">Slot {slot}</option>')
    parts.append("<h2>Add a spool</h2>")
    parts.append(_form(form_token, pid, "add",
                       f'<label>Material {_material_select("material", required=True)}</label> '
                       f'<label>Brand {_known_select("brand", known_brands, blank="(no brand)", other_label="Other brand…")}</label> '
                       f'<label>Color {_known_select("color", color_values, blank=None, other_label="Other color…")}</label> '
                       + new_fields +
                       '<label>Grams <input name="grams" type="number" step="any" min="1" required></label> '
                       '<label>Color code (hex, optional) <input name="hex"></label> '
                       f'<label>Load into <select name="slot"><option value="">(the shelf)</option>'
                       f'{"".join(add_slot_options)}</select></label> '
                       '<button type="submit">Add spool</button>'
                       "<p>Pick a slot to load the new spool straight into it; a spool already "
                       "in that slot goes back on the shelf.</p>"
                       "<p>Material is picked by type, then kind (PLA, PLA+, Silk, Matte). "
                       "A brand or color that is not in the list needs Other, the typed value, "
                       "and the Add new values box ticked.</p>"))
    parts.append("<h2>Edit a spool's Spoolman record</h2>")
    if all_options:
        # The one place a weight is shown and typed to the decimal (#1766).
        exact_options = [
            (spool["id"], _picker_label(spool) + _exact_grams(spool)
             + (" (archived)" if spool["archived"] else ""))
            for spool in view["spools"] if show_archived or not spool["archived"]]
        parts.append(shell.render_disclosure("Advanced edit", _form(form_token, pid, "edit",
                           f'<label>Spool <select name="spool_id">{_options(exact_options)}</select></label> '
                           f'<label>Color name {_known_select("name", color_values, blank="(unchanged)", other_label="Other color…")}</label> '
                           f'<label>Material {_material_select("material", required=False, blank="(unchanged)")}</label> '
                           '<label>Color code (hex) <input name="color_hex"></label> '
                           f'<label>Brand {_known_select("brand", known_brands, blank="(unchanged)", other_label="Other brand…")}</label> '
                           '<label>Other color <input name="name_new"></label> '
                           '<label>Other brand <input name="brand_new"></label> '
                           '<label>Add new values <input name="confirm_new" type="checkbox" value="true"></label> '
                           '<label>Exact remaining weight (g) <input name="remaining_weight" type="number" step="any" min="0"></label> '
                           '<label>Archived <input name="archived" type="checkbox" value="true"></label> '
                           '<label>Unarchive <input name="unarchive" type="checkbox" value="true"></label> '
                           '<button type="submit">Save changes</button>'
                           "<p>Blank fields are left unchanged. Name, material, color and "
                           "brand live on the filament record, so every spool of that "
                           "filament type shows the change. The spool picker shows each "
                           "stored weight to the decimal where it is not a whole number, "
                           "and the weight box takes decimals.</p>")))
    else:
        parts.append("<p>There are no spools to edit.</p>")
    parts.append("<h2>Sync</h2>")
    parts.append(_form(form_token, pid, "sync",
                       '<button type="submit" data-busy="Syncing…">Sync spools from Spoolman</button>'
                       "<p>Reconciles the slot state with Spoolman and the printer, "
                       "the same reconciliation the chat sync runs.</p>"))
    parts.append("<h2>Add spools from a purchase link</h2>")
    if purchase_ready:
        parts.append(_form(form_token, pid, "purchase_propose",
                           '<label>Product or order link <input name="url" size="60"></label> '
                           '<button type="submit" data-busy="Reading the purchase…">Read the purchase</button>'
                           "<p>The proposed spools are shown before anything is created.</p>"))
        if proposed is not None:
            lines = "".join(f"<li>{esc(purchase_intake.line_text(line))}</li>"
                            for line in proposed)
            hidden = esc(json.dumps(proposed))
            parts.append(
                f"<p>Here is what was read from that purchase:</p><ul>{lines}</ul>"
                + _form(form_token, pid, "purchase_create",
                        f'<input type="hidden" name="purchase_lines" value="{hidden}">'
                        '<button type="submit" data-busy="Creating…">Create these spools</button>'
                        "<p>Nothing is created until you press Create.</p>"))
    else:
        parts.append(f"<p>{esc(NO_AI_REASON)}</p>")
    return _page(f"spools — {view.get('name') or pid}",
                 f'<div class="spools-page">{"".join(parts)}</div>',
                 theme=theme, head_extra=f"<style>{CSS}</style>")


# ------------------------------------------------------------------ form posts

_PAGE_ACTIONS = {"assign": "assign", "swap": "swap", "unassign": "unassign",
                 "add": "add", "edit": "edit", "sync": "sync",
                 "purchase_propose": "purchase/propose",
                 "purchase_create": "purchase/create"}


def form_body(action, form):
    """(api_action, body) for one Spools page form post.

    ``form`` is a parse_qs mapping. Pickers submit ids and slot numbers
    as text; they are converted here, and a value that is not a whole
    number is a named refusal, never a silent default. Edit fields left
    blank are omitted (left unchanged), the form's own rule.
    """
    api_action = _PAGE_ACTIONS.get(action)
    if api_action is None:
        raise SpoolsError(400, f"unknown spools form action {action!r}. Nothing changed.")

    def first(name):
        values = form.get(name) or [""]
        return str(values[0]).strip()

    def number(name, *, integer=False):
        raw = first(name)
        try:
            value = int(raw) if integer else float(raw)
        except ValueError:
            raise SpoolsError(400, f"{name} must be a number. Nothing changed.") from None
        return value

    if api_action == "assign":
        return api_action, {"slot": number("slot", integer=True),
                            "spool_id": number("spool_id", integer=True)}
    if api_action == "swap":
        return api_action, {"slot_a": number("slot_a", integer=True),
                            "slot_b": number("slot_b", integer=True)}
    if api_action == "unassign":
        return api_action, {"slot": number("slot", integer=True)}
    if api_action == "add":
        body = {"brand": _picked(first, "brand", "brand") or None, "material": first("material"),
                "color": _picked(first, "color", "color"), "grams": number("grams")}
        if first("hex"):
            body["hex"] = first("hex")
        if first("slot"):
            body["slot"] = number("slot", integer=True)
        return api_action, body
    if api_action == "edit":
        body: dict = {"spool_id": number("spool_id", integer=True)}
        picked = {"name": _picked(first, "name", "color"), "material": first("material"),
                  "color_hex": first("color_hex"), "brand": _picked(first, "brand", "brand")}
        for name, value in picked.items():
            if value:
                body[name] = value
        if "nickname" in form:
            body["nickname"] = first("nickname")
        if first("remaining_weight"):
            body["remaining_weight"] = number("remaining_weight")
        # The checkbox only submits when ticked, and edit cannot
        # unarchive from this form without a value: an unticked box on a
        # live spool must not archive it, so only "true" is forwarded.
        if first("archived") == "true":
            body["archived"] = True
        elif first("unarchive") == "true":
            body["archived"] = False
        return api_action, body
    if api_action == "sync":
        return api_action, {}
    if api_action == "purchase/propose":
        return api_action, {"url": first("url")}
    # purchase/create: the proposed lines ride back as JSON in one
    # hidden field — the explicit confirm of exactly what was shown.
    try:
        lines = json.loads(first("purchase_lines") or "[]")
    except ValueError:
        raise SpoolsError(400, "the proposed purchase lines could not be read back. "
                               "Nothing was created.") from None
    return api_action, {"lines": lines}


__all__ = [
    "ACTIONS", "NO_AI_REASON", "PURCHASE_ACTIONS", "SpoolsError", "add", "assign",
    "create_purchase_spools", "edit", "form_body", "propose_purchase",
    "purchase_available", "render_spools_error", "render_spools_index",
    "render_spools_page", "spool_action", "spool_summary", "spools_view", "swap",
    "sync", "unassign",
]
