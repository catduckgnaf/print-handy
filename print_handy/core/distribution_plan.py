"""Opt-in distribution of a multipart project across compatible printers (#2037, slice 1).

Pure planning. This module reads no files, contacts no printer, slicer or
chat service, and imports no geometry, slicing, settings or runtime code.
Nothing imports it yet: it is the first slice of #2037, and later slices
build its printer snapshots and fit table from the roster and the split
geometry, persist the plan and wire it into intake. It answers one
question: given plates that are already formed and a snapshot of each
printer, which available printer could take which plate, and why the
others cannot.

Inputs are plain dicts, like the split and multipart plans they come from.

A plate (one plate of a full-size split, formed upstream)::

    {"id": "plate1", "part_keys": ["p1", "p2"], "scale": 100.0,
     "material": "PLA", "color": "#FFFFFF", "estimated_seconds": 3600,
     "required_bed_mm": [250, 200]}

``color`` and ``estimated_seconds`` are optional; ``required_bed_mm`` is
read only by :func:`footprint_fit`.

A printer snapshot (taken by the caller; this module never probes)::

    {"id": "u1-a", "name": "U1 left", "model": "snapmaker.u1",
     "profile": "snapmaker_u1 0.4", "bed_mm": [270, 270],
     "ready": True, "problems": [], "busy": False, "can_receive": True,
     "split_capable": True,
     "loaded": [{"tool": 0, "material": "PLA", "color": "#FFFFFF"}]}

Every availability flag fails closed: a printer is available only when
``ready``, ``can_receive`` and ``split_capable`` are True and ``busy`` is
False. A missing flag counts against the printer.

``fit`` is injected so no geometry runs here: either a callable
``fit(plate, printer)`` or a mapping keyed ``(plate_id, printer_id)``.
A verdict of True means the plate was proved to fit that printer; a
non-empty string is the reason it does not. Anything else, including a
missing table entry, counts as "not proved" and the plate is not sent
there.

Rules the planner keeps: a one-plate project is never distributed; an
in-scope project is refused only when no complete assignment puts its
plates on at least two compatible printers; an unavailable printer never
receives a plate; a plate keeps its exact part keys, in order, and its
scale (nothing is cut, rescaled or regrouped);
every assignment names the printer, model, profile, material, color and
tool it was matched on; a plate that no available printer can take is
reported with a reason per printer; the result does not depend on the
order of the input lists or of the fit mapping.

The plan says which printer each plate would go to and nothing about how
that is recorded on jobs: whether each destination gets its own job or
each plate carries its own printer is decided by the slice that persists
the plan, not here. A plan is a proposal; it approves nothing. Every
assignment starts with ``approval`` "pending", and a plate moved by
:func:`reassign_plate` is marked "fresh_required" so no earlier approval
can follow it to the new printer.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
from collections.abc import Callable, Mapping

SCHEMA = "distribution_plan_v1"

# Owner decision pending (#2037, scope for v1): only full-size splits, one
# material slot per plate, are distributed. Widen here, nowhere else.
V1_SOURCE_KINDS = ("full_size_split",)

# Owner decision pending (#2037, how plates are formed when beds differ): plates
# are planned once against the smallest available bed (option A) and then each
# plate is proved again on its destination through ``fit``. The planner never
# re-forms plates; this rule only names the bed upstream planning should use.
PLATE_FORMING_RULE = "smallest_available_bed"

Fit = Callable[[Mapping, Mapping], object] | Mapping


def source_in_scope(source_kind: str) -> str:
    """Empty when the source kind may be distributed, else the reason it may not."""
    if source_kind in V1_SOURCE_KINDS:
        return ""
    return (f"Distribution is only offered for full-size splits for now; "
            f"this project is a {source_kind or 'source of unknown kind'}.")


def plate_forming_bed(printers: list[Mapping]) -> list[float] | None:
    """The bed plates should be formed against under ``PLATE_FORMING_RULE``.

    The largest rectangle every available printer's bed holds, without
    turning: the smallest width and the smallest depth among them. None when
    no printer is available, or when any available printer reports no usable
    bed: a size formed from the others is not known to fit that printer.
    """
    beds = [p.get("bed_mm") for p in printers if not availability_reasons(p)]
    if not beds or not all(_usable_bed(b) for b in beds):
        return None
    return [min(float(b[0]) for b in beds), min(float(b[1]) for b in beds)]


def _usable_bed(bed) -> bool:
    """A width and depth that are both finite numbers above zero; NaN and infinity prove nothing."""
    return (isinstance(bed, (list, tuple)) and len(bed) >= 2
            and _positive_size(bed[0]) and _positive_size(bed[1]))


def _finite(number) -> bool:
    """math.isfinite, except that an int too large for a float (10**1000) is not finite
    instead of raising OverflowError."""
    try:
        return math.isfinite(number)
    except OverflowError:
        return False


def _positive_size(value) -> bool:
    if isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(number) and number > 0


def footprint_fit(plate: Mapping, printer: Mapping) -> bool | str:
    """A ready-made ``fit``: the plate's recorded ``required_bed_mm`` against the printer's ``bed_mm``.

    No turning: a split plate's placements are absolute bed coordinates, so a
    plate that fits only when turned needs a fresh geometry proof instead.
    """
    need, bed = plate.get("required_bed_mm"), printer.get("bed_mm")
    if not _usable_bed(need):
        return f"{plate.get('id')} has no recorded footprint, so its fit cannot be checked"
    if not _usable_bed(bed):
        return f"{_label(printer)} reports no bed size"
    if float(need[0]) <= float(bed[0]) and float(need[1]) <= float(bed[1]):
        return True
    return (f"{plate.get('id')} needs a bed of at least {_mm(need[0])} x {_mm(need[1])} mm; "
            f"{_label(printer)} has {_mm(bed[0])} x {_mm(bed[1])} mm")


def availability_reasons(printer: Mapping) -> list[str]:
    """Why a printer cannot take any plate right now; empty when it is available."""
    reasons = []
    if printer.get("busy") is True:
        reasons.append(printer.get("busy_reason") or "is busy")
    elif printer.get("busy") is not False:
        reasons.append("has an unknown busy state")
    if printer.get("ready") is not True:
        problems = [str(p) for p in printer.get("problems") or () if str(p).strip()]
        reasons.append("is not ready" + (": " + "; ".join(problems) if problems else ""))
    if printer.get("can_receive") is not True:
        reasons.append("cannot receive a print (offline, or delivery is not set up)")
    if printer.get("split_capable") is not True:
        reasons.append("cannot print full-size split plates")
    return reasons


def plan_distribution(plates: list[Mapping], printers: list[Mapping], *, fit: Fit,
                      source_kind: str) -> dict:
    """A distribution proposal for already formed plates over printer snapshots.

    ``offered`` is True when every plate can go to a compatible available
    printer with at least two printers used; otherwise ``assignments`` is empty
    and ``reason`` says why. The greedy pass of :func:`_assign` is tried first;
    when it puts every plate on one printer, :func:`_spread` looks for a plan
    that uses two, so a split is refused only when none exists.
    ``compatibility`` holds the verdict for every plate on every printer, and
    ``sequential`` says whether one printer could take every plate in turn.
    """
    _check_inputs(plates, printers)
    table = _compatibility(plates, printers, fit)
    plan = _skeleton(plates, printers, table)
    reason = _refusal(plates, printers, source_kind)
    if not reason:
        assignments, unassigned = _assign(plates, printers, table, {})
        if not unassigned and len({a["printer_id"] for a in assignments}) < 2:
            assignments = _spread(plates, printers, table, assignments) or assignments
        plan["unassigned"] = unassigned
        used = {a["printer_id"] for a in assignments}
        if unassigned:
            reason = ("No compatible split across printers: "
                      + "; ".join(f"{u['plate_id']} fits no available printer with the right material"
                                  for u in unassigned) + ".")
        elif len(used) < 2:
            reason = (f"Only {_label(_by_id(printers)[next(iter(used))])} can take these plates, "
                      "so they stay on one printer in sequence.")
        else:
            plan["assignments"] = assignments
    plan["offered"] = not reason
    plan["reason"] = reason
    return _finish(plan, plates, printers, fit)


def reassign_plate(plan: Mapping, plate_id: str, *, plates: list[Mapping], printers: list[Mapping],
                   fit: Fit) -> dict:
    """A new plan with one plate moved off the printer it was assigned to.

    Used after that printer drops out: the plate goes to the least loaded
    available printer that can take it, never back to the one it left, and is
    marked "fresh_required". Every other assignment is kept exactly as it was,
    even when its printer is no longer available; those are listed in
    ``needs_attention`` and are moved only by their own explicit call.
    """
    _check_inputs(plates, printers)
    current = {a["plate_id"]: a for a in plan.get("assignments") or ()}
    if plate_id not in current:
        raise ValueError(f"{plate_id} has no assignment to move")
    left = current[plate_id]["printer_id"]
    table = _compatibility(plates, printers, fit)
    kept = [_copy(a) for pid, a in current.items() if pid != plate_id]
    loads = {}
    for a in kept:
        loads.setdefault(a["printer_id"], []).append(a)
    plate = _plates_by_id(plates)[plate_id]
    moved, unassigned = _assign([plate], printers, table, loads, avoid=left)
    new = _skeleton(plates, printers, table)
    new["revision"] = int(plan.get("revision") or 1) + 1
    new["replaces_digest"] = plan.get("assignment_digest")
    for a in moved:
        a["approval"] = "fresh_required"
        a["reassigned_from"] = left
    new["assignments"] = kept + moved
    new["unassigned"] = unassigned
    new["needs_attention"] = [
        {"plate_id": a["plate_id"], "printer_id": a["printer_id"],
         "reason": table.get((a["plate_id"], a["printer_id"]), (None, "printer is no longer in the roster"))[1]}
        for a in _sorted_by_plate(kept)
        if table.get((a["plate_id"], a["printer_id"]), (None, ""))[0] is None]
    used = {a["printer_id"] for a in new["assignments"]}
    if unassigned:
        new["reason"] = (f"{plate_id} cannot move: no other available printer can take it. "
                         "The rest of the plan is unchanged.")
    elif new["needs_attention"]:
        new["reason"] = ("Some plates are still on printers that cannot take them now: "
                         + ", ".join(n["plate_id"] for n in new["needs_attention"])
                         + ". Each needs its own reassignment.")
    elif len(used) < 2:
        new["reason"] = "After the move every plate is on one printer, so they print there in sequence."
    else:
        new["reason"] = ""
    new["offered"] = not new["reason"]
    return _finish(new, plates, printers, fit)


def validate_distribution_plan(plan: Mapping, plates: list[Mapping], printers: list[Mapping] | None = None,
                               fit: Fit | None = None) -> list[str]:
    """Problems with a plan, in words; an empty list means it is sound.

    Always checks that no plate is assigned twice or unknown, that every
    assignment carries its plate's exact part keys and scale, that no part
    key appears twice, that scale is uniform, that each assignment names
    printer, model, profile, material and tool, and that the digest matches.
    An offered plan must also cover every plate on at least two printers.
    With ``printers`` it also checks each assigned printer is known, available
    and has the recorded material on the recorded tool; with ``fit`` it checks
    the plate was proved to fit there. Assignments the plan itself lists in
    ``needs_attention`` skip those printer checks, since the plan already says
    their printer can no longer take them.
    """
    problems = []
    if plan.get("schema") != SCHEMA:
        problems.append(f"plan schema is {plan.get('schema')!r}, expected {SCHEMA!r}")
    by_plate = _plates_by_id(plates)
    assignments = list(plan.get("assignments") or ())
    seen, seen_parts, scales = set(), set(), set()
    for a in assignments:
        pid = a.get("plate_id")
        if pid in seen:
            problems.append(f"{pid} is assigned more than once")
            continue
        seen.add(pid)
        plate = by_plate.get(pid)
        if plate is None:
            problems.append(f"{pid} is not a plate of this project")
            continue
        if list(a.get("part_keys") or ()) != list(plate["part_keys"]):
            problems.append(f"{pid} parts changed from {list(plate['part_keys'])} to {a.get('part_keys')}")
        if a.get("scale") != plate.get("scale"):
            problems.append(f"{pid} scale changed from {plate.get('scale')} to {a.get('scale')}")
        scales.add(a.get("scale"))
        for key in a.get("part_keys") or ():
            if key in seen_parts:
                problems.append(f"part {key} appears on more than one plate")
            seen_parts.add(key)
        for field in ("printer_id", "printer_model", "profile", "material"):
            if not a.get(field):
                problems.append(f"{pid} does not record its {field.replace('_', ' ')}")
        if a.get("tool") is None:
            problems.append(f"{pid} does not record its tool")
    if len(scales) > 1:
        problems.append("plates are at different scales: " + ", ".join(sorted(str(s) for s in scales)))
    if plan.get("offered"):
        missing = [pid for pid in _sorted_ids(by_plate) if pid not in seen]
        if missing:
            problems.append("offered plan leaves plates unassigned: " + ", ".join(missing))
        if len({a.get("printer_id") for a in assignments}) < 2:
            problems.append("offered plan does not use two or more printers")
        if len(by_plate) < 2:
            problems.append("a one-plate project must not be distributed")
        if plan.get("unassigned") or plan.get("needs_attention"):
            problems.append("offered plan still has plates without a usable printer")
    if plan.get("assignment_digest") != assignment_digest(assignments):
        problems.append("assignment digest does not match the assignments")
    if printers is not None:
        known = _by_id(printers)
        stale = {row.get("plate_id") for row in plan.get("needs_attention") or ()}
        for a in assignments:
            pid, printer = a.get("plate_id"), known.get(a.get("printer_id"))
            if pid in stale:
                continue
            if printer is None:
                problems.append(f"{pid} is assigned to unknown printer {a.get('printer_id')}")
                continue
            if availability_reasons(printer):
                problems.append(f"{pid} is assigned to {_label(printer)}, which is not available")
            if a.get("printer_model") != printer.get("model"):
                problems.append(f"{pid} records model {a.get('printer_model')}, "
                                f"{_label(printer)} is {printer.get('model')}")
            plate = by_plate.get(pid)
            if plate is not None:
                tool, why = _material_match(plate, printer)
                if why or tool != a.get("tool"):
                    problems.append(f"{pid} on {_label(printer)}: " + (why or f"material is on tool {tool}, "
                                                                       f"not tool {a.get('tool')}"))
                if fit is not None and _fit_verdict(fit, plate, printer) is not True:
                    problems.append(f"{pid} was not proved to fit {_label(printer)}")
    return problems


def assignment_digest(assignments: list[Mapping]) -> str:
    """SHA-256 of what goes where, independent of list order and approval state."""
    rows = sorted(([a.get("plate_id"), list(a.get("part_keys") or ()), a.get("scale"), a.get("printer_id"),
                    a.get("profile"), a.get("material"), a.get("color"), a.get("tool")] for a in assignments),
                  key=lambda row: _natural_key(str(row[0])))
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ---------------------------------------------------------------- internals

def _check_inputs(plates, printers):
    ids = [p.get("id") for p in plates]
    if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("every plate needs a unique id")
    keys = [k for p in plates for k in p.get("part_keys") or ()]
    if any(not p.get("part_keys") for p in plates) or len(set(keys)) != len(keys):
        raise ValueError("every plate needs parts, and no part may be on two plates")
    printer_ids = [p.get("id") for p in printers]
    if any(not isinstance(i, str) or not i for i in printer_ids) or len(set(printer_ids)) != len(printer_ids):
        raise ValueError("every printer needs a unique id")


def _usable_scale(scale):
    """A scale is a finite number above zero; a missing, zero or text scale
    would otherwise pass as "uniform" when every plate shares it."""
    return (isinstance(scale, (int, float)) and not isinstance(scale, bool)
            and _finite(scale) and scale > 0)


def _refusal(plates, printers, source_kind):
    if len(plates) < 2:
        return "This project fits on one plate, so it stays on one printer."
    scope = source_in_scope(source_kind)
    if scope:
        return scope
    scales = [p.get("scale") for p in plates]
    if not all(_usable_scale(s) for s in scales):
        return "The plates do not record a usable scale, so they are not one full-size split."
    if len(set(scales)) != 1:
        return "The plates are at different scales, so they are not one full-size split."
    available = [p for p in printers if not availability_reasons(p)]
    if len(available) < 2:
        return (f"Distribution needs at least two available printers; "
                f"{len(available)} {'is' if len(available) == 1 else 'are'} available.")
    return ""


def _compatibility(plates, printers, fit):
    """Verdict for each (plate, printer): (tool, "") when it can take the plate, else (None, reason)."""
    table = {}
    for plate in plates:
        for printer in printers:
            unavailable = availability_reasons(printer)
            if unavailable:
                table[plate["id"], printer["id"]] = (None, "; ".join(unavailable))
                continue
            verdict = _fit_verdict(fit, plate, printer)
            if verdict is not True:
                table[plate["id"], printer["id"]] = (None, verdict)
                continue
            table[plate["id"], printer["id"]] = _material_match(plate, printer)
    return table


def _fit_verdict(fit, plate, printer):
    if isinstance(fit, Mapping):
        verdict = fit.get((plate["id"], printer["id"]))
    else:
        verdict = fit(plate, printer)
    if verdict is True:
        return True
    if isinstance(verdict, str) and verdict.strip():
        return verdict
    return f"no fit proof for {plate['id']} on {_label(printer)}"


def _material_match(plate, printer):
    """(tool, "") for the lowest tool holding the plate's material and color, else (None, reason)."""
    want, color = _norm(plate.get("material")), _norm_color(plate.get("color"))
    if not want:
        return None, f"{plate['id']} has no recorded material, so no tool can be matched"
    loaded = sorted((row for row in printer.get("loaded") or () if row.get("tool") is not None),
                    key=lambda row: _tool_key(row["tool"]))
    for row in loaded:
        if _norm(row.get("material")) == want and (not color or _norm_color(row.get("color")) == color):
            return row["tool"], ""
    have = ", ".join(f"{row.get('material') or 'unknown'}"
                     + (f" ({row.get('color')})" if row.get("color") else "")
                     + f" on tool {row['tool']}" for row in loaded) or "nothing"
    need = plate.get("material") + (f" ({plate.get('color')})" if color else "")
    return None, f"has no {need} loaded; it has {have}"


