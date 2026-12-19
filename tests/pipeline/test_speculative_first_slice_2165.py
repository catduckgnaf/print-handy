"""Tests for speculative first-slice during color/copies questions and parallel posed clearance (#2165)."""
# ruff: noqa: ASYNC240
from __future__ import annotations

import asyncio
import json
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.core import (
    background_slice,
    heavy_worker,
    orca_adapter,
    owned_worker,
    preview_parallel,
    prepared_intake,
    prompts,
    source_colors,
    support_clearance,
)
from print_handy.intake import slot_verify
from print_handy.intake import worker as intake_worker
from print_handy.jobs import audit as jobs_audit
from print_handy.jobs import common as jobs_common
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from print_handy.runtime import _config as runtime_config
from tests.bound_names import setattr_bound


def _two_part_3mf(path: Path) -> Path:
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


def _one_part_3mf(path: Path) -> Path:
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


def _two_slot_state():
    return {
        "printer_model": "flashforge_ad5x",
        "bed_mm": [220, 220],
        "max_print_height_mm": 220,
        "filament_slots": {
            "1": {"slot": 1, "color": "Red", "material": "PLA", "spoolman_id": 1},
            "2": {"slot": 2, "color": "Black", "material": "PLA", "spoolman_id": 2},
        },
        "slots": [
            {"slot": 1, "color": "Red", "material": "PLA", "spoolman_id": 1},
            {"slot": 2, "color": "Black", "material": "PLA", "spoolman_id": 2},
        ],
    }


def _one_slot_state():
    return {
        "printer_model": "flashforge_ad5x",
        "bed_mm": [220, 220],
        "max_print_height_mm": 220,
        "filament_slots": {
            "1": {"slot": 1, "color": "Black", "material": "PLA", "spoolman_id": 1},
        },
        "slots": [
            {"slot": 1, "color": "Black", "material": "PLA", "spoolman_id": 1},
        ],
    }


def _setup_intake(tmp_path, monkeypatch, src: Path):
    archive = tmp_path / "archive"
    receipts = tmp_path / "receipts"
    setattr_bound(monkeypatch, jobs_common, "ARCHIVE", archive)
    monkeypatch.setattr(runtime_config, "cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(
        jobs_sources,
        "inventory_for_url",
        lambda url: {
            "site": "printables",
            "slug": "spec-test",
            "title": "Spec Test",
            "sources": [{"id": 1, "name": src.name, "kind": "3mfs"}],
        },
    )

    def download(job, chosen, dest):
        target = Path(dest)
        target.mkdir(parents=True, exist_ok=True)
        out = target / src.name
        out.write_bytes(src.read_bytes())
        return str(out)

    monkeypatch.setattr(jobs_sources, "download_for_site", download)
    setattr_bound(
        monkeypatch,
        jobs_audit,
        "audit",
        lambda path, **kw: {"plates": 1, "color_manifest": source_colors.inventory(path)},
    )
    monkeypatch.setattr(support_clearance, "safe_analyze", lambda path, **kw: {"ok": True, "findings": []})
    return archive, receipts


def _color_plan_question(question: str) -> bool:
    """The color plan offer: a fresh proposal, or the plan remembered for this file."""
    return question.startswith(("Colors for these parts:", "Same colors as last time for this file?"))


def _event(msg_id: str):
    return S(
        source=S(platform=S(value="discord"), chat_id="c1", thread_id=None, user_id="u1"),
        message_id=msg_id,
        text="https://www.printables.com/model/1-spec-test",
        metadata={},
    )


