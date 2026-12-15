"""Prepare a recorded distribution: each assigned plate checked and sliced for its printer (#2037, slice 4).

Opt-in: nothing here runs unless an operator asks with
``model_job distribution-plan <plan_id> --prepare``. It works only from the
proposal kept on the plan record (plan_distribution.record) and refuses a
record the plan no longer matches, so a stale proposal is never prepared.

A plate assigned to the printer it was laid out and sliced for keeps its own
verified G-code; it is not sliced again. A plate assigned to another printer
is checked first: its saved split plan must still verify for the printer it
was approved for, and the plate, its recorded transforms unchanged, must fit
the destination's own geometry (core.printer_geometry: bed, height, edge
margin and bed exclusions). It is then sliced through the ordinary slicer
(jobs.slice.slice_job) in a job of its own for that printer, with that
printer's profile and the tool the proposal named.

A plate that fails is recorded as failed with its reason and the others carry
on; it is never moved to another printer, rescaled or re-split. Slicing is
disk only: nothing is uploaded or started, no printer is contacted and every
assignment stays pending approval.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping

from .. import printers, settings
from ..core import printer_geometry, printer_state, source_colors
from ..gcode.artifact import file_sha256
from ..jobs import store
from . import plan_distribution, print_next, print_records, state_file
from .plan_distribution import ASSIGNMENT_KEY, DistributionError

CHECK_RULE = "split_plan_placements_on_destination_geometry"
# Mirrors distribution_start.STARTED_STATES (which imports this module): a plate that may be on a printer.
STARTED_STATES = ("starting", "started", "start_uncertain")
JOBS_DIR = "distribution"
# The slicing inputs a destination job takes from the plate's own job (the fields the
# slice recipe reads); the printer, the filament choice and the split binding are its own.
CARRIED = ("title", "downloaded_file", "audit", "scale", "orientation", "unit_decision", "plate_mode",
           "fit_brim_policy", "support_decision", "edit_settings", "project_id", "project_source_kind")


class _Failed(Exception):
    """One plate cannot be prepared; the reason is recorded and the other plates carry on."""


def prepare(plan_id: str, slice_job: Callable[[Path], Any] | None = None) -> tuple[dict[str, Any], dict[str, list]]:
    """Prepare every assigned plate of the recorded proposal. Returns the updated plan and the outcome per plate."""
    if slice_job is None:
        from ..jobs.slice import slice_job
    try:
        plan = print_next.load_plan(plan_id)
    except print_next.NextPlateError as exc:
        raise DistributionError(str(exc)) from exc
    block = _current(plan_id, plan)
    digest = block["proposal"]["assignment_digest"]
    rows = [{**row, "assignment_digest": digest} for row in block["proposal"]["assignments"]]
    parts = {str(p.get("id")): p for p in plan.get("parts") or () if isinstance(p, dict)}
    results: dict[str, dict[str, Any]] = {}
    outcome: dict[str, list] = {"prepared": [], "kept": [], "failed": [], "started": []}
    for row in rows:
        pid, kept = row["plate_id"], parts[row["plate_id"]][ASSIGNMENT_KEY]
        if kept.get("state") in STARTED_STATES:
            # May already be on its printer: never sliced or bound again (distribution_start).
            outcome["started"].append(pid)
            continue
        if _still_prepared(kept, row) is None:
            outcome["kept"].append(pid)
            continue
        try:
            artifact = _prepare_plate(plan, parts[pid], row, slice_job)
        except _Failed as exc:
            results[pid] = {"state": "failed", "failure": str(exc)}
            outcome["failed"].append(pid)
        else:
            results[pid] = {"state": "prepared", "artifact": artifact}
            outcome["prepared"].append(pid)
    path = plan_distribution._plan_path(plan_id)
    with state_file.locked(path, raise_on_timeout=True):
        try:
            latest = print_next.load_plan(plan_id)
        except print_next.NextPlateError as exc:
            raise DistributionError(str(exc)) from exc
        # Slicing ran without the lock: a plate can have completed or a new proposal can
        # have been recorded since. Nothing is bound to a record that changed.
        if _current(plan_id, latest, while_preparing=True)["proposal"]["assignment_digest"] != digest:
            raise DistributionError(f"plan {plan_id} got a new proposal while its plates were prepared; "
                                    "ask for a fresh proposal")
        stamp = print_records.utc_now()
        rows_by_id = {row["plate_id"]: row for row in rows}
        for part in latest.get("parts") or ():
            pid = str(part.get("id")) if isinstance(part, dict) else ""
            result = results.get(pid)
            if result and part[ASSIGNMENT_KEY].get("state") in STARTED_STATES:
                # Started while this run sliced: its start record stands and nothing is bound over it.
                for key in ("prepared", "failed"):
                    if pid in outcome[key]:
                        outcome[key].remove(pid)
                outcome["started"].append(pid)
                continue
            if result:
                if _still_prepared(part[ASSIGNMENT_KEY], rows_by_id[pid]) is None:
                    # Another concurrent run bound a verified artifact for this proposal while we sliced.
                    for key in ("prepared", "failed"):
                        if pid in outcome[key]:
                            outcome[key].remove(pid)
                    outcome["kept"].append(pid)
                    continue
                kept = {k: v for k, v in part[ASSIGNMENT_KEY].items() if k not in ("artifact", "failure")}
                part[ASSIGNMENT_KEY] = {**kept, **result, "prepared_at": stamp}
        print_records._atomic_write(path, json.dumps(latest, ensure_ascii=False, indent=2) + "\n")
    return latest, outcome


def command(plan_id: str, *, as_json: bool = False) -> str:
    """The ``model_job distribution-plan <plan_id> --prepare`` answer."""
    plan, outcome = prepare(plan_id)
    if as_json:
        return json.dumps({"plan_id": plan.get("plan_id"), **outcome, "distribution": plan["distribution"],
                           "assignments": {str(p["id"]): p[ASSIGNMENT_KEY] for p in plan.get("parts") or ()
                                           if isinstance(p, dict) and ASSIGNMENT_KEY in p}}, indent=2)
    words = {"prepared": "prepared", "kept": "already prepared and not sliced again", "failed": "failed",
             "started": "already sent to start and left alone"}
    counts = ", ".join(f"{len(ids)} {words[key]}" for key, ids in outcome.items() if ids)
    return (f"Prepared the recorded distribution of plan {plan.get('plan_id')}: {counts}.\n"
            + plan_distribution.describe(plan, plan["distribution"]))


def _current(plan_id: str, plan: Mapping[str, Any], while_preparing: bool = False) -> dict[str, Any]:
    """The recorded proposal, refused unless it still matches the plan's remaining plates and assignments."""
    block, problems = plan_distribution.recorded(plan)
    if block is None:
        raise DistributionError(f"plan {plan_id} has no recorded distribution proposal")
    when = " while its plates were prepared" if while_preparing else " since the proposal was recorded"
    if problems:
        raise DistributionError(f"plan {plan_id} changed{when}: {'; '.join(problems)}; ask for a fresh proposal")
    proposal = block["proposal"]
    if not plan_distribution.assigns_plates(proposal):
        raise DistributionError(f"the recorded proposal for plan {plan_id} assigns no plates: {proposal.get('reason')}")
    change = plan_distribution.unsettled_change(plan_id, plan, block, when)
    if change:
        raise DistributionError(change)
    parts = {str(p.get("id")): p for p in plan.get("parts") or () if isinstance(p, dict)}
    for row in proposal["assignments"]:
        kept = (parts.get(row["plate_id"]) or {}).get(ASSIGNMENT_KEY) or {}
        if kept.get("assignment_digest") != proposal["assignment_digest"] or kept.get("tool") != row.get("tool"):
            raise DistributionError(f"plan {plan_id} changed{when}: {row['plate_id']}'s recorded assignment "
                                    "does not match the proposal; ask for a fresh proposal")
    return block


