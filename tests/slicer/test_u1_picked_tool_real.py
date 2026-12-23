"""#2230 P08/P12 with the real Orca CLI: an STL sliced for U1 toolhead 3 prints with T2 and nothing else.

An STL has no tool assignment of its own; the offline tests (tests/pipeline/test_u1_per_tool_path_2230.py) use a
stand-in that reads the extruder from the file it is handed. Here the pinned Orca reads the same file, and the
G-code goes through every slice guard. Skipped unless PRINT_HANDY_REAL_SLICER=1 (CI's Slicer test jobs).
"""
import os
import re
import tempfile
from pathlib import Path

import pytest

from print_handy import printers, settings
from print_handy.core import orca_adapter, spoolman_client
from print_handy.gcode.verify import _gcode_tools, verify_gcode_offline
from tests.pipeline.test_u1_per_tool_path_2230 import STL, one_color, pick, u1_state

REAL = os.environ.get("PRINT_HANDY_REAL_SLICER") == "1"
WORK = settings.ROOT / ".slicer-work"
pytestmark = pytest.mark.skipif(not REAL, reason="set PRINT_HANDY_REAL_SLICER=1 to slice with the real Orca CLI")


@pytest.mark.parametrize("slot", [1, 3])
def test_real_orca_prints_an_stl_with_the_picked_u1_toolhead(monkeypatch, slot):
    monkeypatch.setattr(spoolman_client, "get_spool", lambda *a, **k: None)
    adapter = printers.get("snapmaker.u1", settings.load(
        local=False, environ={"PRINT_HANDY__PRINTER__MODEL": "snapmaker.u1"}))
    state = u1_state()  # four toolheads loaded, no active spool
    WORK.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        out, provenance, _configs = orca_adapter.slice_model(
            STL, Path(tmp) / "slice", state, adapter=adapter, color_decisions=one_color(STL, pick(state, slot)))
        text = Path(out).read_text(errors="replace")
        assert _gcode_tools(text) == {slot - 1}
        assert provenance["tool_mapping"] == {str(slot - 1): slot}
        # Filament is used by that head alone, in Orca's own per-filament total.
        used = [float(v) for v in re.search(r"^; filament used \[mm\] = (.+)$", text, re.M).group(1).split(",")]
        assert len(used) == 1 or [n for n, length in enumerate(used) if length > 0] == [slot - 1]
        checked = verify_gcode_offline(out, state, adapter)
        assert checked["offline"] is True
        # The 24 x 18 x 8 mm part stands in the middle of the 270 mm bed, at its own height.
        (part,) = provenance["geometry"]["parts"]
        assert [round((low + high) / 2, 1) for low, high in part["bounds_mm"][:2]] == [135.0, 135.0]