def test_speculative_color_plan_slice_adopted_on_accept_and_isolated_before_adopt(tmp_path, monkeypatch):
    src = _two_part_3mf(tmp_path / "fixture.3mf")
    archive, receipts = _setup_intake(tmp_path, monkeypatch, src)
    fit_probe_started = threading.Event()
    fit_probe_release = threading.Event()

    def blocked_fit_probe(path, st, **kw):
        fit_probe_started.set()
        assert fit_probe_release.wait(timeout=8.0)
        return 1

    monkeypatch.setattr(orca_adapter, "orca_plate_capacity", blocked_fit_probe)

    slice_calls = []
    spec_started = threading.Event()
    spec_finish = threading.Event()

    def fake_slice(job_path, recipe_sha256=None, **kw):
        jp = Path(job_path)
        slice_calls.append(str(jp))
        if jp.parent.name == "speculative_first":
            spec_started.set()
            assert spec_finish.wait(timeout=5.0)
        gcode = jp.parent / "sliced" / "plate_1.gcode"
        gcode.parent.mkdir(parents=True, exist_ok=True)
        gcode.write_text("; estimated printing time (normal mode) = 1m 0s\nG1 X1\n", encoding="utf-8")
        data = json.loads(jp.read_text(encoding="utf-8"))
        data["gcode"] = str(gcode)
        data["provenance"] = {"slice_warnings": {"support_needed": False}}
        jp.write_text(json.dumps(data), encoding="utf-8")
        return [str(gcode)]

    setattr_bound(monkeypatch, jobs_slice, "slice_job", fake_slice)

    intake_job_snapshot = {}
    receipt_snapshot = {}

    class _Adapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, **kw):
            if list(kw.get("choices") or []) == ["Stop"]:
                return S(success=True)  # a progress note; pressing Stop would end the intake
            q = kw["question"]
            if _color_plan_question(q):
                for _ in range(300):
                    if spec_started.is_set():
                        break
                    await asyncio.sleep(0.01)
                probe_pending = fit_probe_started.is_set() and not fit_probe_release.is_set()
                fit_probe_release.set()
                assert spec_started.is_set(), "speculative slice did not start while color plan was shown"
                assert probe_pending, "fit probe did not remain pending until speculative slice started"
                intake_job = next(archive.glob("*/JOB.json"))
                intake_job_snapshot.update(json.loads(intake_job.read_text(encoding="utf-8")))
                receipt_file = next(receipts.glob("*.json"))
                receipt_snapshot.update(json.loads(receipt_file.read_text(encoding="utf-8")))
                spec_finish.set()
                answer = kw["choices"][0]  # "Use these colors"
            else:
                answer = prompts.CANCELLED
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw["clarify_id"], answer)
            return S(success=True)

    asyncio.run(prepared_intake.prepare_link(_event("spec-accept"), _Adapter(), _two_slot_state(), receipts, timeout=5))
    assert "gcode" not in intake_job_snapshot
    assert receipt_snapshot.get("sliced") is False
    assert len(slice_calls) == 1
    assert Path(slice_calls[0]).parent.name == "speculative_first"


def test_settled_negative_fit_does_not_arm_color_speculation(tmp_path, monkeypatch):
    src = _two_part_3mf(tmp_path / "fixture.3mf")
    _, receipts = _setup_intake(tmp_path, monkeypatch, src)
    calls = []
    real_heavy = prepared_intake._heavy

    async def heavy(func, *args, **kwargs):
        if func is orca_adapter.orca_plate_capacity:
            return 0  # complete while the intake is still auditing, before the color plan
        return await real_heavy(func, *args, **kwargs)

    async def start_speculative(self, *args, **kwargs):
        calls.append("armed")

    monkeypatch.setattr(prepared_intake, "_heavy", heavy)
    monkeypatch.setattr(background_slice.BackgroundSlice, "start_speculative", start_speculative)
    offered = []

    class Adapter:
        async def send(self, **kw):
            return S(success=True)

        async def send_clarify(self, **kw):
            if list(kw.get("choices") or []) == ["Stop"]:
                return S(success=True)
            if _color_plan_question(kw["question"]):
                offered.append(True)
            prompts.resolve_gateway_clarify(kw["clarify_id"], prompts.CANCELLED)
            return S(success=True)

    asyncio.run(prepared_intake.prepare_link(_event("spec-settled-no-fit"), Adapter(),
                                             _two_slot_state(), receipts, timeout=5))
    assert offered, "test did not reach the color proposal"
    assert not calls, "a refused fit claimed a speculative slice"


