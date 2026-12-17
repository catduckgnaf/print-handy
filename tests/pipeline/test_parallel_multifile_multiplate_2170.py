# ruff: noqa: ASYNC240
"""#2170: parallel multi-file downloads, one-deep multi-plate pipeline, and painted_fit reuse."""
import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace as S


from print_handy.core import (
    color_geometry,
    model_parts,
    orca_adapter,
    prepared_intake,
    preview_parallel,
)
from print_handy.core import intake_resources, owned_worker
from print_handy.gcode import artifact as gcode_artifact
from print_handy.jobs import prompts as jobs_prompts
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from print_handy.jobs import store as jobs_store


class _FastAdapter:
    def __init__(self, picks=()):
        self.picks = iter(picks)
        self.sent = []
        self.questions = []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return S(success=True)

    async def send_clarify(self, **kw):
        self.questions.append(kw)
        import tools.clarify_gateway as cm
        cm.resolve_gateway_clarify(kw["clarify_id"], kw["choices"][next(self.picks)])
        return S(success=True)


class _StopAdapter:
    def __init__(self, on_stop_posted=None):
        self.sent = []
        self.questions = []
        self.on_stop_posted = on_stop_posted
        self.presses = []  # strong references: an unreferenced task can be garbage collected mid-sleep
        self.pressed = []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return S(success=True)

    async def send_clarify(self, **kw):
        self.questions.append(kw)
        # The one registry _with_stop waits on, not a test stand-in module.
        from print_handy.core import prompts

        async def _press_stop():
            await asyncio.sleep(0.03)
            self.pressed.append(prompts.gateway().resolve_gateway_clarify(
                kw["clarify_id"], prepared_intake.STOP_LABEL))
            if self.on_stop_posted is not None:
                self.on_stop_posted()

        self.presses.append(asyncio.get_running_loop().create_task(_press_stop()))
        return S(success=True)


def _setup_multifile_mocks(monkeypatch, tmp_path, *, parts, fetch_fn, check_fn=None):
    checked = []
    copied = []
    combined_calls = []

    def fake_check_source(path):
        checked.append(Path(path).name)
        if check_fn is not None:
            check_fn(path)

    def fake_working_copy(path):
        copied.append(Path(path).name)

    def fake_combine(target, src_paths, bed, stl_inches=False):
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"combined-3mf")
        combined_calls.append([Path(p).name for p in src_paths])
        return {
            "path": str(target),
            "objects": [{"name": row["name"]} for row in parts],
        }

    monkeypatch.setattr(intake_resources, "check_source", fake_check_source)
    monkeypatch.setattr(prepared_intake, "intake_working_copy", fake_working_copy)
    monkeypatch.setattr(model_parts, "combine", fake_combine)
    monkeypatch.setattr(jobs_prompts, "parts_unit_question", lambda job, paths: None)
    monkeypatch.setattr(prepared_intake, "large_source_notice", lambda paths: None)
    monkeypatch.setattr(prepared_intake, "_fit_state",
                        lambda state, job: {"bed_mm": [220, 220], "max_print_height_mm": 220})
    monkeypatch.setattr(prepared_intake, "_heavy",
                        lambda fn, *a, **kw: asyncio.to_thread(fn, *a, **kw))
    monkeypatch.setattr(jobs_store, "front_mark", lambda *a, **kw: None)

    folder = tmp_path / "job"
    folder.mkdir(parents=True, exist_ok=True)
    source = S(chat_id="1", thread_id=None, user_id="u1", platform=S(value="discord"))
    job = {"slug": "widget", "title": "Widget", "intake_id": "intake-2170"}
    parts_copy = list(parts)
    return folder, source, job, parts_copy, checked, copied, combined_calls


