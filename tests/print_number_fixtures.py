"""Stand-ins for launches minted at start, for tests about resolving "print N".

A launch the print list only discovered has no fingerprint of the bytes it ran,
so "print N" offers a re-slice for it (#2245). Tests whose subject is number
resolution or the reprint conversation number their archive and then record
the hash a launch minted at start would carry.
"""
import hashlib
from pathlib import Path

from print_handy.runtime import print_control


def fingerprint_launches(archive: Path | None = None, numbers_path: Path | None = None) -> None:
    rows = {row["index"]: row for row in print_control.printed_jobs(archive, numbers_path)}
    registry = print_control._load_number_registry(numbers_path)
    for entry in registry["launches"]:
        row = rows.get(entry["number"]) or {}
        artifact = entry.get("artifact") or row.get("artifact")
        if artifact and Path(artifact).is_file():
            entry["gcode_sha256"] = hashlib.sha256(Path(artifact).read_bytes()).hexdigest()
    print_control._save_number_registry(registry, numbers_path)