@pytest.mark.parametrize("probe_outcome", ["no_fit", "error"])
def test_speculative_slice_discarded_when_fit_probe_rules_out_a_fit(tmp_path, monkeypatch, probe_outcome):
    """#2217 review: the speculative slice starts beside the fit probe, so a probe that reports
    capacity below one copy (or fails) must stop it while the color plan is still on screen."""
    src = _two_part_3mf(tmp_path / "fixture.3mf")
    archive, receipts = _setup_intake(tmp_path, monkeypatch, src)
    fit_probe_release = threading.Event()

    def blocked_fit_probe(path, st, **kw):
        assert fit_probe_release.wait(timeout=8.0)
        if probe_outcome == "error":
            raise RuntimeError("fit probe failed")
        return 0

    monkeypatch.setattr(orca_adapter, "orca_plate_capacity", blocked_fit_probe)
    spec_started = threading.Event()

    def fake_slice(job_path, recipe_sha256=None, **kw):
        jp = Path(job_path)
        if jp.parent.name == "speculative_first":
            spec_started.set()
        gcode = jp.parent / "sliced" / "plate_1.gcode"
        gcode.parent.mkdir(parents=True, exist_ok=True)
        gcode.write_text("; estimated printing time (normal mode) = 1m 0s\nG1 X1\n", encoding="utf-8")
        data = json.loads(jp.read_text(encoding="utf-8"))
        data["gcode"] = str(gcode)
        jp.write_text(json.dumps(data), encoding="utf-8")
        return [str(gcode)]

    setattr_bound(monkeypatch, jobs_slice, "slice_job", fake_slice)
    seen = {}

    class _Adapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, **kw):
            if list(kw.get("choices") or []) == ["Stop"]:
                return S(success=True)
            if _color_plan_question(kw["question"]) and "spec_started" not in seen:
                for _ in range(300):
                    if spec_started.is_set():
                        break
                    await asyncio.sleep(0.01)
                seen["spec_started"] = spec_started.is_set()
                intake_job = next(archive.glob("*/JOB.json"))
                runner = background_slice.runner_for(intake_job)
                fit_probe_release.set()
                for _ in range(500):
                    if runner.spec_task is None and not (intake_job.parent / "speculative_first").exists():
                        break
                    await asyncio.sleep(0.01)
                seen["discarded"] = (runner.spec_task is None
                                     and not (intake_job.parent / "speculative_first").exists())
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw["clarify_id"], prompts.CANCELLED)
            return S(success=True)

    fit_probe_release_guard = threading.Timer(8.0, fit_probe_release.set)
    fit_probe_release_guard.start()
    try:
        asyncio.run(prepared_intake.prepare_link(_event(f"spec-nofit-{probe_outcome}"), _Adapter(),
                                                 _two_slot_state(), receipts, timeout=5))
    finally:
        fit_probe_release_guard.cancel()
        fit_probe_release.set()
    assert seen.get("spec_started") is True, "speculative slice did not start while color plan was shown"
    assert seen.get("discarded") is True, "speculative slice kept running after the fit probe ruled out a fit"


