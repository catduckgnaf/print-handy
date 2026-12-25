"""Real OrcaSlicer test for #2332: measure support room only when 0/5/15 mm differ.

Runs in the CI slicer job with PRINT_HANDY_REAL_SLICER=1. Works inside the
checkout (settings.ROOT / ".slicer-work") because Flatpak Orca uses a private /tmp.
"""
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

import pytest

from print_handy import printers, settings
from print_handy.core import design_options, orca_adapter
from print_handy.core.geometry_layout import write_binary_stl

from tests.core.test_assembly_adversarial_2230 import box

REAL = os.environ.get("PRINT_HANDY_REAL_SLICER") == "1"
pytestmark = pytest.mark.skipif(
    not REAL, reason="set PRINT_HANDY_REAL_SLICER=1 to slice with the real Orca CLI"
)

WORK = settings.ROOT / ".slicer-work"
STATE = Path(__file__).resolve().parents[1] / "pipeline" / "fixtures" / "printer_hardware.json"


def _shifted_box(w, d, h, ox=0.0, oy=0.0, oz=0.0):
    tris = box(w, d, h)
    return [[[x + ox, y + oy, z + oz] for x, y, z in tri] for tri in tris]


def _overhanging_t_bracket(path):
    """A 92 x 150 x 20 mm T-bracket whose wide crossbar needs real tree supports."""
    stem = _shifted_box(20.0, 150.0, 15.0, ox=36.0, oy=0.0, oz=0.0)
    top = _shifted_box(92.0, 150.0, 5.5, ox=0.0, oy=0.0, oz=14.5)
    return write_binary_stl(stem + top, path)


def _review_ok(paths, record):
    return {"blocked": False, "failures": [], "warnings": [], "lines": [],
            "paths": paths, "record": record}


def test_real_orca_measures_only_slicer_supported_parts_and_is_deterministic():
    WORK.mkdir(exist_ok=True)
    adapter = printers.get("flashforge.ad5x")
    cfg = {
        "printer": {"model": "flashforge.ad5x", "bed_mm": [220, 220], "max_print_height_mm": 220},
        "orca": {"templates": adapter.templates_dir()},
        "layout": {"merge_spacing_mm": 10.0, "merge_edge_margin_mm": 8.0},
        "prime_tower": {"size_mm": 45.0, "part_clearance_mm": 8.0},
    }
    state = json.loads(STATE.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory(dir=WORK) as work_str:
        folder = Path(work_str)
        bracket = _overhanging_t_bracket(folder / "t-bracket.stl")
        brace = write_binary_stl(box(92.0, 150.0, 15.0), folder / "plain-brace.stl")
        paths = [bracket, brace]
        record = {
            "session_id": "s-real-2332",
            "turn": 1,
            "title": "real support room test",
            "parts": [
                {"index": 1, "part": "t bracket", "file": bracket.name, "role": "structural",
                 "assembly_transform": {"translate_mm": [0.0, 0.0, 0.0]}},
                {"index": 2, "part": "plain brace", "file": brace.name, "role": "structural",
                 "assembly_transform": {"translate_mm": [100.0, 0.0, 0.0]}},
            ],
            "design_options": {
                "options": [{"number": 1, "parts": [1, 2], "joints": 1, "hardware": None}],
                "use": None,
                "print": {
                    1: {"supports": "slicer"},
                    2: {"supports": "none"},
                },
                "keep_clear": [],
                "requires": [],
            },
        }

        called = []
        real_measure = orca_adapter.measure_support_footprint

        def spy_measure(part_path, **kwargs):
            called.append(Path(part_path).name)
            return real_measure(part_path, **kwargs)

        with mock.patch.object(orca_adapter, "measure_support_footprint", side_effect=spy_measure):
            first = design_options.minimize(paths, record, cfg=cfg, review=_review_ok, state=state)
            second = design_options.minimize(paths, record, cfg=cfg, review=_review_ok, state=state)

        assert called == ["t-bracket.stl", "t-bracket.stl"]
        fp = first["plan"]["footprints"]
        assert fp["supports"] == "measured"
        assert fp["sliced"] is True
        assert fp["filament_source"] == "loaded"
        assert fp["prime_tower"] == "assumed"
        assert first["plan"]["provisional"] is True
        assert first["plan"] == second["plan"]
        assert first["lines"] == second["lines"]
        text = "\n".join(first["lines"])
        assert "Support and brim room was measured by slicing t bracket alone using loaded" in text
