"""Tests for preview geometry export reuse and multi-color bench exit code (#2166)."""
from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest

from print_handy.core import model_job as job
from print_handy.core import orca_adapter, slice_route
from print_handy.jobs import common as jobs_common
from scripts.bench import elf_ready_bench
from tests.bound_names import setattr_bound


class _GeometryExported(Exception):
    """Raised by the pre-slice stand-in: the geometry export has run."""


def _members(path: Path) -> dict[str, bytes]:
    """A 3MF's member names and contents.

    Two exports of the same model differ in their zip timestamps whenever they
    fall in different two-second DOS-time slots, so a fresh export is compared
    by what it holds, not byte for byte.
    """
    with zipfile.ZipFile(path) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _painted_3mf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(
            "Metadata/project_settings.config",
            json.dumps({"filament_colour": ["#FF0000", "#000000"], "filament_type": ["PLA", "PLA"]}),
        )
        zf.writestr(
            "Metadata/model_settings.config",
            '<config><object id="1"><metadata key="name" value="Body"/>'
            '<part id="2"><metadata key="name" value="Shell"/><metadata key="extruder" value="1"/></part>'
            '<part id="3"><metadata key="name" value="Eyes"/><metadata key="extruder" value="2"/></part>'
            '</object><plate><metadata key="plater_id" value="1"/>'
            '<model_instance><metadata key="object_id" value="1"/></model_instance></plate></config>',
        )
        zf.writestr(
            "3D/3dmodel.model",
            '<model unit="millimeter"><resources>'
            '<object id="2" type="model"><mesh>'
            '<vertices><vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/>'
            '<vertex x="0" y="10" z="0"/><vertex x="0" y="0" z="10"/></vertices>'
            '<triangles><triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/>'
            '<triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/></triangles>'
            '</mesh></object>'
            '<object id="3" type="model"><mesh>'
            '<vertices><vertex x="12" y="0" z="0"/><vertex x="22" y="0" z="0"/>'
            '<vertex x="12" y="10" z="0"/><vertex x="12" y="0" z="10"/></vertices>'
            '<triangles><triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/>'
            '<triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/></triangles>'
            '</mesh></object>'
            '<object id="1"><components><component objectid="2"/><component objectid="3"/></components></object>'
            '</resources><build><item objectid="1"/></build></model>',
        )
    return path


def _state():
    import copy

    st = copy.deepcopy(job.printer_state.load())
    st["filament_slots"] = {
        "1": {"slot": 1, "spoolman_id": 1, "material": "PLA", "color": "Red",
              "physical_color_verified": True, "hex": "FF0000"},
        "2": {"slot": 2, "spoolman_id": 2, "material": "PLA", "color": "Black",
              "physical_color_verified": True, "hex": "000000"},
    }
    st["spool"].update(spoolman_id=1, material="PLA", density=1.24)
    return st


def _decisions(sha: str, st: dict) -> dict:
    return {
        "source_sha256": sha,
        "schema": "part_slots_v1",
        "mode": "per_part",
        "choices": {
            "part:1:2": {"slot": 1, "color": "Red", "material": "PLA", "spoolman_id": 1},
            "part:1:3": {"slot": 2, "color": "Black", "material": "PLA", "spoolman_id": 2},
        },
    }