def test_changing_color_slot_rebind_or_stop_discards_speculative_slice(tmp_path, monkeypatch):
    src = _two_part_3mf(tmp_path / "fixture.3mf")
    archive, receipts = _setup_intake(tmp_path, monkeypatch, src)
    monkeypatch.setattr(orca_adapter, "orca_plate_capacity", lambda path, st, **kw: 1)

    slice_calls = []
    spec_started = threading.Event()

    def fake_slice(job_path, recipe_sha256=None, **kw):
        jp = Path(job_path)
        slice_calls.append(str(jp))
        if jp.parent.name == "speculative_first":
            spec_started.set()
        gcode = jp.parent / "sliced" / "plate_1.gcode"
        gcode.parent.mkdir(parents=True, exist_ok=True)
        gcode.write_text("; estimated printing time (normal mode) = 1m 0s\nG1 X1\n", encoding="utf-8")
        data = json.loads(jp.read_text(encoding="utf-8"))
        data["gcode"] = str(gcode)
        data["provenance"] = {"slice_warnings": {"support_needed": False}}
        jp.write_text(json.dumps(data), encoding="utf-8")
        return [str(gcode)]

    setattr_bound(monkeypatch, jobs_slice, "slice_job", fake_slice)

    # (a) Rejecting "Use these colors" with "Change colors" discards speculative run and reslices.
    class _ChangeColorsAdapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, **kw):
            if list(kw.get("choices") or []) == ["Stop"]:
                return S(success=True)  # a progress note; pressing Stop would end the intake
            q = kw["question"]
            if _color_plan_question(q):
                for _ in range(300):
                    if spec_started.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert spec_started.is_set()
                answer = kw["choices"][1]  # "Change colors"
            elif q.startswith("Ready to slice"):
                answer = prompts.CANCELLED
            else:
                answer = kw["choices"][-1] if "Black" in kw["choices"][-1] else kw["choices"][0]
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw["clarify_id"], answer)
            return S(success=True)

    asyncio.run(prepared_intake.prepare_link(
        _event("spec-change"), _ChangeColorsAdapter(), _two_slot_state(), receipts, timeout=5
    ))
    assert len(slice_calls) == 2

    # (b) Slot rebind in _verify_slots discards speculative run and reslices with rebound slot.
    slice_calls.clear()
    spec_started.clear()
    state_rebind = _two_slot_state()
    state_rebind["has_native_screen"] = True

    async def fake_verify_slots(st, pid, ask_slot, say, used_slots=None, rebound=None):
        st["filament_slots"]["1"] = {"slot": 1, "color": "Blue", "material": "PLA", "spoolman_id": 9}
        st["slots"][0] = {"slot": 1, "color": "Blue", "material": "PLA", "spoolman_id": 9}
        if rebound is not None:
            rebound.append(1)
        return True

    monkeypatch.setattr(slot_verify, "verify_slots", fake_verify_slots)

    class _AcceptThenCancelReady:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, **kw):
            if list(kw.get("choices") or []) == ["Stop"]:
                return S(success=True)  # a progress note; pressing Stop would end the intake
            q = kw["question"]
            if _color_plan_question(q):
                for _ in range(300):
                    if spec_started.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert spec_started.is_set()
                answer = kw["choices"][0]
            elif q.startswith("Ready to slice"):
                answer = prompts.CANCELLED
            else:
                answer = kw["choices"][0]
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw["clarify_id"], answer)
            return S(success=True)

    asyncio.run(prepared_intake.prepare_link(
        _event("spec-rebind"), _AcceptThenCancelReady(), state_rebind, receipts, timeout=5
    ))
    assert len(slice_calls) == 2

    # (c) Canceling at color plan discards speculative_first folder and writes no slice fields.
    slice_calls.clear()
    spec_started.clear()

    class _CancelOnColorPlan:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, **kw):
            if list(kw.get("choices") or []) == ["Stop"]:
                return S(success=True)  # a progress note; pressing Stop would end the intake
            if _color_plan_question(kw["question"]):
                for _ in range(300):
                    if spec_started.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert spec_started.is_set()
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw["clarify_id"], prompts.CANCELLED)
            return S(success=True)

    asyncio.run(prepared_intake.prepare_link(
        _event("spec-cancel"), _CancelOnColorPlan(), _two_slot_state(), receipts, timeout=5
    ))
    assert not list(archive.glob("*/speculative_first"))


def test_single_color_copies_question_speculatively_slices_one_copy(tmp_path, monkeypatch):
    src = _one_part_3mf(tmp_path / "one.3mf")
    _archive, receipts = _setup_intake(tmp_path, monkeypatch, src)
    monkeypatch.setattr(orca_adapter, "orca_plate_capacity", lambda path, st, **kw: 4)

    slice_calls = []
    spec_started = threading.Event()

    def fake_slice(job_path, recipe_sha256=None, **kw):
        jp = Path(job_path)
        slice_calls.append((str(jp), kw.get("copies", 1)))
        if jp.parent.name == "speculative_first":
            spec_started.set()
        gcode = jp.parent / "sliced" / "plate_1.gcode"
        gcode.parent.mkdir(parents=True, exist_ok=True)
        gcode.write_text("; estimated printing time (normal mode) = 1m 0s\nG1 X1\n", encoding="utf-8")
        data = json.loads(jp.read_text(encoding="utf-8"))
        data["gcode"] = str(gcode)
        data["provenance"] = {"slice_warnings": {"support_needed": False}}
        jp.write_text(json.dumps(data), encoding="utf-8")
        return [str(gcode)]

    setattr_bound(monkeypatch, jobs_slice, "slice_job", fake_slice)

    class _CopiesAdapter:
        def __init__(self, pick_idx: int):
            self.pick_idx = pick_idx

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, **kw):
            if list(kw.get("choices") or []) == ["Stop"]:
                return S(success=True)  # a progress note; pressing Stop would end the intake
            q = kw["question"]
            if q.startswith("How many copies?"):
                for _ in range(300):
                    if spec_started.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert spec_started.is_set()
                answer = kw["choices"][self.pick_idx]
            elif q.startswith("Ready to slice"):
                answer = prompts.CANCELLED
            else:
                answer = kw["choices"][0]
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw["clarify_id"], answer)
            return S(success=True)

    asyncio.run(prepared_intake.prepare_link(
        _event("copies-1"), _CopiesAdapter(0), _one_slot_state(), receipts, timeout=5
    ))
    assert len(slice_calls) == 1

    slice_calls.clear()
    spec_started.clear()
    asyncio.run(prepared_intake.prepare_link(
        _event("copies-2"), _CopiesAdapter(1), _one_slot_state(), receipts, timeout=5
    ))
    assert len(slice_calls) == 2
    assert slice_calls[1][1] == 2