def test_fetch_parts_downloads_concurrently_checks_immediately_and_preserves_order(tmp_path, monkeypatch):
    parts = [{"name": "a.stl"}, {"name": "b.stl"}, {"name": "c.stl"}, {"name": "d.stl"}]
    lock = threading.Lock()
    active = [0]
    peak = [0]
    events = []
    finished_event_b = threading.Event()

    def slow_fetch(job, row, dest):
        name = row["name"]
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            events.append(("start", name))
        try:
            # Make b.stl slower so a.stl should enter check_source before b.stl finishes downloading
            time.sleep(0.28 if name == "b.stl" else 0.12)
            dest = Path(dest)
            dest.mkdir(parents=True, exist_ok=True)
            out = dest / name
            out.write_bytes(b"stl")
            with lock:
                events.append(("downloaded", name))
            if name == "b.stl":
                finished_event_b.set()
            return out
        finally:
            with lock:
                active[0] -= 1

    def check_fn(path):
        with lock:
            events.append(("checked", Path(path).name, finished_event_b.is_set()))

    folder, source, job, _, checked, copied, combined = _setup_multifile_mocks(
        monkeypatch, tmp_path, parts=parts, fetch_fn=slow_fetch, check_fn=check_fn)
    adapter = _FastAdapter()

    started = time.monotonic()
    out_path = asyncio.run(prepared_intake._fetch_parts(
        adapter, source, "k", None, 60, job, parts, folder, slow_fetch, {}))
    elapsed = time.monotonic() - started

    assert out_path.exists()
    assert 2 <= peak[0] <= 3  # capped at FETCH_PARTS_CONCURRENCY = 3
    # Total for 4 files (3x0.12s + 1x0.28s) serially would be 0.64s; 3-wide finishes in ~0.3-0.45s
    assert elapsed < 0.52
    assert set(checked) == {"a.stl", "b.stl", "c.stl", "d.stl"}
    assert set(copied) == {"a.stl", "b.stl", "c.stl", "d.stl"}
    assert combined == [["a.stl", "b.stl", "c.stl", "d.stl"]]
    # At least one faster file checked before b.stl finished downloading
    assert any(ev[0] == "checked" and ev[1] != "b.stl" and ev[2] is False for ev in events)


def test_fetch_parts_stop_cancels_all_concurrent_downloads(tmp_path, monkeypatch):
    parts = [{"name": "a.stl"}, {"name": "b.stl"}, {"name": "c.stl"}]
    stop_flag = threading.Event()
    started_names = []
    lock = threading.Lock()

    def blocked_fetch(job, row, dest):
        with lock:
            started_names.append(row["name"])
        stop_flag.wait(timeout=2.0)
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        out = dest / row["name"]
        out.write_bytes(b"stl")
        return out

    folder, source, job, _, checked, copied, combined = _setup_multifile_mocks(
        monkeypatch, tmp_path, parts=parts, fetch_fn=blocked_fetch)
    monkeypatch.setattr(prepared_intake, "STEP_QUIET_S", 0.005)
    # Another test (or the bot runtime import) can leave a plugin STOP_SENDER
    # installed, which would post the Stop prompt past this fake adapter.
    monkeypatch.setattr(prepared_intake, "STOP_SENDER", None)
    monkeypatch.setattr(prepared_intake, "STEP_PROGRESS_TICK_S", 5.0)
    monkeypatch.setattr(prepared_intake, "_tick_step_prompt", lambda *a, **kw: asyncio.sleep(5.0))
    # Release the blocked downloads only once Stop is cancelling them:
    # owned_worker.settle runs exactly when a cancelled in_thread waits its
    # thread out. Releasing on the press itself raced the prompt poll
    # (prompts.POLL_S), so the batch could finish before Stop was read.
    real_settle = owned_worker.settle

    async def settle_after_release(fut):
        stop_flag.set()
        await real_settle(fut)

    monkeypatch.setattr(owned_worker, "settle", settle_after_release)
    adapter = _StopAdapter()

    started = time.monotonic()
    stopped = None
    try:
        asyncio.run(prepared_intake._fetch_parts(
            adapter, source, "stop-key", None, 60, job, parts, folder, blocked_fetch, {}))
    except prepared_intake.Stopped as exc:
        stopped = exc
    elapsed = time.monotonic() - started
    assert stopped is not None, (
        "Stop did not stop the batch", [q.get("question") for q in adapter.questions], adapter.pressed)

    assert elapsed < 1.0
    assert set(started_names) == {"a.stl", "b.stl", "c.stl"}
    assert checked == []
    assert copied == []
    assert combined == []