def test_slice_model_reuses_exported_geometry_across_preview_variants(tmp_path, monkeypatch):
    intake_dir = tmp_path / "archive" / "job-2166"
    src = _painted_3mf(intake_dir / "source" / "model.3mf")
    (intake_dir / "JOB.json").write_text(json.dumps({"site": "printables"}), encoding="utf-8")
    setattr_bound(monkeypatch, jobs_common, "ARCHIVE", tmp_path / "archive")

    export_calls = 0
    real_export_per_part = slice_route.export_per_part

    def counted_export(*args, **kwargs):
        nonlocal export_calls
        export_calls += 1
        return real_export_per_part(*args, **kwargs)

    monkeypatch.setattr(slice_route, "export_per_part", counted_export)

    # The export and its cache are what is under test. The slice is stopped at the
    # pre-slice guard, the first step after the geometry is exported and cached,
    # so no slicer is needed.
    def stop_after_geometry(*_a, **_k):
        raise _GeometryExported

    monkeypatch.setattr(orca_adapter, "pre_slice", stop_after_geometry)

    st = _state()
    decisions = _decisions(orca_adapter.digest(src), st)

    first_dir = intake_dir / "sliced"
    variant_dir = intake_dir / "variant_supports" / "sliced"
    rescaled_dir = intake_dir / "variant_rescaled" / "sliced"

    with pytest.raises(_GeometryExported):
        orca_adapter.slice_model(src, first_dir, st, color_decisions=decisions, supports=False)
    assert export_calls == 1
    first_geom = (first_dir / "geometry.3mf").read_bytes()
    assert (intake_dir / ".geometry_cache").is_dir()

    # Supports preview reuses the exact exported geometry.3mf without re-exporting.
    with pytest.raises(_GeometryExported):
        orca_adapter.slice_model(src, variant_dir, st, color_decisions=decisions, supports=True)
    assert export_calls == 1
    assert (variant_dir / "geometry.3mf").read_bytes() == first_geom
    # Each slice keeps a private working file: the slice rewrites it in place, so it
    # shares no inode with the cache entry or with the other variant's file.
    inodes = {path.stat().st_ino for path in (
        first_dir / "geometry.3mf", variant_dir / "geometry.3mf",
        *(intake_dir / ".geometry_cache").rglob("*.3mf"))}
    assert len(inodes) == 3

    # Changing an export input (scale) misses the cache and re-exports cleanly.
    with pytest.raises(_GeometryExported):
        orca_adapter.slice_model(src, rescaled_dir, st, color_decisions=decisions, scale=0.8, supports=True)
    assert export_calls == 2

    # A cached file that no longer matches its recorded digest is never served.
    for cached in (intake_dir / ".geometry_cache").rglob("*.3mf"):
        cached.write_bytes(b"damaged")
    damaged_dir = intake_dir / "variant_damaged" / "sliced"
    with pytest.raises(_GeometryExported):
        orca_adapter.slice_model(src, damaged_dir, st, color_decisions=decisions, supports=True)
    assert export_calls == 3
    assert _members(damaged_dir / "geometry.3mf") == _members(first_dir / "geometry.3mf")


def test_elf_ready_bench_exits_zero_for_multicolor_without_copies_question(tmp_path, monkeypatch):
    out_path = tmp_path / "report.json"

    def fake_run_bench(source, job_record, copies, workdir, timeout_s=1500, think_s=0.0):
        return {
            "reached_ready": True,
            "copies_to_ready_s": None,
            "link_to_ready_s": 12.3,
            "error": None,
            "questions": [
                {"t": 1.0, "question": "Colors for these parts: Shell: Red PLA. Use these colors?"},
                {"t": 12.3, "question": "Ready to slice · Final print colors"},
            ],
        }

    monkeypatch.setattr(elf_ready_bench, "run_bench", fake_run_bench)
    # main() turns the whole process offline (socket.getaddrinfo, connect) and never
    # undoes it: in a pytest worker that broke every later loopback test in the shard.
    # Restore the socket hooks when this test ends; the exit code is what is tested here.
    import socket
    monkeypatch.setattr(socket.socket, "connect", socket.socket.connect)
    monkeypatch.setattr(socket.socket, "connect_ex", socket.socket.connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", socket.getaddrinfo)
    monkeypatch.setattr(
        sys,
        "argv",
        ["elf_ready_bench.py", "--source", "a.3mf", "--job-record", "JOB.json", "--out", str(out_path)],
    )
    assert elf_ready_bench.main() == 0

    # A run that did ask for copies but failed to record copies_to_ready_s still fails.
    def fake_missing_copies(source, job_record, copies, workdir, timeout_s=1500, think_s=0.0):
        return {
            "reached_ready": True,
            "copies_to_ready_s": None,
            "link_to_ready_s": 12.3,
            "error": None,
            "questions": [
                {"t": 1.0, "question": "How many copies? This plate fits up to 4."},
                {"t": 12.3, "question": "Ready to slice · Final print colors"},
            ],
        }

    monkeypatch.setattr(elf_ready_bench, "run_bench", fake_missing_copies)
    assert elf_ready_bench.main() == 1
