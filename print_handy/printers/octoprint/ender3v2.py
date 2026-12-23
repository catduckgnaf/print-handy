"""Creality Ender-3 V2 (Marlin) through OctoPrint: the octoprint.marlin preset with Ender-3 V2 facts.

Sourced values: OrcaSlicer v2.5.0-alpha (commit 3880f2c58ec392ed2bd5938ab31c9c7c496c0eb2),
Creality vendor profiles 02.03.02.87 — Marlin flavour, printable area 220 x 220 mm,
printable height 250 mm, 0.4 mm nozzle (the only nozzle size upstream ships a machine
profile for). Templates are Print Handy's own Marlin template set with those facts
substituted and the
speeds, accelerations and retraction of OrcaSlicer's profile for it (see the folder's motion.json and
docs/OCTOPRINT-MARLIN.md).
"""
from ..base import PrinterModel
from . import VENDOR
from .adapter import OctoPrintAdapter

MODEL = PrinterModel(
    key="octoprint.ender3v2",
    label="Creality Ender-3 V2 (OctoPrint)",
    adapter=OctoPrintAdapter,
    templates="octoprint_ender3v2",
    baseline="protected-settings-baseline.octoprint.ender3v2.json",
    supported_nozzle_sizes=(0.4,),
    vendor=VENDOR,
    settings={"printer": {
        "name": "Creality Ender-3 V2 (OctoPrint)", "bed_mm": [220.0, 220.0], "max_print_height_mm": 250.0,
        "nozzle_diameter_mm": 0.4, "filament_slots": 1,
    }},
)
