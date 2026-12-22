"""Running-low filament forecast and restock quantities (#1756, #1757).

Pure: print records and a Spoolman spool list in, numbers out. The clock
is an argument. Spoolman stays the inventory; nothing here writes a spool,
places an order, or invents a shop link.

A purchase link is read only from the spool comment clause Print Handy
writes when a purchase is recorded (``purchased: <url>``; see
``runtime/spool_sync.py``). No other field is treated as a link.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timedelta, timezone

from .cost import FDM, MaterialLine, WorkspaceCost, resolve_price

LOW_DAYS_DEFAULT = 14
DAYS_ON_HAND_DEFAULT = 30
ORDER_HOLD_DAYS = 14
_USE_STATUSES = {"completed", "failed"}
_PURCHASED = re.compile(r"purchased:\s*(https?://\S+)", re.IGNORECASE)


def _parse_time(value):
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _num(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _filament(spool):
    filament = (spool or {}).get("filament")
    return filament if isinstance(filament, dict) else {}


def _key(material, color):
    """(MATERIAL, color) for grouping. Color case and spacing do not split a group."""
    material = str(material or "").strip().upper() or "UNKNOWN"
    color = " ".join(str(color or "").split()).casefold() or "unknown"
    return material, color


def group_key(material, color):
    """The (material, color) key a forecast row and a restock order share."""
    return _key(material, color)


def _shown_color(color):
    return " ".join(str(color or "").split()) or "unknown"


def spool_key(spool):
    filament = _filament(spool)
    return _key(filament.get("material"), filament.get("name") or filament.get("color_hex"))


def is_sealed(spool):
    """A backup roll still in its bag. It is on hand, and it reduces a buy."""
    location = str((spool or {}).get("location") or "").casefold()
    if "sealed" in location:
        return True
    extra = (spool or {}).get("extra") or {}
    if not isinstance(extra, dict):
        return False
    flag = str(extra.get("ph_sealed") or "").strip().casefold()
    return flag in {"1", "true", "yes", "sealed"}


def purchase_link(spool):
    """The documented purchase URL, or None. Never invented."""
    match = _PURCHASED.search(str((spool or {}).get("comment") or ""))
    if not match:
        return None
    return match.group(1).rstrip(".,)")


def _record_lines(record, spool_keys=None):
    """(material, color, grams) for one print. A breakdown wins over the total.

    A one-filament print that names its Spoolman spool is counted under
    that spool's material and color, so a record's own color spelling
    cannot split it from the spool it drew from.
    """
    status = str(record.get("status") or "").strip().lower()
    if status not in _USE_STATUSES:
        return []
    started = _parse_time(record.get("started_at"))
    if started is None:
        return []
    detailed = record.get("filaments")
    lines = []
    if isinstance(detailed, list) and detailed:
        for row in detailed:
            if not isinstance(row, dict):
                continue
            grams = _num(row.get("grams") if "grams" in row else row.get("filament_used_g"))
            if grams is None or grams < 0:
                continue
            material, color = _key(row.get("material") or row.get("filament_material"),
                                   row.get("color") or row.get("filament_color"))
            lines.append((started, material, color, grams))
        return lines
    grams = _num(record.get("filament_used_g"))
    if grams is None or grams < 0:
        return []
    known = (spool_keys or {}).get(str(record.get("spoolman_spool_id") or ""))
    material, color = known or _key(record.get("filament_material"), record.get("filament_color"))
    return [(started, material, color, grams)]


def _use(records, now, spool_keys=None):
    """Grams used in the last 30 and 90 days, per material and color."""
    used = {}
    start_30 = now - timedelta(days=30)
    start_90 = now - timedelta(days=90)
    for record in records or []:
        if not isinstance(record, dict):
            continue
        for started, material, color, grams in _record_lines(record, spool_keys):
            if started > now or started < start_90:
                continue
            bucket = used.setdefault((material, color), {"g30": 0.0, "g90": 0.0})
            bucket["g90"] += grams
            if started >= start_30:
                bucket["g30"] += grams
    return used


def forecast(records, spools, *, now, low_days=LOW_DAYS_DEFAULT):
    """One row per material and color that has a spool or recent use.

    Unknown remaining weights are counted as unknown and left out of the
    gram total. They are never treated as zero. Archived spools are ignored.
    Sealed spools count toward grams on hand.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    low_days = int(low_days)
    groups = {}
    spool_keys = {}
    for spool in spools or []:
        if isinstance(spool, dict) and spool.get("id") is not None:
            spool_keys[str(spool["id"])] = spool_key(spool)
    for spool in spools or []:
        if not isinstance(spool, dict) or spool.get("archived"):
            continue
        key = spool_key(spool)
        filament = _filament(spool)
        row = groups.setdefault(key, {
            "material": key[0],
            "color": _shown_color(filament.get("name") or filament.get("color_hex")),
            "on_hand_g": 0.0, "known_spools": 0, "unknown_spools": 0,
            "sealed_g": 0.0, "sealed_spools": 0, "open_g": 0.0,
            "spools": [],
        })
        row["spools"].append(spool)
        weight = _num(spool.get("remaining_weight"))
        sealed = is_sealed(spool)
        if weight is None:
            row["unknown_spools"] += 1
            continue
        row["known_spools"] += 1
        row["on_hand_g"] += weight
        if sealed:
            row["sealed_g"] += weight
            row["sealed_spools"] += 1
        else:
            row["open_g"] += weight
    for key, bucket in _use(records, now, spool_keys).items():
        groups.setdefault(key, {
            "material": key[0], "color": _record_color(records, key),
            "on_hand_g": 0.0, "known_spools": 0, "unknown_spools": 0,
            "sealed_g": 0.0, "sealed_spools": 0, "open_g": 0.0,
            "spools": [],
        })
        groups[key]["used_30_g"] = bucket["g30"]
        groups[key]["used_90_g"] = bucket["g90"]
    rows = []
    for key in sorted(groups):
        row = groups[key]
        used_30 = row.get("used_30_g", 0.0)
        used_90 = row.get("used_90_g", 0.0)
        if used_30 > 0:
            daily, basis = used_30 / 30.0, "30"
        elif used_90 > 0:
            daily, basis = used_90 / 90.0, "90"
        else:
            daily, basis = None, "none"
        on_hand = row["on_hand_g"] if row["known_spools"] else None
        if daily and on_hand is not None:
            days = on_hand / daily
        else:
            days = None
        if row["unknown_spools"] and not row["known_spools"]:
            reason = "weight unknown"
        elif daily is None:
            reason = "no completed or failed prints in the last 90 days"
        elif on_hand is None:
            reason = "weight unknown"
        else:
            window = "30" if basis == "30" else "90"
            reason = (f"about {round(days)} days at the last {window} days' pace"
                      if days is not None else "weight unknown")
            if row["unknown_spools"]:
                reason += "; unknown weights are excluded from the total"
            if row["sealed_spools"]:
                reason += (f"; {round(row['sealed_g'])} g is still sealed")
        low = bool(days is not None and days < low_days)
        rows.append({
            "material": row["material"],
            "color": row["color"],
            "on_hand_g": None if on_hand is None else round(on_hand, 1),
            "sealed_g": round(row["sealed_g"], 1),
            "unknown_spools": row["unknown_spools"],
            "known_spools": row["known_spools"],
            "used_30_g": round(used_30, 1),
            "used_90_g": round(used_90, 1),
            "daily_g": None if daily is None else round(daily, 2),
            "days_left": None if days is None else round(days, 1),
            "low": low,
            "reason": reason,
            "basis": basis,
            "_spools": row["spools"],
        })
    return rows


