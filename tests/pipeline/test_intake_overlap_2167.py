"""Tests for overlapped intake inspection, single check_source, and prefetch cancel (#2167)."""
from __future__ import annotations

import asyncio
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.core import (
    intake_resources,
    orca_adapter,
    owned_worker,
    prepared_intake,
    prompts,
    source_colors,
    support_clearance,
)
from print_handy.intake import worker as intake_worker
from print_handy.jobs import audit as jobs_audit
from print_handy.jobs import common as jobs_common
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from print_handy.runtime import _config as runtime_config
from tests.bound_names import setattr_bound


def _tiny_3mf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(
            "3D/3dmodel.model",
            '<model unit="millimeter"><resources><object id="1" type="model"><mesh>'
            '<vertices><vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/>'
            '<vertex x="0" y="10" z="0"/><vertex x="0" y="0" z="10"/></vertices>'
            '<triangles><triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/>'
            '<triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/></triangles>'
            '</mesh></object></resources><build><item objectid="1"/></build></model>',
        )
    return path


def _tiny_stl(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "solid cube\n"
        "facet normal 0 0 1\n outer loop\n"
        "  vertex 0 0 0\n  vertex 10 0 0\n  vertex 0 10 0\n"
        " endloop\nendfacet\n"
        "endsolid cube\n",
        encoding="utf-8",
    )
    return path


def _printer_state():
    # The shape printer_state.load() returns: loaded filament is keyed by slot.
    return {
        "nozzle": {"diameter_mm": 0.6, "type": "brass"},
        "z_offset_mm": 0.0,
        "temps_c": {"nozzle": 220, "bed": 60},
        "spool": {"material": "PLA", "spoolman_id": 10, "name": "white"},
        "filament_slots": {
            "1": {"color": "white", "material": "PLA", "spoolman_id": 10},
            "3": {"color": "black", "material": "PLA", "spoolman_id": 12},
        },
    }


def _event(msg_id="m-2167"):
    return S(
        source=S(platform=S(value="discord"), chat_id="c1", thread_id=None, user_id="u1"),
        message_id=msg_id,
        text="https://www.printables.com/model/1-overlap-test",
        metadata={},
    )


class _CancelAdapter:
    def __init__(self, on_question=None):
        self.questions = []
        self.sent = []
        self._on_question = on_question

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return S(success=True)

    async def send_clarify(self, **kw):
        self.questions.append(kw)
        if self._on_question is not None:
            self._on_question(kw)
        import tools.clarify_gateway as cm
        cm.resolve_gateway_clarify(kw["clarify_id"], _cancel_answer(kw))
        return S(success=True)


def _cancel_answer(kw):
    """The question's own Cancel button; a Stop status prompt is left unpressed."""
    for choice in kw.get("choices") or []:
        if str(choice).startswith("Cancel"):
            return choice
    return prompts.CANCELLED