def test_speculative_slice_waits_for_slicer_lane_and_never_delays_other_printer():
    lane = owned_worker.Lane("slicing", slots=1, waiting=8)
    order = []

    async def main():
        holder_acquired = asyncio.Event()
        release_holder = asyncio.Event()
        spec_waiting = asyncio.Event()

        async def holder():
            async with lane.slot():
                holder_acquired.set()
                await release_holder.wait()

        async def speculative():
            spec_waiting.set()
            async with lane.slot(speculative=True):
                order.append("speculative")

        async def normal():
            async with lane.slot(speculative=False):
                order.append("normal")

        t_holder = asyncio.create_task(holder())
        await holder_acquired.wait()
        t_spec = asyncio.create_task(speculative())
        await spec_waiting.wait()
        await asyncio.sleep(0)
        t_norm = asyncio.create_task(normal())
        await asyncio.sleep(0)
        release_holder.set()
        await asyncio.gather(t_holder, t_norm, t_spec)

    asyncio.run(main())
    assert order == ["normal", "speculative"]


def test_waiting_speculative_slices_never_take_a_normal_requests_waiting_place():
    """A full waiting list refuses a request as busy. Speculative runs that wait for
    the lane are not on that list, so they can never get a normal request refused."""
    lane = owned_worker.Lane("slicing", slots=1, waiting=2)
    order = []

    async def main():
        holder_acquired = asyncio.Event()
        release_holder = asyncio.Event()

        async def holder():
            async with lane.slot():
                holder_acquired.set()
                await release_holder.wait()

        async def run(name, speculative):
            async with lane.slot(speculative=speculative):
                order.append(name)

        t_holder = asyncio.create_task(holder())
        await holder_acquired.wait()
        spec = [asyncio.create_task(run(f"speculative-{i}", True)) for i in range(2)]
        await asyncio.sleep(0)
        # Both waiting places are still free for normal requests.
        normal = [asyncio.create_task(run(f"normal-{i}", False)) for i in range(2)]
        await asyncio.sleep(0)
        # The list is now full: one more speculative run is refused, and so is a third normal request.
        for speculative in (True, False):
            try:
                async with lane.slot(speculative=speculative):
                    order.append("unexpected")
            except owned_worker.WorkerBusy:
                order.append(f"busy-{speculative}")
        release_holder.set()
        await asyncio.gather(t_holder, *normal, *spec)

    asyncio.run(main())
    assert order[:2] == ["busy-True", "busy-False"]
    assert order[2:4] == ["normal-0", "normal-1"]
    assert sorted(order[4:]) == ["speculative-0", "speculative-1"]


def _shrink_to_fit(monkeypatch):
    """The model fits only at 80%: the fit flow's own shrink option changes the pose."""
    from print_handy.core import plate_merge, split_fit

    monkeypatch.setattr(jobs_slice, "full_size_one_plate", lambda *a, **k: None)
    monkeypatch.setattr(split_fit, "split_plan_100", lambda *a, **k: None)
    monkeypatch.setattr(plate_merge, "full_size_split_possible", lambda *a, **k: False)
    monkeypatch.setattr(
        orca_adapter,
        "orca_plate_capacity",
        lambda path, st, scale=1.0, copy_limit=16, **kw: 0 if scale == 1.0 and not kw.get("rotation") else 1,
    )
    monkeypatch.setattr(
        orca_adapter,
        "fit_options",
        lambda path, st: {
            "scales": [0.8],
            "rotations": [],
            "brim_policy": {"type": "no_brim", "width_mm": 0.0, "label": "No brim"},
        },
    )


class _PickFirstThenCancel:
    async def send(self, chat_id, content, reply_to=None, metadata=None):
        return S(success=True)

    async def send_clarify(self, **kw):
        if list(kw.get("choices") or []) == ["Stop"]:
            return S(success=True)  # a progress note; pressing Stop would end the intake
        answer = prompts.CANCELLED if kw["question"].startswith("Ready to slice") else kw["choices"][0]
        import tools.clarify_gateway as cm

        cm.resolve_gateway_clarify(kw["clarify_id"], answer)
        return S(success=True)


