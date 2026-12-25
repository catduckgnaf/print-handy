#!/usr/bin/env python3
"""Write (or check) each shipped template's speeds, retraction and PLA limits from OrcaSlicer's profiles.

    python3 scripts/build_orca_motion.py                  # fetch the pinned OrcaSlicer, rewrite the templates
    python3 scripts/build_orca_motion.py --orca-root DIR  # use an existing OrcaSlicer checkout instead
    python3 scripts/build_orca_motion.py --check          # fail when a template does not match

For every printer in PRESETS this writes ``motion.json`` in its template folder (one entry per nozzle size the
model accepts and OrcaSlicer has a profile for) and puts the 0.4 mm entry in machine.json and process.json. See
print_handy/core/orca_motion.py. The start and end G-code, the bed, the layer height and the line widths are not
touched. Run it after an OrcaSlicer bump and review the changed speeds: they change how these printers print.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from build_orca_profile_db import fetch_profiles, pinned_orca  # noqa: E402
from print_handy import printers  # noqa: E402
from print_handy.core import orca_motion, orca_profile_db as db  # noqa: E402

TEMPLATES = ROOT / "print_handy" / "templates" / "orca"
GENERIC_KLIPPER, GENERIC_MARLIN = "Generic Klipper Printer", "Generic Marlin Printer"
_SOVOL = {"sv01": "Sovol SV01", "sv01_pro": "Sovol SV01 Pro", "sv02": "Sovol SV02", "sv05": "Sovol SV05",
          "sv06": "Sovol SV06", "sv06_plus": "Sovol SV06 Plus",
          # OrcaSlicer has no SV03 or SV04 profile: its generic Marlin one is slow enough for any bed slinger.
          "sv03": GENERIC_MARLIN, "sv04": GENERIC_MARLIN}
# Printer model -> the OrcaSlicer printer_model whose profile it moves by.
PRESETS = {
    "klipper.generic": GENERIC_KLIPPER,
    "octoprint.marlin": GENERIC_MARLIN,
    "octoprint.ender3": "Creality Ender-3",
    "octoprint.ender3pro": "Creality Ender-3 Pro",
    "octoprint.ender3v2": "Creality Ender-3 V2",
    "octoprint.ender3v3se": "Creality Ender-3 V3 SE",
    "octoprint.i3megas": "Anycubic i3 Mega S",
    "octoprint.vyper": "Anycubic Vyper",
    "octoprint.chiron": "Anycubic Chiron",
    "octoprint.maxpro2": "Anycubic 4Max Pro 2",
    "octoprint.kobra": "Anycubic Kobra",
    "octoprint.kobraneo": "Anycubic Kobra Neo",
    "octoprint.kobraplus": "Anycubic Kobra Plus",
    "octoprint.kobramax": "Anycubic Kobra Max",
    **{f"sovol.{key}": preset for key, preset in _SOVOL.items()},
    **{f"sovol_marlin.{key}": preset for key, preset in _SOVOL.items()},
    "sovol.sv06_ace": "Sovol SV06 ACE",
    "sovol.sv06_plus_ace": "Sovol SV06 Plus ACE",
    "sovol.sv07": "Sovol SV07",
    "sovol.sv07_plus": "Sovol SV07 Plus",
    "sovol.sv08": "Sovol SV08",
    "sovol.sv08_max": "Sovol SV08 MAX",
    "sovol.zero": "Sovol Zero",
    "sovol.m1d": GENERIC_MARLIN,  # no OrcaSlicer profile either
}
# The generic Marlin preset names no default process.
DEFAULT_PROCESS = {"MyMarlin 0.4 nozzle": "0.20mm Standard @MyMarlin"}
# PLA profile of the presets that name no default filament.
DEFAULT_PLA = {"MyMarlin 0.4 nozzle": "Generic PLA @System", "Sovol SV07 0.4 nozzle": "Generic PLA @Sovol SV07"}
# Float settings some vendor files write with a percent sign. OrcaSlicer reads the number and drops the sign.
FLOATS = frozenset({"initial_layer_speed", "initial_layer_infill_speed", "support_interface_speed"})


def _process_value(key, value):
    text = str(value[0] if isinstance(value, list) else value)
    return text.rstrip("%") if key in FLOATS else text


def _machine_value(key, value):
    """One extruder's value: the first, and the normal and silent pair for the firmware limits."""
    values = [str(v) for v in value] if isinstance(value, list) else [str(value)]
    return values[:2] if key.startswith("machine_m") else values[:1]


