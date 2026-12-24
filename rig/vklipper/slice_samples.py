#!/usr/bin/env python3
"""Slice small boxes with Print Handy's own slicing code, for the virtual printers.

    python rig/vklipper/slice_samples.py <output dir> [sample ...]

Run from the repository root with OrcaSlicer available, as for tests/slicer. A sample is a printer
model, with the toolheads or slots of a colored job after a colon. Without any, slices SAMPLES. The output
directory must be inside the checkout: a flatpak OrcaSlicer has a /tmp of its own. Exits 1 if a slice fails.
"""
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from print_handy import printers, settings  # noqa: E402
from print_handy.core import orca_adapter, source_colors, spoolman_client  # noqa: E402
from print_handy.jobs import filament  # noqa: E402
from tests.corpus import make_models  # noqa: E402

SAMPLES = ("snapmaker.u1:2", "snapmaker.u1:1,2,3,4", "flashforge.ad5x", "flashforge.ad5x:1,3")
COLORS = {1: ("white", "FFFFFF"), 2: ("pink", "FF00FF"), 3: ("black", "000000"), 4: ("green", "067749")}
SLOTS = {str(n): {"spoolman_id": n, "color": name, "material": "PLA", "hex": code, "physical_color_verified": True}
         for n, (name, code) in COLORS.items()}
STATE = {"bed_mm": [220, 220], "max_print_height_mm": 220, "moonraker_url": "http://printer.invalid",
         "nozzle": {"diameter_mm": 0.4, "type": "stock"}, "z_offset_mm": 0.0, "temps_c": {"nozzle": 210, "bed": 60},
         "spool": {"spoolman_id": None, "name": "white", "material": "PLA", "density": 1.24, "diameter_mm": 1.75,
                   "color_code": "FFFFFF"}, "filament_slots": SLOTS}


def box_stl(path, size=20.0, height=2.0):
    corners = [(x, y, z) for x in (0, size) for y in (0, size) for z in (0, height)]
    faces = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
             (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]
    lines = ["solid box"]
    for face in faces:
        lines += ["facet normal 0 0 0", "outer loop"]
        lines += ["vertex {:g} {:g} {:g}".format(*corners[i]) for i in face] + ["endloop", "endfacet"]
    path.write_text("\n".join([*lines, "endsolid box"]) + "\n")
    return path


def colored(path, adapter, heads):
    """One box per toolhead or slot, and the decisions that print box i with heads[i]."""
    make_models.write_3mf(
        path, [(f"Part {i + 1}", i + 1, make_models.box(15, 15, 2.0), (20 + 40 * i, 30)) for i in range(len(heads))],
        [("Plate 1", list(range(len(heads))))], [("#" + SLOTS[str(head)]["hex"], "PLA") for head in heads])
    manifest = source_colors.inventory(path)
    picks = {head: filament.resolve_filament_selection(STATE, dict(SLOTS[str(head)], slot=head), adapter=adapter)
             for head in heads}
    decisions = {"schema": "part_slots_v1", "source_sha256": manifest["source_sha256"]}
    if len(heads) == 1:
        return {**decisions, "mode": "single_color", "selection": picks[heads[0]]}
    return {**decisions, "mode": "per_part", "choices": {
        row["key"]: picks[heads[row["source_extruder"] - 1]] for row in source_colors.canonical_prompts(manifest)}}


def slice_sample(sample, out):
    key, _, heads = sample.partition(":")
    adapter = printers.get(key, settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": key}))
    target = out / (sample.replace(":", "-").replace(",", "") + ".gcode")
    with tempfile.TemporaryDirectory(dir=out) as work:
        if heads:
            source = Path(work) / "parts.3mf"
            extra = {"color_decisions": colored(source, adapter, [int(head) for head in heads.split(",")])}
        else:
            source, extra = box_stl(Path(work) / "box.stl"), {}
        gcode, _provenance, _configs = orca_adapter.slice_model(source, Path(work) / "slice", STATE, adapter=adapter, **extra)
        target.write_bytes(Path(gcode).read_bytes())
    return target


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    out = Path(sys.argv[1]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    spoolman_client.get_spool = lambda *_args, **_kwargs: None  # offline
    failed = 0
    for sample in sys.argv[2:] or SAMPLES:
        try:
            print("SLICED", slice_sample(sample, out).name, flush=True)
        except Exception:
            traceback.print_exc()
            print("SLICE FAILED", sample, flush=True)
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