def _fake_slice(job_path, seen):
    jp = Path(job_path)
    data = json.loads(jp.read_text(encoding="utf-8"))
    seen.append(data.get("support_clearance"))
    gcode = jp.parent / "sliced" / "plate_1.gcode"
    gcode.parent.mkdir(parents=True, exist_ok=True)
    gcode.write_text("; estimated printing time (normal mode) = 1m 0s\nG1 X1\n", encoding="utf-8")
    data["gcode"] = str(gcode)
    data["provenance"] = {"slice_warnings": {"support_needed": False}}
    jp.write_text(json.dumps(data), encoding="utf-8")
    return [str(gcode)]


def test_refresh_posed_clearance_offloaded_and_runs_alongside_first_slice(tmp_path, monkeypatch):
    assert ("support_clearance", "posed_report") in heavy_worker.ALLOWED
    assert ("support_clearance", "posed_report") in intake_worker._OFFLOAD

    src = _one_part_3mf(tmp_path / "posed.3mf")
    _archive, receipts = _setup_intake(tmp_path, monkeypatch, src)
    _shrink_to_fit(monkeypatch)
    monkeypatch.setattr(preview_parallel, "enabled", lambda *a, **k: False)

    # Each side waits for the other: the test passes only when the report and
    # the first slice are in flight at the same time.
    overlap_barrier = threading.Barrier(2, timeout=5.0)
    seen_at_slice_start = []
    clearance_after_run = []

    def posed_with_barrier(path, matrix=None, scale=None, first_layer_mm=None):
        overlap_barrier.wait()
        return {"ok": True, "pose": support_clearance.pose_key(matrix, scale), "findings": []}

    def slice_with_barrier(job_path, recipe_sha256=None, **kw):
        overlap_barrier.wait()
        return _fake_slice(job_path, seen_at_slice_start)

    monkeypatch.setattr(support_clearance, "posed_report", posed_with_barrier)
    setattr_bound(monkeypatch, jobs_slice, "slice_job", slice_with_barrier)

    orig_run = background_slice.BackgroundSlice._run

    async def inspect_after_run(self, *args, **kwargs):
        await orig_run(self, *args, **kwargs)
        clearance_after_run.append(self.job_no_supports.get("support_clearance") if self.job_no_supports else None)
        clearance_after_run.append(json.loads(Path(self.job_path).read_text(encoding="utf-8")).get("support_clearance"))

    monkeypatch.setattr(background_slice.BackgroundSlice, "_run", inspect_after_run)

    asyncio.run(prepared_intake.prepare_link(
        _event("posed-overlap"), _PickFirstThenCancel(), _one_slot_state(), receipts, timeout=5
    ))
    want = support_clearance.pose_key(None, 0.8)
    assert len(seen_at_slice_start) == 1
    assert len(clearance_after_run) == 2
    # Both the runner's copy and the job record carry the report for the pose that printed.
    assert [report["pose"] for report in clearance_after_run] == [want, want]


def test_posed_clearance_is_in_the_job_record_before_a_parallel_first_slice(tmp_path, monkeypatch):
    """A host that slices both previews at once decides from the job record, when
    the first slice starts, whether the with-supports slice starts beside it
    (#1779). The posed report must be there by then, so it is finished first."""
    src = _one_part_3mf(tmp_path / "posed-parallel.3mf")
    _archive, receipts = _setup_intake(tmp_path, monkeypatch, src)
    _shrink_to_fit(monkeypatch)
    monkeypatch.setattr(preview_parallel, "enabled", lambda *a, **k: True)

    seen_at_slice_start = []
    monkeypatch.setattr(
        support_clearance,
        "posed_report",
        lambda path, matrix=None, scale=None, first_layer_mm=None: {
            "ok": True, "pose": support_clearance.pose_key(matrix, scale), "findings": []},
    )
    setattr_bound(monkeypatch, jobs_slice, "slice_job",
                  lambda job_path, recipe_sha256=None, **kw: _fake_slice(job_path, seen_at_slice_start))

    asyncio.run(prepared_intake.prepare_link(
        _event("posed-parallel"), _PickFirstThenCancel(), _one_slot_state(), receipts, timeout=5
    ))
    assert seen_at_slice_start and seen_at_slice_start[0] is not None
    assert seen_at_slice_start[0]["pose"] == support_clearance.pose_key(None, 0.8)


