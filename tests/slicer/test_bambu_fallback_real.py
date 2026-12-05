"""Phase 5 real-slicer test: supported Orca conflict falls back to real Bambu Studio (#1947).

Skipped unless PRINT_HANDY_REAL_SLICER=1 and PRINT_HANDY_REAL_BAMBU=1; CI's
``Slicer test (bambu)`` job executes this module against the pinned Flathub
Bambu Studio Flatpak.
"""
import json
import os
import stat
from pathlib import Path

import pytest

from print_handy.core import orca_adapter
from print_handy.core.slice_failure import SliceFailure
from print_handy.printers.prusa import profiles as prusa_profiles

from .test_bambu_real_a1 import a1, bambu_flow, work  # noqa: F401
from .test_orca_real import write_cube
from .test_orca_real_bambu_a1 import adapter_for, installed_resources, toolpath_bounds

REAL = os.environ.get("PRINT_HANDY_REAL_SLICER") == "1"
REAL_BAMBU = os.environ.get("PRINT_HANDY_REAL_BAMBU") == "1"
pytestmark = pytest.mark.skipif(
    not (REAL and REAL_BAMBU),
    reason="set PRINT_HANDY_REAL_SLICER=1 and PRINT_HANDY_REAL_BAMBU=1 "
           "to test real Bambu Studio fallback",
)


def _write_orca_conflict_wrapper(path):
    path.write_text("#!/bin/sh\necho 'G-code conflicts detected'\nexit 1\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def test_supported_orca_conflict_fallback_slices_verified_artifact_with_real_bambu(work, a1):  # noqa: F811
    """Supported Bambu Lab A1 falls back from an Orca conflict to real Bambu Studio and verifies."""
    conflict_cmd = _write_orca_conflict_wrapper(work / "orca_conflict.sh")
    result = bambu_flow(
        work,
        write_cube(work / "cube.stl", 20),
        PRINT_HANDY__PRINTER__SLICER="orca",
        PRINT_HANDY_ORCA_CMD=str(conflict_cmd),
    )
    assert "error" not in result, result
    assert result["printer_model"] == "bambulab.a1"
    assert result["gcode_verified"] is True
    assert result["packages"]
    assert result["print_now"].startswith("REFUSED: Bambu Lab A1")

    job_path = next((work / "flow").rglob("JOB.json"))
    job = json.loads(job_path.read_text(encoding="utf-8"))
    provenance = job["provenance"]
    assert provenance["slicer"] == "Bambu Studio"
    assert provenance["fallback"]["from"] == "OrcaSlicer"
    assert "G-code conflict" in provenance["fallback"]["reason"]

    text = Path(result["sliced"]).read_text(errors="replace")
    lines = text.splitlines()
    assert lines[0] == "; HEADER_BLOCK_START"
    assert lines[1].startswith("; BambuStudio ")
    assert a1.gcode_problems(text) == []
    bounds = toolpath_bounds(text)
    assert 0 <= bounds["X"][0] and bounds["X"][1] <= 256
    assert 0 <= bounds["Y"][0] and bounds["Y"][1] <= 256
    assert 0 < bounds["Z"][0] and bounds["Z"][1] <= 20.5


def test_ineligible_prusa_target_never_spawns_real_bambu_on_conflict(work, monkeypatch):  # noqa: F811
    """Ineligible Prusa MK4S (fallback_slicer=None) never spawns Bambu Studio on Orca conflict."""
    conflict_cmd = _write_orca_conflict_wrapper(work / "orca_conflict.sh")
    bambu_marker = work / "bambu_spawned.marker"
    bambu_spy = work / "bambu_spy.sh"
    bambu_spy.write_text(f'#!/bin/sh\ntouch "{bambu_marker}"\nexit 1\n', encoding="utf-8")
    bambu_spy.chmod(bambu_spy.stat().st_mode | stat.S_IEXEC)

    monkeypatch.setattr(orca_adapter, "ORCA_COMMAND", [str(conflict_cmd)])
    monkeypatch.setattr(orca_adapter, "BAMBU_COMMAND", [str(bambu_spy)])

    prusa = adapter_for("prusa.mk4s", work / "prusa-hermes")
    prusa_profiles.install(prusa, installed_resources())
    st = {
        "nozzle": {"diameter_mm": 0.4, "type": "brass"},
        "z_offset_mm": 0.0,
        "temps_c": {"nozzle": 220, "bed": 60},
        "spool": {"material": "PLA", "name": "white"},
        "filament_slots": {"1": {"color": "white", "material": "PLA", "spoolman_id": 10}},
    }
    with pytest.raises(SliceFailure) as caught:
        orca_adapter.slice_model(
            write_cube(work / "cube.stl", 20),
            work / "prusa_out",
            st,
            adapter=prusa,
        )
    assert caught.value.kind == "conflict"
    assert "not eligible" in str(caught.value)
    assert not bambu_marker.exists()