def test_fetch_parts_retries_after_site_login_without_redownloading_finished_files(tmp_path, monkeypatch):
    parts = [{"name": "a.stl"}, {"name": "b.stl"}]
    attempts = {"a.stl": 0, "b.stl": 0}
    lock = threading.Lock()

    def login_once_fetch(job, row, dest):
        name = row["name"]
        with lock:
            attempts[name] += 1
            count = attempts[name]
        if name == "b.stl" and count == 1:
            time.sleep(0.05)
            raise jobs_sources.SiteLoginNeeded("site", "missing", "site needs a saved login")
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        out = dest / name
        out.write_bytes(b"stl")
        return out

    folder, source, job, _, _, _, combined = _setup_multifile_mocks(
        monkeypatch, tmp_path, parts=parts, fetch_fn=login_once_fetch)
    monkeypatch.setattr(prepared_intake, "_connect_account",
                        lambda *a, **kw: asyncio.sleep(0, result=True))
    adapter = _FastAdapter()

    asyncio.run(prepared_intake._fetch_parts(
        adapter, source, "k", None, 60, job, parts, folder, login_once_fetch, {}))

    assert attempts["a.stl"] == 1
    assert attempts["b.stl"] == 2
    assert combined == [["a.stl", "b.stl"]]


def _painted_job_setup(tmp_path, monkeypatch, *, plates_count=2, reused_scale=None):
    src = tmp_path / "model.3mf"
    src.write_bytes(b"source-3mf")
    job_path = tmp_path / "JOB.json"
    manifest = {
        "painted": True,
        "parts": [
            {"key": f"p{i}", "object_id": str(i)} for i in range(1, plates_count + 1)
        ],
    }
    plates = [{"id": i, "object_ids": [str(i)]} for i in range(1, plates_count + 1)]
    decisions = {"mode": "per_part", "choices": {f"p{i}": {"slot": i} for i in range(1, plates_count + 1)}}
    fit_result = {
        "scale": 1.0 if reused_scale is None else reused_scale,
        "blocking_plate": None,
        "plates": plates_count,
        "yaw_by_plate": {str(i): 0.0 for i in range(1, plates_count + 1)},
        "layouts": {
            str(i): {"scale": 1.0 if reused_scale is None else reused_scale,
                     "yaw": 0.0, "extent_mm": [50.0, 50.0, 20.0], "tower_mm": 35.0}
            for i in range(1, plates_count + 1)
        },
    }
    job = {"color_decisions": decisions}
    job_path.write_text(json.dumps(job))
    st = {
        "bed_mm": [220, 220],
        "filament_slots": {
            str(i): {"material": "PLA", "spoolman_id": i, "physical_color_verified": True}
            for i in range(1, plates_count + 1)
        },
    }
    monkeypatch.setattr(jobs_slice, "_job_adapter", lambda j: None)
    monkeypatch.setattr(jobs_slice, "_recipe_changed", lambda *a, **k: False)
    monkeypatch.setattr(jobs_slice, "_recipe_binding", lambda j: {})
    monkeypatch.setattr(jobs_slice, "_recorded_printer_id", lambda j: "p1")
    monkeypatch.setattr(jobs_slice, "_painted_tower_mm", lambda state: 35.0)
    monkeypatch.setattr(jobs_slice, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(jobs_slice, "write_job", lambda work, j: None)
    return src, job_path, job, manifest, decisions, plates, st, fit_result


def test_painted_plates_overlap_export_with_slice_and_gate_two_orca(tmp_path, monkeypatch):
    src, job_path, job, manifest, decisions, plates, st, fit_result = _painted_job_setup(
        tmp_path, monkeypatch, plates_count=2)
    monkeypatch.setattr(jobs_slice, "painted_fit", lambda *a, **k: fit_result)

    lock = threading.Lock()
    active_orca = [0]
    max_orca = [0]

    def fake_export(source, folder, state, color_decisions, **kw):
        time.sleep(0.12)
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        inp = folder / "geometry.3mf"
        inp.write_bytes(b"exported")
        obj_id = sorted(kw["object_ids"])[0]
        return {
            "input_path": inp,
            "mapping": {"0": int(obj_id)},
            "geometry": {"parts": [{"part_key": f"p{obj_id}"}]},
            "export_s": 0.12,
        }

    def fake_slice(source, folder, state, brim=None, object_ids=None, preexported=None, **kw):
        with lock:
            active_orca[0] += 1
            max_orca[0] = max(max_orca[0], active_orca[0])
        try:
            time.sleep(0.22)
            folder = Path(folder)
            folder.mkdir(parents=True, exist_ok=True)
            out = folder / "plate.gcode"
            out.write_text(f"; plate {sorted(object_ids)[0]}\nG1 X1 Y1\n")
            return out, {"geometry": preexported["geometry"], "tool_mapping": preexported["mapping"],
                         "timing_s": {"slicer_s": 0.22, "python_s": 0.12}}, []
        finally:
            with lock:
                active_orca[0] -= 1

    monkeypatch.setattr(orca_adapter, "export_per_part_for_slice", fake_export)
    monkeypatch.setattr(orca_adapter, "slice_model", fake_slice)

    # 1. Default / Flatpak safe: preview_parallel.enabled() == False -> max 1 Orca at once,
    # while plate 2 export overlaps plate 1 Orca.
    monkeypatch.setattr(preview_parallel, "enabled", lambda *a, **k: False)
    gcodes = jobs_slice._slice_painted_plates(
        job, job_path, src, manifest, decisions, {}, plates, st, None, tmp_path)
    assert len(gcodes) == 2
    assert max_orca[0] == 1
    assert Path(gcodes[0]).read_text() == "; plate 1\nG1 X1 Y1\n"
    assert Path(gcodes[1]).read_text() == "; plate 2\nG1 X1 Y1\n"

    timing_rows = [json.loads(line) for line in (tmp_path / "TIMING.jsonl").read_text().splitlines() if line]
    p1_orca_done = next(i for i, r in enumerate(timing_rows)
                        if r["stage"] == "orca_finalize_done" and r.get("plate_id") == 1)
    p2_geom_done = next(i for i, r in enumerate(timing_rows)
                        if r["stage"] == "geometry_done" and r.get("plate_id") == 2)
    assert p2_geom_done < p1_orca_done

    # 2. With preview_parallel.enabled() == True -> 2 Orca runs overlap cleanly.
    max_orca[0] = 0
    (tmp_path / "TIMING.jsonl").unlink()
    jobs_slice._slice_painted_plates(
        dict(job), job_path, src, manifest, decisions, {}, plates, st, None, tmp_path)
    assert max_orca[0] == 1  # confirm gating respected
    monkeypatch.setattr(preview_parallel, "enabled", lambda *a, **k: True)
    max_orca[0] = 0
    jobs_slice._slice_painted_plates(
        dict(job), job_path, src, manifest, decisions, {}, plates, st, None, tmp_path)
    assert max_orca[0] == 2


def test_per_plate_overlaps_export_with_slice_and_keeps_refusal_isolation(tmp_path, monkeypatch):
    src = tmp_path / "model.3mf"
    src.write_bytes(b"source-3mf")
    job_path = tmp_path / "JOB.json"
    job = {"color_decisions": {"mode": "per_part", "choices": {"p1": {"slot": 1}, "p2": {"slot": 2}}}}
    job_path.write_text(json.dumps(job))
    manifest = {
        "parts": [
            {"key": "p1", "object_id": "1"},
            {"key": "p2", "object_id": "2"},
        ]
    }
    plates = [{"id": 1, "object_ids": ["1"]}, {"id": 2, "object_ids": ["2"]}]
    st = {
        "bed_mm": [220, 220],
        "filament_slots": {
            "1": {"material": "PLA"},
            "2": {"material": "PLA"},
        },
    }
    view = {"per_part": {"p1": {"slot": 1}, "p2": {"slot": 2}}}
    monkeypatch.setattr(jobs_slice, "_job_fit", lambda j, brim: (None, None, brim))
    monkeypatch.setattr(jobs_slice, "_part_slots", lambda v, m: {"p1": 1, "p2": 2})
    monkeypatch.setattr(jobs_slice, "_export_geometry", lambda s: {})
    monkeypatch.setattr(jobs_slice, "_job_adapter", lambda j: None)
    monkeypatch.setattr(jobs_slice, "_recipe_changed", lambda *a, **k: False)
    monkeypatch.setattr(jobs_slice, "_recipe_binding", lambda j: {})
    monkeypatch.setattr(jobs_slice, "_recorded_printer_id", lambda j: "p1")
    monkeypatch.setattr(jobs_slice, "finalize_multicolor", lambda *a, **k: None)
    monkeypatch.setattr(jobs_slice, "verify_gcode_offline", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(jobs_slice, "write_job", lambda work, j: None)
    monkeypatch.setattr(preview_parallel, "enabled", lambda *a, **k: False)

    lock = threading.Lock()
    active_orca = [0]
    max_orca = [0]

    def fake_export_single(src_arg, plate_path, view_arg, keys, **kw):
        time.sleep(0.12)
        plate_path = Path(plate_path)
        plate_path.parent.mkdir(parents=True, exist_ok=True)
        plate_path.write_bytes(b"derived")
        return {"keys": keys}

    def fake_slice(plate, slice_dir, state, brim=None, filament_slot=None, **kw):
        with lock:
            active_orca[0] += 1
            max_orca[0] = max(max_orca[0], active_orca[0])
        try:
            time.sleep(0.22)
            slice_dir = Path(slice_dir)
            slice_dir.mkdir(parents=True, exist_ok=True)
            out = slice_dir / f"slot_{filament_slot}.gcode"
            out.write_text(f"; slot {filament_slot}\nG1 X0\n")
            return out, {"timing_s": {"slicer_s": 0.22, "python_s": 0.12}}, []
        finally:
            with lock:
                active_orca[0] -= 1

    monkeypatch.setattr(color_geometry, "export_single_color_plate", fake_export_single)
    monkeypatch.setattr(orca_adapter, "slice_model", fake_slice)

    gcodes = jobs_slice._slice_per_plate(
        job, job_path, src, manifest, job["color_decisions"], view, plates, st, None, tmp_path)
    assert len(gcodes) == 2
    assert max_orca[0] == 1
    timing_rows = [json.loads(line) for line in (tmp_path / "TIMING.jsonl").read_text().splitlines() if line]
    p1_orca_done = next(i for i, r in enumerate(timing_rows)
                        if r["stage"] == "orca_finalize_done" and r.get("plate_id") == 1)
    p2_geom_done = next(i for i, r in enumerate(timing_rows)
                        if r["stage"] == "geometry_done" and r.get("plate_id") == 2)
    assert p2_geom_done < p1_orca_done


def test_slice_painted_plates_reuses_matching_painted_fit_and_recomputes_on_mismatch(tmp_path, monkeypatch):
    src, job_path, base_job, manifest, decisions, plates, st, fit_result = _painted_job_setup(
        tmp_path, monkeypatch, plates_count=1, reused_scale=0.8)
    fit_calls = []

    def counting_fit(*a, **kw):
        fit_calls.append((kw.get("tower_mm"), a[3] if len(a) > 3 else None))
        return fit_result

    def fake_slice(source, folder, state, brim=None, object_ids=None, **kw):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        out = folder / "plate.gcode"
        out.write_text("G1 X0\n")
        return out, {"geometry": {"parts": [{"part_key": "p1"}]}, "tool_mapping": {}}, []

    monkeypatch.setattr(jobs_slice, "painted_fit", counting_fit)
    monkeypatch.setattr(orca_adapter, "slice_model", fake_slice)

    src_sha = gcode_artifact.file_sha256(src)
    record = jobs_slice.painted_fit_record(
        src, decisions, st, fit_result, scale=0.8, source_sha256=src_sha)

    # 1. Exact match -> painted_fit is NOT called
    job_match = {**base_job, "scale": 0.8, "painted_fit": record}
    job_path.write_text(json.dumps(job_match))
    jobs_slice._slice_painted_plates(
        job_match, job_path, src, manifest, decisions, {}, plates, st, None, tmp_path)
    assert fit_calls == []

    # 2. Scale mismatch -> recomputes
    job_diff_scale = {**base_job, "scale": 0.9, "painted_fit": record}
    job_path.write_text(json.dumps(job_diff_scale))
    jobs_slice._slice_painted_plates(
        job_diff_scale, job_path, src, manifest, decisions, {}, plates, st, None, tmp_path)
    assert len(fit_calls) == 1

    # 3. Source bytes change -> recomputes
    src.write_bytes(b"modified-source-3mf")
    job_path.write_text(json.dumps(job_match))
    jobs_slice._slice_painted_plates(
        dict(job_match), job_path, src, manifest, decisions, {}, plates, st, None, tmp_path)
    assert len(fit_calls) == 2

    # 4. Decisions change -> recomputes
    src.write_bytes(b"source-3mf")
    new_decisions = {"mode": "per_part", "choices": {"p1": {"slot": 2}}}
    job_diff_dec = {"color_decisions": new_decisions, "scale": 0.8, "painted_fit": record}
    job_path.write_text(json.dumps(job_diff_dec))
    jobs_slice._slice_painted_plates(
        job_diff_dec, job_path, src, manifest, new_decisions, {}, plates, st, None, tmp_path)
    assert len(fit_calls) == 3

    # 5. Tower width change -> recomputes
    monkeypatch.setattr(jobs_slice, "_painted_tower_mm", lambda state: 25.0)
    job_path.write_text(json.dumps(job_match))
    jobs_slice._slice_painted_plates(
        dict(job_match), job_path, src, manifest, decisions, {}, plates, st, None, tmp_path)
    assert len(fit_calls) == 4


def test_painted_fit_record_keeps_the_configured_tower_none_and_reuses_it(tmp_path, monkeypatch):
    """#2179 review: every printer that keeps its configured tower resolves the
    painted tower width to None. Recording the fit must not coerce it with
    float() (that crashed every painted oversize intake), and reuse must match
    None only against None."""
    src, _job_path, _job, _manifest, decisions, plates, st, fit_result = _painted_job_setup(
        tmp_path, monkeypatch, plates_count=1, reused_scale=0.8)
    monkeypatch.setattr(jobs_slice, "_painted_tower_mm", lambda state: None)
    record = jobs_slice.painted_fit_record(src, decisions, st, fit_result, scale=0.8)
    assert record is not None and record["tower_mm"] is None
    record = json.loads(json.dumps(record))  # JOB.json round trip
    src_sha = gcode_artifact.file_sha256(src)
    dec_sha = jobs_slice.decisions_digest(decisions)
    job = {"painted_fit": record}
    assert jobs_slice._reusable_painted_fit(job, src_sha, dec_sha, 0.8, None, plates) == fit_result
    assert jobs_slice._reusable_painted_fit(job, src_sha, dec_sha, 0.8, 0.0, plates) is None
    towerless = {"painted_fit": {**record, "tower_mm": 0.0}}
    assert jobs_slice._reusable_painted_fit(towerless, src_sha, dec_sha, 0.8, None, plates) is None
    assert jobs_slice._reusable_painted_fit(towerless, src_sha, dec_sha, 0.8, 0.0, plates) == fit_result
    no_tower_key = {"painted_fit": {k: v for k, v in record.items() if k != "tower_mm"}}
    assert jobs_slice._reusable_painted_fit(no_tower_key, src_sha, dec_sha, 0.8, None, plates) is None


def test_fetch_parts_progress_counts_finished_files_in_plain_words(tmp_path, monkeypatch):
    parts = [{"name": "a.stl"}, {"name": "b.stl"}]
    texts = []

    def fetch(job, row, dest):
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        out = dest / row["name"]
        out.write_bytes(b"stl")
        return out

    folder, source, job, _, _, _, _ = _setup_multifile_mocks(
        monkeypatch, tmp_path, parts=parts, fetch_fn=fetch)
    real_with_stop = prepared_intake._with_stop

    async def recording_with_stop(adapter, source, key, metadata, text, work, **kw):
        texts.append(text)
        if kw.get("stage_text") is not None:
            result = await real_with_stop(adapter, source, key, metadata, text, work, **kw)
            texts.append(kw["stage_text"]())
            return result
        return await real_with_stop(adapter, source, key, metadata, text, work, **kw)

    monkeypatch.setattr(prepared_intake, "_with_stop", recording_with_stop)
    asyncio.run(prepared_intake._fetch_parts(
        _FastAdapter(), source, "k", None, 60, job, parts, folder, fetch, {}))
    assert texts[0] == "Downloading and checking 2 files."
    assert texts[1] == "Downloading and checking 2 files (2 done)."