def _counting_slice(calls, *, fail_speculative=False, hold=None):
    """A slice that writes G-code into ``work`` and records it in the job, like slice_job."""

    async def slice_func(job_path, work, _runner, **kw):
        jp = Path(job_path)
        speculative = jp.parent.name == "speculative_first"
        calls.append("speculative" if speculative else "normal")
        if speculative and hold is not None:
            await hold.wait()
        if speculative and fail_speculative:
            raise RuntimeError("speculative slicer crashed")
        work = Path(work)
        work.mkdir(parents=True, exist_ok=True)
        gcode = work / "plate_1.gcode"
        gcode.write_text("; estimated printing time (normal mode) = 1m 0s\nG1 X1\n", encoding="utf-8")
        data = json.loads(jp.read_text(encoding="utf-8"))
        data["gcode"] = str(gcode)
        data["sliced_at"] = "now"
        jp.write_text(json.dumps(data), encoding="utf-8")
        return [gcode]

    return slice_func


def _intake_folder(tmp_path):
    folder = tmp_path / "archive" / "intake"
    folder.mkdir(parents=True)
    job_path = folder / "JOB.json"
    job_path.write_text(json.dumps({"copies": 1}), encoding="utf-8")
    return folder, job_path


def test_adopting_a_finished_speculative_slice_keeps_its_gcode_and_record(tmp_path):
    """Review PRRT_kwDOU-A2Dc7FwYSz / CI #2177: start() used to call discard(), which reset the
    speculative result, job and error after the task was detached, so adoption moved nothing and
    the G-code's own folder held no JOB.json. The adopted slice now lands in the intake's own
    sliced/ folder with the record pointing at it, and the intake's later writes survive."""
    folder, job_path = _intake_folder(tmp_path)
    calls = []

    async def run():
        runner = background_slice.BackgroundSlice()
        slice_func = _counting_slice(calls)
        await runner.start_speculative(job_path, {"copies": 1}, "binding", slice_func)
        await runner.spec_task  # finished before the answer arrives
        # The intake writes its record while the question is up.
        job = json.loads(job_path.read_text(encoding="utf-8"))
        job["color_decisions"] = {"mode": "single_color"}
        job_path.write_text(json.dumps(job), encoding="utf-8")
        await runner.start(job_path, "binding", slice_func)
        await runner.first_slice_done.wait()
        await runner.settle()
        return runner

    runner = asyncio.run(run())
    assert calls == ["speculative"]
    assert runner.error is None
    gcode = Path(runner.result[0])
    assert gcode == folder / "sliced" / "plate_1.gcode"
    assert gcode.is_file()
    record = json.loads(job_path.read_text(encoding="utf-8"))
    assert record["gcode"] == str(gcode)
    assert record["sliced_at"] == "now"
    assert record["color_decisions"] == {"mode": "single_color"}
    assert (gcode.parents[1] / "JOB.json").is_file()
    assert not (folder / "speculative_first").exists()
    assert not list(folder.glob("adopted_speculative_*"))


def test_adopting_a_still_running_speculative_slice_waits_for_it(tmp_path):
    folder, job_path = _intake_folder(tmp_path)
    calls = []

    async def run():
        hold = asyncio.Event()
        runner = background_slice.BackgroundSlice()
        slice_func = _counting_slice(calls, hold=hold)
        await runner.start_speculative(job_path, {"copies": 1}, "binding", slice_func)
        await asyncio.sleep(0.01)
        await runner.start(job_path, "binding", slice_func)
        hold.set()
        await runner.settle()
        return runner

    runner = asyncio.run(run())
    assert calls == ["speculative"]
    assert runner.error is None
    assert Path(runner.result[0]) == folder / "sliced" / "plate_1.gcode"
    assert json.loads(job_path.read_text(encoding="utf-8"))["gcode"] == str(folder / "sliced" / "plate_1.gcode")
    assert not (folder / "speculative_first").exists()