def _assign(plates, printers, table, loads, avoid=None):
    """Longest plate first onto the least loaded printer that can take it."""
    order = sorted(plates, key=lambda p: (-_seconds(p), _natural_key(p["id"])))
    loads = {pid: list(rows) for pid, rows in loads.items()}
    by_id = _by_id(printers)
    assignments, unassigned = [], []
    for plate in order:
        options = [pid for pid in sorted(by_id) if pid != avoid and table[plate["id"], pid][0] is not None]
        if not options:
            reasons = [f"{_label(by_id[pid])}: "
                       + ("it is the printer this plate is leaving" if pid == avoid
                          else table[plate["id"], pid][1]) for pid in sorted(by_id)]
            unassigned.append({"plate_id": plate["id"], "reasons": reasons})
            continue
        target = min(options, key=lambda pid: _load_key(pid, loads.get(pid, ())))
        row = _row(plate, by_id[target], table)
        assignments.append(row)
        loads.setdefault(target, []).append(row)
    return _sorted_by_plate(assignments), sorted(unassigned, key=lambda u: _natural_key(u["plate_id"]))


# Upper bound on the complete assignments _spread compares one by one. A
# full-size split has a handful of plates and printers (six plates that each
# fit five printers is 15,625), so real projects get the exact search. Past
# the bound it compares only the plans that move one plate off the printer
# the greedy pass used. That still finds a two-printer plan whenever one
# exists: that printer takes every plate, so a plan exists exactly when some
# plate can also go elsewhere. Only the balance may be worse.
SPREAD_SEARCH_LIMIT = 50_000