@pytest.mark.parametrize("ext,builder", [(".3mf", _tiny_3mf), (".stl", _tiny_stl)])
def test_intake_runs_check_source_once_per_unchanged_source(tmp_path, monkeypatch, ext, builder):
    src = builder(tmp_path / f"fixture{ext}")
    check_calls = []
    real_check = intake_resources.check_source

    def counted_check(path):
        check_calls.append(Path(path).name)
        return real_check(path)

    setattr_bound(monkeypatch, jobs_common, "ARCHIVE", tmp_path / "archive")
    monkeypatch.setattr(runtime_config, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(intake_resources, "check_source", counted_check)
    # The intake runs the real audit in a child process, where this counter
    # cannot see it. A same-signature wrapper is not the offloaded callable,
    # so the real audit runs in a thread of this process and is counted.
    real_audit = jobs_audit.audit

    def in_process_audit(path, printer_model=None, checked_sha256=None):
        audits.append(checked_sha256)
        return real_audit(path, printer_model=printer_model, checked_sha256=checked_sha256)

    audits = []
    setattr_bound(monkeypatch, jobs_audit, "audit", in_process_audit)
    monkeypatch.setattr(jobs_audit, "mesh_audit", lambda path, printer_model=None: {"triangles": 4})
    monkeypatch.setattr(jobs_audit, "model_info_output", lambda path: "size_x = 10\nsize_y = 10\nsize_z = 10\n")
    monkeypatch.setattr(jobs_sources, "inventory_for_url", lambda url: {
        "site": "printables", "slug": "single-check", "title": "Single Check",
        "sources": [{"id": 1, "name": src.name, "kind": "models"}],
    })

    def download(job, chosen, dest):
        target = Path(dest)
        target.mkdir(parents=True, exist_ok=True)
        out = target / src.name
        out.write_bytes(src.read_bytes())
        return str(out)

    monkeypatch.setattr(jobs_sources, "download_for_site", download)
    monkeypatch.setattr(support_clearance, "safe_analyze", lambda path, **kw: {"ok": True})
    monkeypatch.setattr(orca_adapter, "orca_plate_capacity", lambda path, st, **kw: 1)

    adapter = _CancelAdapter()
    asyncio.run(prepared_intake.prepare_link(
        _event(f"single-{ext}"), adapter, _printer_state(), tmp_path / "receipts", timeout=5
    ))
    # The intake reached its first question: the audit and its color inventory ran.
    assert adapter.questions, "the intake ended before its first question"
    assert len(audits) == 1 and audits[0], "the intake's audit did not get the checked SHA-256"
    assert len(check_calls) == 1

    # Mismatched checked_sha256 still forces check_source to run again.
    real_audit(src, checked_sha256="0" * 64)
    assert len(check_calls) == 2
    source_colors.inventory(src, checked_sha256="0" * 64)
    assert len(check_calls) == 3


def test_audit_and_clearance_overlap_and_first_question_does_not_wait_for_slow_clearance(tmp_path, monkeypatch):
    src = _tiny_3mf(tmp_path / "fixture.3mf")
    setattr_bound(monkeypatch, jobs_common, "ARCHIVE", tmp_path / "archive")
    monkeypatch.setattr(runtime_config, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(jobs_sources, "inventory_for_url", lambda url: {
        "site": "printables", "slug": "overlap", "title": "Overlap",
        "sources": [{"id": 1, "name": "fixture.3mf", "kind": "3mfs"}],
    })

    def download(job, chosen, dest):
        target = Path(dest)
        target.mkdir(parents=True, exist_ok=True)
        out = target / "fixture.3mf"
        out.write_bytes(src.read_bytes())
        return str(out)

    monkeypatch.setattr(jobs_sources, "download_for_site", download)
    monkeypatch.setattr(orca_adapter, "orca_plate_capacity", lambda path, st, **kw: 1)

    # First verify audit and safe_analyze run concurrently via a 2-party barrier.
    overlap_barrier = threading.Barrier(2, timeout=3.0)

    def barrier_audit(path, printer_model=None, checked_sha256=None):
        overlap_barrier.wait()
        return {"plates": 1, "color_manifest": source_colors.inventory(path, checked_sha256=checked_sha256)}

    def barrier_clearance(path, **kw):
        overlap_barrier.wait()
        return {"ok": True}

    setattr_bound(monkeypatch, jobs_audit, "audit", barrier_audit)
    monkeypatch.setattr(support_clearance, "safe_analyze", barrier_clearance)

    asyncio.run(prepared_intake.prepare_link(
        _event("overlap"), _CancelAdapter(), _printer_state(), tmp_path / "receipts-a", timeout=5
    ))

    # Next verify a slow clearance never delays the first question, and still lands before slice_job.
    # A fresh inspection cache: the first intake stored its clearance report for this exact source.
    monkeypatch.setattr(runtime_config, "cache_dir", lambda: tmp_path / "cache-b")
    release_clearance = threading.Event()
    clearance_done_before_question = []
    clearance_at_slice = []

    def fast_audit(path, printer_model=None, checked_sha256=None):
        return {"plates": 1, "color_manifest": source_colors.inventory(path, checked_sha256=checked_sha256)}

    def slow_clearance(path, **kw):
        assert release_clearance.wait(timeout=5.0)
        return {"ok": True, "findings": []}

    def fake_slice(job_path, **kw):
        import json
        data = json.loads(Path(job_path).read_text(encoding="utf-8"))
        clearance_at_slice.append(data.get("support_clearance"))
        gcode = Path(job_path).parent / "sliced" / "plate_1.gcode"
        gcode.parent.mkdir(parents=True, exist_ok=True)
        gcode.write_text("G1 X1\n", encoding="utf-8")
        return [str(gcode)]

    setattr_bound(monkeypatch, jobs_audit, "audit", fast_audit)
    monkeypatch.setattr(support_clearance, "safe_analyze", slow_clearance)
    setattr_bound(monkeypatch, jobs_slice, "slice_job", fake_slice)

    class _ProceedThenCancel:
        def __init__(self):
            self.questions = []

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, **kw):
            self.questions.append(kw)
            choices = list(kw["choices"])
            if choices == [prepared_intake.STOP_LABEL]:
                # A status prompt: never press Stop, the step retires it itself.
                return S(success=True)
            if len([q for q in self.questions if list(q["choices"]) != [prepared_intake.STOP_LABEL]]) == 1:
                clearance_done_before_question.append(release_clearance.is_set())
                release_clearance.set()
                choice = choices[0]
            else:
                cancel = [c for c in choices if c.startswith("Cancel")]
                if cancel:
                    # The confirm question goes up while the early slice runs; let it read the job first.
                    for _ in range(300):
                        if clearance_at_slice:
                            break
                        await asyncio.sleep(0.01)
                choice = cancel[0] if cancel else choices[0]
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw["clarify_id"], choice)
            return S(success=True)

    asyncio.run(prepared_intake.prepare_link(
        _event("nonblocking"), _ProceedThenCancel(), _printer_state(), tmp_path / "receipts-b", timeout=5
    ))
    assert clearance_done_before_question == [False]
    assert clearance_at_slice == [{"ok": True, "findings": []}]