def _record_color(records, key):
    """How the records spell a color that no spool names, for display."""
    for record in records or []:
        if not isinstance(record, dict):
            continue
        for row in record.get("filaments") or [record]:
            if not isinstance(row, dict):
                continue
            color = (record.get("filament_color") if row is record
                     else row.get("color") or row.get("filament_color"))
            material = (record.get("filament_material") if row is record
                        else row.get("material") or row.get("filament_material"))
            if _key(material, color) == key:
                return _shown_color(color)
    return key[1]


_CSV_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value):
    """A spreadsheet never runs a cell as a formula (names come from Spoolman)."""
    if isinstance(value, str) and value.startswith(_CSV_FORMULA):
        return "'" + value
    return value


def _priced(spools, workspace):
    """(price per kg or None, source). The workspace default is not a price."""
    workspace = workspace or WorkspaceCost()
    for spool in spools:
        line = MaterialLine(
            name=str(_filament(spool).get("name") or "Filament"),
            material=str(_filament(spool).get("material") or ""),
            grams=1000.0,
            spool=spool,
            filament=_filament(spool),
        )
        per_g, source = resolve_price(line, workspace, FDM)
        if source.startswith("workspace default"):
            continue
        if per_g is None or per_g <= 0:
            continue
        return round(per_g * 1000.0, 4), source
    return None, "price unknown"