def _pla(name, vendor, machine, filaments, flat_filament) -> tuple[str, dict[str, float]]:
    """(OrcaSlicer's default PLA profile for one machine preset, its [material_tuning] keys)."""
    preset = str(db._first(machine.get("default_filament_profile")) or DEFAULT_PLA.get(name) or "")
    owner = next((v for v in (vendor, db.LIBRARY_VENDOR) if preset in filaments.get(v, {})), None)
    values = flat_filament(owner, preset)[0] if owner else {}
    if str(db._first(values.get("filament_type"))) != "PLA":
        raise SystemExit(f"{name}: OrcaSlicer has no PLA profile {preset!r}")
    return preset, {key: float(db._first(values[setting])) for setting, key in orca_motion.PLA_KEYS.items()}


def motion_data(profiles: Path, version: str, revision: str) -> dict[str, dict]:
    """model key -> the content of its motion.json."""
    machines, processes, filaments = (db._read_tree(profiles, kind) for kind in ("machine", "process", "filament"))
    flat_machine, flat_process, flat_filament = map(db._flattener, (machines, processes, filaments))
    presets: dict[tuple[str, str], tuple[str, str, dict]] = {}
    for vendor, own in machines.items():
        for name in sorted(own):
            if not db._instantiable(own[name]):
                continue
            values = flat_machine(vendor, name)[0]
            size = str(db._first(values.get("nozzle_diameter")))
            if name.endswith(f" {size} nozzle"):  # not "0.4 High-Speed nozzle" or "0.4 Hardened Steel nozzle"
                presets[(str(values.get("printer_model")), size)] = (vendor, name, values)
    out = {}
    for model, preset in PRESETS.items():
        nozzles = {}
        for size in (f"{s:g}" for s in printers.MODELS[model].supported_nozzle_sizes):
            found = presets.get((preset, size))
            if found is None:
                continue
            vendor, name, machine = found
            process_name = str(db._first(machine.get("default_print_profile")) or DEFAULT_PROCESS.get(name) or "")
            process = flat_process(vendor, process_name)
            if process is None:
                raise SystemExit(f"{name}: OrcaSlicer has no process profile {process_name!r}")
            pla_name, pla = _pla(name, vendor, machine, filaments, flat_filament)
            nozzles[size] = {
                "machine_preset": name, "process_preset": process_name, "pla_preset": pla_name, "pla": pla,
                "machine": {k: _machine_value(k, v) for k, v in sorted(machine.items())
                            if orca_motion.is_motion_key("machine", k)},
                "process": {k: _process_value(k, v) for k, v in sorted(process[0].items())
                            if orca_motion.is_motion_key("process", k)}}
        if "0.4" not in nozzles:
            raise SystemExit(f"{model}: OrcaSlicer has no 0.4 mm profile for {preset!r}")
        out[model] = {"source": f"OrcaSlicer {version} resources/profiles ({revision})", "nozzles": nozzles}
    return out


def template_files(model: str, data: dict) -> dict[Path, str]:
    """path -> new text of the model's three generated template files."""
    folder = TEMPLATES / printers.MODELS[model].templates
    files = {folder / orca_motion.FILE: json.dumps(data, indent=1) + "\n"}
    for kind in ("machine", "process"):
        path = folder / f"{kind}.json"
        own, values = json.loads(path.read_text(encoding="utf-8")), data["nozzles"]["0.4"][kind]
        # Settings the template has keep their place, so a diff shows only values.
        merged = {k: values.get(k, v) for k, v in own.items() if k in values or not orca_motion.is_motion_key(kind, k)}
        files[path] = json.dumps({**merged, **values}, indent=2) + "\n"
    return files


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--orca-root", type=Path, help="an OrcaSlicer checkout at the pinned revision")
    parser.add_argument("--check", action="store_true", help="write nothing; fail when a template differs")
    args = parser.parse_args(argv)
    version, revision = pinned_orca()
    with tempfile.TemporaryDirectory(prefix="orca-motion-") as tmp:
        profiles = (args.orca_root / "resources" / "profiles" if args.orca_root
                    else fetch_profiles(revision, Path(tmp) / "orca"))
        data = motion_data(profiles, version, revision)
    stale = []
    for model, row in data.items():
        for path, text in template_files(model, row).items():
            if path.is_file() and path.read_text(encoding="utf-8") == text:
                continue
            stale.append(str(path.relative_to(ROOT)))
            if not args.check:
                path.write_text(text, encoding="utf-8")
    if args.check and stale:
        print("Printer motion data differs from OrcaSlicer's: " + ", ".join(stale), file=sys.stderr)
        print("Regenerate: python3 scripts/build_orca_motion.py", file=sys.stderr)
        return 1
    print(f"{len(data)} printers match OrcaSlicer {version}'s motion settings ({len(stale)} files written).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