def _spread(plates, printers, table, greedy):
    """The most balanced complete plan on two or more printers, or [] when none exists.

    Called when the greedy pass put every plate on one printer, which can
    happen when the longest plate is placed first on a printer that a later
    plate alone can use. Balance is compared like the greedy pass: the
    busiest printer's estimated time first, then plate counts, then printer
    ids in plate order, so the answer does not depend on input order.
    """
    order = sorted(plates, key=lambda p: _natural_key(p["id"]))
    by_id = _by_id(printers)
    options = [[pid for pid in sorted(by_id) if table[p["id"], pid][0] is not None] for p in order]
    if math.prod(len(o) for o in options) <= SPREAD_SEARCH_LIMIT:
        candidates = itertools.product(*options)
    else:
        placed = {a["plate_id"]: a["printer_id"] for a in greedy}
        base = tuple(placed[p["id"]] for p in order)
        candidates = (base[:i] + (pid,) + base[i + 1:]
                      for i, row in enumerate(options) for pid in row if pid != base[i])
    best = min((c for c in candidates if len(set(c)) >= 2),
               key=lambda choice: _balance_key(order, choice, by_id), default=None)
    if best is None:
        return []
    return _sorted_by_plate([_row(p, by_id[pid], table) for p, pid in zip(order, best, strict=True)])


