"""Append verified OrcaSlicer 2.5.5 profile identities to printer facts."""
from __future__ import annotations

import json
from pathlib import Path

_IDENTITIES = json.loads(Path(__file__).with_name("orca_255_identities.json").read_text(encoding="utf-8"))
_VENDOR_NAMES = {
    "anycubic": "Anycubic",
    "bambulab": "BBL",
    "creality": "Creality",
    "elegoo": "Elegoo",
    "elegoo_sdcp": "Elegoo",
    "prusa": "Prusa",
    "qidi": "Qidi",
}


def append_255_identity(facts: dict, family: str, model: str) -> None:
    """Record tree and packed-cache hashes from the pinned 2.5.5 release."""
    try:
        variants = _IDENTITIES[family][model]
    except KeyError as exc:
        raise KeyError(f"no OrcaSlicer 2.5.5 identity for {family}/{model}") from exc
    current = facts["orca_identity"]
    additions = []
    vendor = _VENDOR_NAMES[family]
    for packaging in ("tree", "packed"):
        item = variants[packaging]
        suffix = ", packed cache" if packaging == "packed" else ""
        entry = {
            "label": f"OrcaSlicer 2.5.5 ({vendor} vendor profiles {item['version']}{suffix})",
            "vendor_version": item["version"],
            "sha256": item["sha256"],
        }
        if family == "bambulab":
            entry["filaments"] = item.get("filaments", {})
        additions.append(entry)
    facts["orca_identity"] = type(current)(
        tuple(current.value) + tuple(additions), current.source, current.verified
    )