def test_abandoned_intake_cancels_fit_probe_and_frees_slicer_lane(tmp_path, monkeypatch):
    src = _tiny_3mf(tmp_path / "fixture.3mf")
    setattr_bound(monkeypatch, jobs_common, "ARCHIVE", tmp_path / "archive")
    monkeypatch.setattr(runtime_config, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(jobs_sources, "inventory_for_url", lambda url: {
        "site": "printables", "slug": "cancel-fit", "title": "Cancel Fit",
        "sources": [{"id": 1, "name": "fixture.3mf", "kind": "3mfs"}],
    })

    def download(job, chosen, dest):
        target = Path(dest)
        target.mkdir(parents=True, exist_ok=True)
        out = target / "fixture.3mf"
        out.write_bytes(src.read_bytes())
        return str(out)

    monkeypatch.setattr(jobs_sources, "download_for_site", download)
    setattr_bound(monkeypatch, jobs_audit, "audit", lambda path, **kw: {
        "plates": 1, "color_manifest": source_colors.inventory(path, checked_sha256=kw.get("checked_sha256"))
    })
    monkeypatch.setattr(support_clearance, "safe_analyze", lambda path, **kw: {"ok": True})

    slicer_lane = owned_worker.Lane("slicing", slots=1, waiting=4)
    monkeypatch.setattr(owned_worker, "SLICER", slicer_lane)

    fit_started = asyncio.Event()
    fit_cancelled = asyncio.Event()
    real_heavy = intake_worker._heavy

    async def tracked_heavy(func, *args, **kwargs):
        if func is orca_adapter.orca_plate_capacity:
            async with slicer_lane.slot():
                fit_started.set()
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    fit_cancelled.set()
                    raise
                return 1
        return await real_heavy(func, *args, **kwargs)

    setattr_bound(monkeypatch, intake_worker, "_heavy", tracked_heavy)

    class _WaitFitThenCancel:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, **kw):
            await asyncio.wait_for(fit_started.wait(), timeout=3.0)
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw["clarify_id"], _cancel_answer(kw))
            return S(success=True)

    async def run_test():
        out = await prepared_intake.prepare_link(
            _event("cancel-fit"), _WaitFitThenCancel(), _printer_state(), tmp_path / "receipts", timeout=5
        )
        assert out["action"] == "skip"
        assert fit_cancelled.is_set()
        async with asyncio.timeout(1.0):
            async with slicer_lane.slot():
                pass

    asyncio.run(run_test())