def _balance_key(order, choice, printer_ids):
    seconds = dict.fromkeys(printer_ids, 0.0)
    counts = dict.fromkeys(printer_ids, 0)
    for plate, pid in zip(order, choice, strict=True):
        seconds[pid] += _seconds(plate)
        counts[pid] += 1
    return (sorted(seconds.values(), reverse=True), sorted(counts.values(), reverse=True), choice)


def _row(plate, printer, table):
    return {"plate_id": plate["id"], "part_keys": list(plate["part_keys"]), "scale": plate.get("scale"),
            "printer_id": printer["id"], "printer_model": printer.get("model"), "profile": printer.get("profile"),
            "material": plate.get("material"), "color": plate.get("color"),
            "tool": table[plate["id"], printer["id"]][0], "estimated_seconds": plate.get("estimated_seconds"),
            "approval": "pending"}


def _load_key(printer_id, rows):
    # Ties go to the lower printer id, not roster position, so the plan does not depend on list order.
    return (sum(_seconds(r) for r in rows), len(rows), printer_id)


def _skeleton(plates, printers, table):
    return {
        "schema": SCHEMA, "revision": 1, "offered": False, "reason": "",
        "plate_forming": {"rule": PLATE_FORMING_RULE, "bed_mm": plate_forming_bed(printers)},
        "assignments": [], "unassigned": [], "needs_attention": [],
        "compatibility": [
            {"plate_id": pl, "printer_id": pr, "ok": table[pl, pr][0] is not None,
             "tool": table[pl, pr][0], "reason": table[pl, pr][1]}
            for pl in _sorted_ids(_plates_by_id(plates)) for pr in sorted(_by_id(printers))],
    }


