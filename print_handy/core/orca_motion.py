"""Each printer's own speeds, accelerations and retraction, taken from OrcaSlicer's profile for it.

A template folder (``print_handy/templates/orca/<folder>/``) may hold a ``motion.json``: the motion settings
of OrcaSlicer's profile for that printer, one entry per nozzle size OrcaSlicer has a profile for. The folder's
machine.json and process.json carry the 0.4 mm entry; ``apply`` puts another size's entry over them for a slice
with that nozzle fitted. A folder without the file (the Flashforge and Snapmaker templates, which are tuned on
their own, and an operator's own [orca] templates) is used as it stands.

Each entry also holds the flow ratio, volumetric speed and minimum layer time of OrcaSlicer's PLA profile for the
printer (``pla_tuning``). They stand in for the PLA recipe the tuned printers carry in their settings.

The files are written by ``scripts/build_orca_motion.py`` from OrcaSlicer's ``resources/profiles`` (AGPL-3.0,
the license Print Handy has; see NOTICE), never by hand.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

FILE = "motion.json"
_PROCESS = re.compile(r"(_speed|_speed_classic|_acceleration|_jerk)$|^accel_to_decel_")
_MACHINE = re.compile(r"^(machine_max_|machine_min_(extruding|travel)_rate$|retract_|retraction_(length|speed|minimum_travel)$"
                      r"|deretraction_speed$|wipe$|wipe_distance$|z_hop$)")
# Not taken from OrcaSlicer's profile. Only a multi-material change uses the first two. The hop type stays the
# template's Normal Lift, the only one the slice guard permits: the others sweep sideways near clips and edges.
_NOT_MOTION = frozenset({"retract_length_toolchange", "retract_restart_extra_toolchange", "z_hop_types"})


class OrcaMotionError(RuntimeError):
    """A motion.json is unreadable or not in the shape this module writes."""


def is_motion_key(kind: str, key: str) -> bool:
    """True when ``key`` of a ``machine`` or ``process`` profile says how fast or how the printer moves."""
    return key not in _NOT_MOTION and bool((_MACHINE if kind == "machine" else _PROCESS).search(key))


def load(templates: Path) -> dict[str, Any] | None:
    """The template folder's motion data, or None when it has none."""
    path = Path(templates) / FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not all(isinstance(row[kind], dict) for row in data["nozzles"].values()
                   for kind in ("machine", "process")) or "0.4" not in data["nozzles"]:
            raise ValueError("expected a machine and a process table per nozzle size, 0.4 among them")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise OrcaMotionError(f"invalid printer motion data in {path}: {exc}") from exc
    return data


def overlay(profile: dict[str, Any], kind: str, values: dict[str, Any]) -> dict[str, Any]:
    """``profile`` with its motion settings replaced by ``values``.

    A motion setting ``values`` lacks is one OrcaSlicer's profile leaves to OrcaSlicer's own default, so the
    template's value for it is dropped, never kept from another printer.
    """
    return {**{key: value for key, value in profile.items() if not is_motion_key(kind, key)}, **values}


def apply(machine: dict[str, Any], process: dict[str, Any], templates: Path,
          nozzle_mm: float) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """(machine, process, the OrcaSlicer profile used) for the fitted nozzle.

    The third value is None when the folder has no motion data: nothing is changed then. A size OrcaSlicer has
    no profile for keeps the printer's own 0.4 mm motion; the material's flow limit still slows a wide line down.
    """
    data = load(templates)
    if data is None:
        return machine, process, None
    row = data["nozzles"].get(f"{float(nozzle_mm):g}") or data["nozzles"]["0.4"]
    return (overlay(machine, "machine", row["machine"]), overlay(process, "process", row["process"]),
            f"{row['process_preset']} ({row['machine_preset']})")


# OrcaSlicer filament setting -> its [material_tuning] key.
PLA_KEYS = {"filament_flow_ratio": "flow_ratio", "filament_max_volumetric_speed": "max_volumetric_speed",
            "slow_down_layer_time": "min_layer_time"}


def pla_tuning(templates: Path, nozzle_mm: float) -> tuple[dict[str, float], str | None]:
    """(the [material_tuning] keys, the profile's name) of OrcaSlicer's PLA profile for the printer and nozzle.

    Empty for a folder without motion data, or with a copy made before it held PLA limits. A size without its own entry uses the 0.4 mm one.
    """
    data = load(templates)
    if data is None:
        return {}, None
    row = data["nozzles"].get(f"{float(nozzle_mm):g}") or data["nozzles"]["0.4"]
    return dict(row.get("pla") or {}), row.get("pla_preset")