def order_active(order, now):
    """True while an order should hide the running-low flag.

    A pin with no order time is not an order. A missing expected date
    holds the flag for 14 days from ``ordered_at``. ``cleared`` ends it.
    """
    if not isinstance(order, dict) or order.get("cleared"):
        return False
    expected = _parse_time(order.get("expected"))
    if expected is not None:
        return now < expected
    ordered_at = _parse_time(order.get("ordered_at"))
    if ordered_at is None:
        return False
    return now < ordered_at + timedelta(days=ORDER_HOLD_DAYS)


def restock(rows, *, now, days_on_hand=DAYS_ON_HAND_DEFAULT, workspace=None, orders=None):
    """Buy suggestions from the forecast and a days-on-hand target.

    Sealed grams are already inside ``on_hand_g``, so they reduce the
    suggestion. A pinned order stays on the list. An active order
    suppresses the low flag until its expected date, or for 14 days
    when it has none.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    days_on_hand = int(days_on_hand)
    by_order = {}
    for order in orders or []:
        if not isinstance(order, dict):
            continue
        by_order[_key(order.get("material"), order.get("color"))] = order
    out = []
    partial = False
    total = 0.0
    priced_rows = 0
    for row in rows:
        key = _key(row.get("material"), row.get("color"))
        order = by_order.pop(key, None)
        daily = row.get("daily_g")
        on_hand = row.get("on_hand_g")
        if daily:
            target = daily * days_on_hand
            suggest = max(0.0, target - (on_hand or 0.0))
            suggest_reason = (f"cover {days_on_hand} days, minus {on_hand or 0:g} g on hand"
                              + (f" including {row.get('sealed_g') or 0:g} g sealed"
                                 if row.get("sealed_g") else ""))
        else:
            target = None
            suggest = 0.0
            suggest_reason = "no history, so no quantity is suggested"
        if on_hand is None and row.get("unknown_spools"):
            suggest = None
            suggest_reason = "weight unknown, so no quantity is suggested"
        price, source = _priced(row.get("_spools") or [], workspace)
        link = next((purchase_link(spool) for spool in row.get("_spools") or []
                     if purchase_link(spool)), None)
        line_total = None
        if price is not None and suggest:
            line_total = round(price * (suggest / 1000.0), 2)
        active = order_active(order, now) if order else False
        pinned = bool(order and order.get("pinned") and not (order or {}).get("cleared"))
        low = bool(row.get("low")) and not active
        item = {
            "material": row["material"],
            "color": row["color"],
            "on_hand_g": on_hand,
            "sealed_g": row.get("sealed_g") or 0,
            "suggest_g": None if suggest is None else round(suggest, 1),
            "suggest_reason": suggest_reason,
            "days_left": row.get("days_left"),
            "low": low,
            "ordered": active,
            "pinned": pinned,
            "expected": (order or {}).get("expected") or "",
            "price_per_kg": price,
            "price_source": source,
            "line_total": line_total,
            "purchase_url": link or "",
            "reason": row.get("reason") or "",
        }
        show = (low or active or pinned or (suggest or 0) > 0
                or row.get("unknown_spools") or daily is None)
        if not show:
            continue
        # Only a row on the list can leave a gap in the total: a material
        # that needs no restock is not a missing price.
        if price is None:
            partial = True
        elif line_total is not None:
            total += line_total
            priced_rows += 1
        out.append(item)
    for key, order in sorted(by_order.items()):
        if not order.get("pinned") or order.get("cleared"):
            continue
        partial = True
        out.append({
            "material": key[0], "color": _shown_color(order.get("color")),
            "on_hand_g": None, "sealed_g": 0,
            "suggest_g": None, "suggest_reason": "pinned, with no spool or history yet",
            "days_left": None, "low": False,
            "ordered": order_active(order, now), "pinned": True,
            "expected": order.get("expected") or "",
            "price_per_kg": None, "price_source": "price unknown", "line_total": None,
            "purchase_url": "", "reason": "pinned",
        })
    return {
        "rows": out,
        "days_on_hand": days_on_hand,
        "total": round(total, 2) if priced_rows else None,
        "total_label": "partial" if partial else "complete",
        "currency_note": "Prices use the cost engine. A material with no spool or "
                         "filament price is excluded from the total.",
    }


def row_words(row):
    """The words one restock row shows.

    The Data page card and the copy text are both built from these, so
    the page, the copied list and the CSV values cannot drift apart.
    """
    quantity = ("quantity unknown" if row.get("suggest_g") is None
                else f"{row['suggest_g']} g")
    if row.get("price_per_kg") is None:
        price = "price unknown, so it is left out of the total"
    else:
        price = f"{row['price_per_kg']} per kg ({row.get('price_source') or 'source not recorded'})"
    line_total = row.get("line_total")
    flags = []
    if row.get("ordered"):
        flags.append(f"ordered, expected {row['expected']}" if row.get("expected")
                     else "ordered")
    if row.get("pinned"):
        flags.append("pinned")
    if row.get("low"):
        flags.append("running low")
    return {
        "name": f"{row.get('material')} {row.get('color')}",
        "quantity": quantity,
        "reason": row.get("suggest_reason") or "",
        "price": price,
        "cost": "" if line_total is None else f"about {line_total:.2f} for this quantity",
        "flags": ", ".join(flags),
        "link": row.get("purchase_url") or "",
    }


def total_words(restock_payload):
    """The total line: the sum of the priced rows and whether it is partial."""
    total = restock_payload.get("total")
    label = restock_payload.get("total_label") or "partial"
    return "Total " + ("price unknown" if total is None else f"{total:.2f}") + f" ({label})"


def copy_text(restock_payload):
    """The same words the page shows, as plain text."""
    lines = []
    for row in restock_payload.get("rows") or []:
        words = row_words(row)
        parts = [f"{words['name']}: {words['quantity']} ({words['reason']})", words["price"],
                 words["cost"], words["flags"], words["link"]]
        lines.append("; ".join(part for part in parts if part))
    lines.append(total_words(restock_payload))
    return "\n".join(lines)


def csv_text(restock_payload):
    """CSV of the same columns the page shows."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["material", "color", "on_hand_g", "suggest_g", "price_per_kg",
                     "price_source", "line_total", "purchase_url", "ordered", "pinned"])
    for row in restock_payload.get("rows") or []:
        writer.writerow([_csv_cell(cell) for cell in (
            row.get("material"), row.get("color"), row.get("on_hand_g"),
            row.get("suggest_g"), row.get("price_per_kg"), row.get("price_source"),
            row.get("line_total"), row.get("purchase_url") or "",
            "yes" if row.get("ordered") else "", "yes" if row.get("pinned") else "",
        )])
    total = restock_payload.get("total")
    writer.writerow(["total", restock_payload.get("total_label") or "", "", "", "", "",
                     "" if total is None else total, "", "", ""])
    return buffer.getvalue()