def _still_prepared(kept: Mapping[str, Any], row: Mapping[str, Any]) -> str | None:
    """None when a prepared plate's bound G-code is still the verified slice for its printer, else why not."""
    artifact = kept.get("artifact") if kept.get("state") == "prepared" else None
    if not isinstance(artifact, dict):
        return "it is not prepared"
    if any(artifact.get(key) != row.get(key) for key in ("printer_id", "tool", "assignment_digest")):
        return "it was prepared for another assignment"
    try:
        job = json.loads(Path(str(artifact["job_json"])).read_text(encoding="utf-8"))
        gcode = Path(str(artifact["gcode"]))
        problem = store.unverified_artifact(job)
        if problem:
            return problem
        if not _made(job, gcode) or file_sha256(gcode) != artifact.get("gcode_sha256"):
            return "its G-code is no longer the one bound to the plan"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"its prepared job cannot be read ({_one_line(exc)})"
    return None


def _prepare_plate(plan: Mapping[str, Any], part: Mapping[str, Any], row: Mapping[str, Any],
                   slice_job: Callable[[Path], Any]) -> dict[str, Any]:
    """Check and slice one plate for its assigned printer; raise _Failed with the reason."""
    dest = row["printer_id"]
    name = _name(dest)
    job_path = Path(str(part.get("job_json") or ""))
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _Failed(f"its job record cannot be read ({_one_line(exc)})") from exc
    gcode = Path(str(part.get("gcode_path") or "")).resolve()
    base = {"printer_id": dest, "printer_model": row.get("printer_model"), "profile": row.get("profile"),
            "tool": row.get("tool"), "assignment_digest": row.get("assignment_digest")}
    if dest == store._job_printer_id(job):
        # Laid out and sliced for this printer already: its own slice is the right one.
        problem = store.unverified_artifact(job)
        if problem or not _made(job, gcode):
            raise _Failed(f"its own slice for {name} cannot be used: {problem or 'the G-code is not part of it'}")
        # The proposal names the tool that holds the plate's material now; the plate's own G-code
        # prints from the tool it was sliced for. They must be the same tool, or the G-code is not bound.
        sliced = _sliced_tool(job, gcode)
        if sliced is None or sliced != _tool(row.get("tool")):
            was = f"was sliced for tool {sliced}" if sliced is not None else "names no tool it was sliced for"
            raise _Failed(f"its own slice for {name} {was}, but tool {row.get('tool')} holds its material now; "
                          f"re-slice it for tool {row.get('tool')} before preparing it")
        return {**base, "check": "laid out for this printer", "sliced": False,
                "job_json": str(job_path), "gcode": str(gcode), "gcode_sha256": _sha256(gcode, name)}
    # Only a full-size split plate carries the recorded transforms a destination check needs.
    split = job.get("full_size_split_plan")
    if not isinstance(split, dict) or not split.get("plates"):
        raise _Failed(f"only a full-size split plate can be prepared for another printer, so not for {name}")
    found = next((r for r in job.get("derived_plates") or () if isinstance(r, dict) and r.get("gcode")
                  and Path(str(r["gcode"])).resolve() == gcode), None)
    index = (found or {}).get("plate_id")
    if (type(index) is not int or not 1 <= index <= len(split["plates"])
            or sorted(split["plates"][index - 1]) != sorted(row.get("part_keys") or ())):
        raise _Failed("its G-code cannot be matched to one plate of its split plan")
    dest_job = _destination_job(plan, part, job, job_path, split, index, row)
    jobs_root = job_path.parent / JOBS_DIR
    slug = f"{print_records._safe_slug(str(part['id']))}-{print_records._safe_slug(dest)}"
    try:
        jobs_root.mkdir(parents=True, exist_ok=True)
        # Slice each attempt in an isolated folder so concurrent prepares cannot overwrite each other.
        folder = Path(tempfile.mkdtemp(prefix=f"{slug}-", dir=jobs_root)) / slug
        folder.mkdir(parents=True, exist_ok=True)
        store.write_job(folder, dest_job)
    except OSError as exc:  # a full or read-only disk fails this plate, not the whole run
        raise _Failed(f"its job for {name} could not be written ({_one_line(exc) or type(exc).__name__})") from exc
    try:
        slice_job(folder / "JOB.json")
    except (Exception, SystemExit) as exc:  # fail closed: this plate fails, the others carry on
        raise _Failed(f"slicing it for {name} failed: {_one_line(exc) or type(exc).__name__}") from exc
    try:
        sliced = json.loads((folder / "JOB.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _Failed(f"its sliced job for {name} cannot be read ({_one_line(exc) or type(exc).__name__})") from exc
    problem = store.unverified_artifact(sliced)
    made = [Path(str(r["gcode"])) for r in sliced.get("derived_plates") or ()
            if isinstance(r, dict) and r.get("gcode") and r.get("plate_id") == index]
    if problem or len(made) != 1:
        raise _Failed(f"its slice for {name} did not verify: {problem or 'no single G-code for the plate'}")
    return {**base, "check": CHECK_RULE, "sliced": True, "job_json": str(folder / "JOB.json"),
            "gcode": str(made[0]), "gcode_sha256": _sha256(made[0], name)}


def _destination_job(plan: Mapping[str, Any], part: Mapping[str, Any], job: Mapping[str, Any], job_path: Path,
                     split: Mapping[str, Any], index: int, row: Mapping[str, Any]) -> dict[str, Any]:
    """A job for the destination printer holding the one plate, after its destination check passes."""
    from ..jobs import filament
    dest, name = row["printer_id"], _name(row["printer_id"])
    decisions = job.get("color_decisions")
    selection = decisions.get("selection") if isinstance(decisions, dict) else None
    if not isinstance(decisions, dict) or decisions.get("mode") != "single_color" or not isinstance(selection, dict):
        raise _Failed("only a one-color split plate can be prepared for another printer")
    source = Path(str(job.get("downloaded_file") or ""))
    try:
        manifest = source_colors.inventory(source)
        keys = [p["key"] for p in manifest.get("parts") or ()]
        # The plan must still be the one approved for the printer it was laid out for:
        # only that plan is bound again for the destination.
        here = store._job_printer_id(job)
        adapter = store._job_adapter(job)
        printer_geometry.verify_split_plan_binding(
            split, printer_id=here, adapter=adapter,
            geometry=printer_geometry.resolve_printer_geometry(here, adapter),
            source_sha256=file_sha256(source), expected_parts=set(keys), slot=selection.get("slot"),
            decision_sha=store.decisions_digest(decisions), slice_approval=job.get("slice_approval"),
            job_printer_model=job.get("printer_model"))
        entry = settings.by_id(dest)
        dest_adapter = printers.get(entry["model"], settings.view_for(dest))
        geometry = printer_geometry.resolve_printer_geometry(dest, dest_adapter)
    except Exception as exc:  # fail closed: a plan that cannot be verified is not bound again
        raise _Failed(f"its split plan cannot be checked for {name}: {_one_line(exc)}") from exc
    shifts = split.get("shifts_by_plate") or []
    one = {**split, "plates": [split["plates"][index - 1]],
           "shifts_by_plate": [shifts[index - 1]] if shifts else []}
    try:
        printer_geometry.validate_split_plan_placements(source, one, geometry, manifest)
    except Exception as exc:
        # The check numbers the one plate it was given as plate 1.
        raise _Failed(f"it does not fit {name}: {_one_line(exc).replace('plate 1 ', '', 1)}") from exc
    try:
        chosen = filament.resolve_filament_selection(
            printer_state.load(dest), {"slot": row.get("tool"), "material": row.get("material"),
                                       "color": row.get("color")}, adapter=dest_adapter)
    except Exception as exc:
        raise _Failed(f"tool {row.get('tool')} on {name} cannot be used: {_one_line(exc)}") from exc
    dest_decisions = {**decisions, "selection": chosen}
    dest_split = {key: value for key, value in split.items() if key != "binding"}
    try:
        dest_split["binding"] = printer_geometry.build_split_plan_binding(
            dest_split, geometry, manifest["source_sha256"], keys, dest_decisions)
    except Exception as exc:  # fail closed: no binding for this printer, so no job for it
        raise _Failed(f"its split plan cannot be bound for {name}: {_one_line(exc) or type(exc).__name__}") from exc
    dest_job = {key: job[key] for key in CARRIED if key in job}
    dest_job.update({"printer_id": dest, "printer_model": dest_adapter.key, "full_size_split_plan": dest_split,
                     "color_decisions": dest_decisions, "distribution_plates": [index],
                     **({"filament_selection": chosen} if job.get("filament_selection") else {}),
                     "distribution_prepare": {"plan_id": plan.get("plan_id"), "plate_id": str(part["id"]),
                                              "from_job": str(job_path), "assignment_digest":
                                              row.get("assignment_digest"), "requested": "operator"}})
    return dest_job


def _sliced_tool(job: Mapping[str, Any], gcode: Path) -> int | None:
    """The tool (slot) the job's G-code was sliced for: its derived plate's slot, else the job's selection."""
    want = Path(gcode).resolve()
    for row in job.get("derived_plates") or ():
        if isinstance(row, dict) and row.get("gcode") and Path(str(row["gcode"])).resolve() == want \
                and row.get("slot") is not None:
            return _tool(row["slot"])
    decisions = store.effective_color_decisions(job)
    selection = decisions.get("selection") if isinstance(decisions, dict) else None
    if not isinstance(selection, dict):
        selection = job.get("filament_selection")
    return _tool(selection.get("slot")) if isinstance(selection, dict) else None


def _tool(value: Any) -> int | None:
    try:
        return int(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def _sha256(gcode: Path, name: str) -> str:
    try:
        return file_sha256(gcode)
    except OSError as exc:
        raise _Failed(f"its G-code for {name} cannot be read ({_one_line(exc) or type(exc).__name__})") from exc


def _made(job: Mapping[str, Any], gcode: Path) -> bool:
    """Whether ``gcode`` is one of the G-code files the job's own slice made."""
    return Path(gcode).resolve() in {path.resolve() for path in store.artifact_gcodes(job)}


def _name(printer_id: str) -> str:
    try:
        return settings.by_id(printer_id).get("name") or printer_id
    except settings.SettingsError:
        return printer_id


def _one_line(exc: BaseException) -> str:
    return " ".join(str(exc).split())