def _finish(plan, plates, printers, fit):
    by_printer = {}
    for a in plan["assignments"]:
        by_printer.setdefault(a["printer_id"], []).append(a["plate_id"])
    plan["printers"] = [
        {"printer_id": p["id"], "name": _label(p), "model": p.get("model"),
         "available": not availability_reasons(p), "reasons": availability_reasons(p),
         "plates": by_printer.get(p["id"], [])}
        for p in sorted(printers, key=lambda p: p["id"])]
    plan["assignments"] = _sorted_by_plate(plan["assignments"])
    plan["sequential"] = _sequential(plates, printers, plan["compatibility"])
    plan["assignment_digest"] = assignment_digest(plan["assignments"])
    problems = validate_distribution_plan(plan, plates, printers, fit)
    if problems:
        raise RuntimeError("distribution plan failed its own validation: " + "; ".join(problems))
    return plan


def _sequential(plates, printers, compatibility):
    """Whether one available printer can take every plate in turn."""
    ok = {}
    for row in compatibility:
        ok.setdefault(row["printer_id"], []).append(row["ok"])
    able = [pid for pid in sorted(ok) if all(ok[pid])] if plates else []
    if able:
        return {"feasible": True, "printer_ids": able, "reason": ""}
    return {"feasible": False, "printer_ids": [],
            "reason": "No single available printer can take every plate."}


def _plates_by_id(plates):
    return {p["id"]: p for p in plates}


def _by_id(printers):
    return {p["id"]: p for p in printers}


def _sorted_ids(mapping):
    return sorted(mapping, key=_natural_key)


def _sorted_by_plate(rows):
    return sorted(rows, key=lambda a: _natural_key(a["plate_id"]))


def _copy(assignment):
    return json.loads(json.dumps(assignment))


def _natural_key(text):
    return [(0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"(\d+)", text)]


def _tool_key(tool):
    return (0, tool, "") if isinstance(tool, int) and not isinstance(tool, bool) else (1, 0, str(tool))


def _seconds(row):
    # NaN or infinity would make every load comparison meaningless, so it counts as no estimate.
    value = row.get("estimated_seconds")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and _finite(value):
        return float(value)
    return 0.0


def _norm(text):
    return str(text or "").strip().casefold()


def _norm_color(text):
    return str(text or "").strip().lstrip("#").upper()


def _label(printer):
    return str(printer.get("name") or printer.get("id"))


def _mm(value):
    return f"{float(value):g}"