def test_a_failed_adopted_speculative_slice_falls_back_to_the_normal_slice(tmp_path):
    """Fail safe: a speculative slice that fails after it was adopted never fails the intake."""
    folder, job_path = _intake_folder(tmp_path)
    calls = []

    async def run():
        hold = asyncio.Event()
        runner = background_slice.BackgroundSlice()
        slice_func = _counting_slice(calls, fail_speculative=True, hold=hold)
        await runner.start_speculative(job_path, {"copies": 1}, "binding", slice_func)
        await asyncio.sleep(0.01)
        await runner.start(job_path, "binding", slice_func)
        hold.set()
        await runner.settle()
        return runner

    runner = asyncio.run(run())
    assert calls == ["speculative", "normal"]
    assert runner.error is None
    assert Path(runner.result[0]) == folder / "sliced" / "plate_1.gcode"
    assert Path(runner.result[0]).is_file()
    assert not (folder / "speculative_first").exists()


def test_a_speculative_slice_that_already_failed_is_not_adopted(tmp_path):
    folder, job_path = _intake_folder(tmp_path)
    calls = []

    async def run():
        runner = background_slice.BackgroundSlice()
        slice_func = _counting_slice(calls, fail_speculative=True)
        await runner.start_speculative(job_path, {"copies": 1}, "binding", slice_func)
        await runner.spec_task
        await runner.start(job_path, "binding", slice_func)
        await runner.settle()
        return runner

    runner = asyncio.run(run())
    assert calls == ["speculative", "normal"]
    assert runner.error is None
    assert Path(runner.result[0]).is_file()
    assert not (folder / "speculative_first").exists()


def test_cancelling_the_color_watcher_never_cancels_the_shared_fit_probe():
    """discord-timing (#2177): the color watcher awaited the fit probe directly, so cancelling the
    watcher on a non-accept answer cancelled the probe and the intake then failed on it."""
    import inspect

    source = inspect.getsource(prepared_intake._prepare_link)
    watcher_start = source.index("async def _discard_if_no_fit(")
    watcher_end = source.index("spec_watcher = _prefetch(_discard_if_no_fit())", watcher_start)
    assert "cap = await asyncio.shield(probe)" in source[watcher_start:watcher_end]

    async def run():
        probe = asyncio.get_running_loop().create_future()

        async def watcher():
            await asyncio.shield(probe)

        task = asyncio.create_task(watcher())
        await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert not probe.cancelled()
        probe.set_result(3)
        return await probe

    assert asyncio.run(run()) == 3


def test_adoption_rebases_path_keys_so_the_post_slice_guard_finds_its_profiles(tmp_path):
    """Slicer test (real Orca) on #2177: provenance keys config_sha256 by profile path. Those keys
    kept pointing into the removed speculative folder, so the post-slice guard read no filament
    profiles and blocked the job's own presets as foreign. Keys are rebased and the files move."""
    folder, job_path = _intake_folder(tmp_path)

    async def slice_func(job_path_, work, _runner, **kw):
        jp = Path(job_path_)
        run = Path(work) / "orca" / "run1"
        run.mkdir(parents=True, exist_ok=True)
        gcode = run / "plate_1.gcode"
        gcode.write_text("G1 X1\n", encoding="utf-8")
        profile = run / "filament_1.json"
        profile.write_text('{"name": "Generic PLA [slot 1]"}', encoding="utf-8")
        data = json.loads(jp.read_text(encoding="utf-8"))
        data["gcode"] = str(gcode)
        data["provenance"] = {"config_sha256": {str(profile): "abc"}}
        data["artifact_binding"] = {"gcode_sha256": {str(gcode): "def"}}
        jp.write_text(json.dumps(data), encoding="utf-8")
        return [gcode]

    async def run():
        runner = background_slice.BackgroundSlice()
        await runner.start_speculative(job_path, {"copies": 1}, "binding", slice_func)
        await runner.spec_task
        await runner.start(job_path, "binding", slice_func)
        await runner.settle()
        return runner

    runner = asyncio.run(run())
    assert runner.error is None
    record = json.loads(job_path.read_text(encoding="utf-8"))
    run_dir = folder / "sliced" / "orca" / "run1"
    assert record["gcode"] == str(run_dir / "plate_1.gcode")
    assert list(record["provenance"]["config_sha256"]) == [str(run_dir / "filament_1.json")]
    assert (run_dir / "filament_1.json").is_file()
    assert list(record["artifact_binding"]["gcode_sha256"]) == [str(run_dir / "plate_1.gcode")]
    assert not (folder / "speculative_first").exists()
