"""Phase 6 real-Orca CI gate for cached MakerWorld link intake (#1947).

Skipped unless PRINT_HANDY_REAL_SLICER=1; CI's ``Slicer test (stable)`` job
executes every test in this module against the pinned OrcaSlicer bundle using
a redistributable synthetic 2-plate, 2-color cached MakerWorld 3MF fixture.
"""
import asyncio
import copy
import hashlib
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy import diagnostics, printers, settings
from print_handy.core import link_intake, orca_adapter, prepared_intake, printer_state, slice_failure, slice_guard
from print_handy.core.prompts import gateway as prompts_gateway
from print_handy.core.slice_refusal import SliceRefusal
from print_handy.intake import fit_flow as intake_fit_flow
from print_handy.jobs import common as jobs_common
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from print_handy.launch import gates as launch_gates
from print_handy.runtime import _config as runtime_config
from print_handy.runtime import discord_print_summary as print_summary, print_next
from tests.bound_names import setattr_bound
from tests.corpus.make_models import box, write_3mf

REAL = os.environ.get("PRINT_HANDY_REAL_SLICER") == "1"
pytestmark = pytest.mark.skipif(
    not REAL,
    reason="set PRINT_HANDY_REAL_SLICER=1 to run real-Orca Phase 6 link intake CI",
)

ROOT = Path(__file__).resolve().parents[2]
WORK = settings.ROOT / ".slicer-work"
STATE_FIXTURE = ROOT / "tests" / "pipeline" / "fixtures" / "printer_hardware.json"
LINK_URL = "https://makerworld.com/en/models/900101-phase6-fixture#profileId-900201"
SINGLE_LINK_URL = "https://makerworld.com/en/models/900102-phase6-single#profileId-900203"


def _ad5x_state(moonraker_url=None):
    st = copy.deepcopy(json.loads(STATE_FIXTURE.read_text(encoding="utf-8")))
    if moonraker_url:
        st["moonraker_url"] = moonraker_url
    return st


def _start_stub_moonraker():
    """Local loopback Moonraker HTTP stub so heavy_worker verify_gcode passes offline."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/printer/objects/query?configfile=settings"):
                code, body = 200, {
                    "result": {
                        "status": {
                            "configfile": {
                                "settings": {
                                    "extruder": {"nozzle_diameter": 0.4},
                                    "probe": {"z_offset": 0.025},
                                }
                            }
                        }
                    }
                }
            elif self.path.startswith("/printer/objects/query?save_variables"):
                code, body = 200, {
                    "result": {
                        "status": {
                            "save_variables": {
                                "variables": {"display_off": 0, "use_trash_on_print": 1}
                            }
                        }
                    }
                }
            elif self.path.startswith("/server/files/config/Adventurer5M.json"):
                code, body = 200, {"leftExtruderOffset": {"zProbeOffset": 0.025}}
            elif self.path.startswith("/server/spoolman/spool_id"):
                code, body = 200, {"result": {"spool_id": 10}}
            else:
                code, body = 404, {"error": "not found"}
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _build_two_plate_two_color_3mf(path):
    """Build a redistributable CC0 2-plate, 2-color 3MF fixture under the checkout work dir."""
    write_3mf(
        path,
        shapes=[
            ("WhiteCap", 1, box(20, 20, 8), (40, 40)),
            ("BlackBase", 2, box(20, 20, 8), (90, 40)),
            ("Plate2Part", 1, box(20, 20, 8), (50, 50)),
        ],
        plates=[("Plate 1", [0, 1]), ("Plate 2", [2])],
        palette=[("#FFFFFF", "PLA"), ("#000000", "PLA")],
    )
    return Path(path)


def _build_single_plate_single_color_3mf(path):
    """Build a redistributable CC0 1-plate, 1-color 3MF fixture for copy-count & approval tests."""
    write_3mf(
        path,
        shapes=[("SingleBox", 1, box(20, 20, 8), (50, 50))],
        plates=[("Plate 1", [0])],
        palette=[("#FFFFFF", "PLA")],
    )
    return Path(path)


class _PolicyAdapter:
    """Scripted chat adapter selecting choices by prefix without disabling fit/progress checks."""

    def __init__(self, rules):
        self.rules = list(rules)
        self.questions = []
        self.sent = []
        self.message_edits = []

    def _pick(self, choices):
        for target in self.rules:
            for choice in choices:
                if choice.startswith(target) or target.casefold() in choice.casefold():
                    return choice
        return choices[-1]

    async def send_clarify(self, **kw):
        self.questions.append(kw)
        if kw["choices"] == ["Stop"]:
            return S(success=True, message_id=f"q-{len(self.questions)}")
        chosen = self._pick(kw["choices"])
        prompts_gateway().resolve_gateway_clarify(kw["clarify_id"], chosen)
        return S(success=True, message_id=f"q-{len(self.questions)}")

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return S(success=True, message_id=f"m-{len(self.sent)}")

    async def edit_message(self, chat_id, message_id, content, metadata=None):
        self.message_edits.append((chat_id, message_id, content))
        return S(success=True, message_id=message_id)


@pytest.fixture
def phase6_env(monkeypatch):
    """Isolated real-Orca workspace under WORK with cached MakerWorld inventory + zero network calls."""
    WORK.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        root = Path(tmp)
        archive = root / "archive"
        cache = root / "cache"
        receipts = root / "receipts"
        archive.mkdir(parents=True, exist_ok=True)
        cache.mkdir(parents=True, exist_ok=True)
        receipts.mkdir(parents=True, exist_ok=True)

        src = _build_two_plate_two_color_3mf(root / "cached" / "phase6_fixture.3mf")
        prior = archive / "prior-cached" / "JOB.json"
        prior.parent.mkdir(parents=True, exist_ok=True)
        prior.write_text(json.dumps({
            "site": "makerworld",
            "model_id": "900101",
            "slug": "phase6-fixture",
            "title": "Phase 6 Fixture",
            "sources": [
                {"instance_id": 900201, "title": "Linked 2-plate profile"},
                {"instance_id": 900202, "title": "Other profile"},
            ],
            "selected_source": {"instance_id": 900201, "title": "Linked 2-plate profile"},
            "downloaded_file": str(src),
        }), encoding="utf-8")

        single_src = _build_single_plate_single_color_3mf(root / "cached" / "phase6_single.3mf")
        prior_single = archive / "prior-cached-single" / "JOB.json"
        prior_single.parent.mkdir(parents=True, exist_ok=True)
        prior_single.write_text(json.dumps({
            "site": "makerworld",
            "model_id": "900102",
            "slug": "phase6-single",
            "title": "Phase 6 Single",
            "sources": [{"instance_id": 900203, "title": "Single-plate single-color profile"}],
            "selected_source": {"instance_id": 900203, "title": "Single-plate single-color profile"},
            "downloaded_file": str(single_src),
        }), encoding="utf-8")

        moonraker_server, moonraker_url = _start_stub_moonraker()
        try:
            state_home = root / "state_home"
            hw = state_home / "state" / "printers" / "flashforge-ad5x" / "printer_hardware.json"
            hw.parent.mkdir(parents=True, exist_ok=True)
            hw.write_text(json.dumps(_ad5x_state(moonraker_url)), encoding="utf-8")
            monkeypatch.setenv("PRINT_HANDY__PATHS__STATE_HOME", str(state_home))
            monkeypatch.setenv("PRINT_HANDY__SERVICES__MOONRAKER_URL", moonraker_url)
            monkeypatch.setattr(printer_state, "STATE_ROOT", state_home / "state")
            monkeypatch.setattr(
                runtime_config,
                "_override",
                settings.load(
                    local=False,
                    environ={
                        "PRINT_HANDY__PATHS__STATE_HOME": str(state_home),
                        "PRINT_HANDY__SERVICES__MOONRAKER_URL": moonraker_url,
                    },
                ),
            )
            setattr_bound(monkeypatch, jobs_common, "ARCHIVE", archive)
            monkeypatch.setattr(print_summary, "ARCHIVE", archive)
            monkeypatch.setattr(runtime_config, "cache_dir", lambda: cache)
            monkeypatch.setattr(printer_state, "load", lambda *_a, **_k: _ad5x_state(moonraker_url))
            monkeypatch.setattr(printer_state, "check", lambda *_a, **_k: (True, [], {}))
            monkeypatch.setattr(orca_adapter, "orca_plate_capacity", lambda *_a, **_k: 2)

            def _forbid_network(*_a, **_k):
                raise AssertionError("cached MakerWorld replay must make zero network calls")

            monkeypatch.setattr(jobs_sources, "request_json", _forbid_network)

            starts = []

            async def _stub_start(target):
                starts.append(target)
                return False, "REFUSED: offline phase6 test stub. Nothing uploaded or started."

            monkeypatch.setattr(print_next, "start", _stub_start)
            yield S(
                root=root,
                archive=archive,
                receipts=receipts,
                src=src,
                starts=starts,
                moonraker_url=moonraker_url,
            )
        finally:
            moonraker_server.shutdown()
            moonraker_server.server_close()


def _run_cached_link(
    phase6_env, *, mid, text_suffix=" print plate 1", receipt_dir=None, rules=None, link_url=LINK_URL,
):
    target_receipts = receipt_dir or phase6_env.receipts
    target_receipts.mkdir(parents=True, exist_ok=True)
    # Use defaults: Use these colors -> Slice and Download -> Done, don't print
    adapter = _PolicyAdapter(rules or ["Use these colors", "Same colors as last time", "Slice and Download", "Done, don't print"])
    event = S(
        source=S(chat_id="c1", thread_id=None, user_id="u-owner"),
        message_id=mid,
        text=link_url + text_suffix,
    )
    asyncio.run(prepared_intake.prepare_link(event, adapter, _ad5x_state(phase6_env.moonraker_url), target_receipts, timeout=1))
    receipt = json.loads(next(target_receipts.glob("*.json")).read_text(encoding="utf-8"))
    job = json.loads(Path(receipt["job_json"]).read_text(encoding="utf-8"))
    return adapter, receipt, job


def test_phase6_linked_profile_and_plate_real_orca(phase6_env):
    """Linked profileId and plate selection reach the real Orca slice with zero network calls."""
    adapter, receipt, job = _run_cached_link(phase6_env, mid="p6-profile-plate")
    assert job["selected_source"]["instance_id"] == 900201
    assert job["selected_plates"] == ["1"]
    assert not any("print profiles" in q["question"] for q in adapter.questions)
    assert receipt["status"] == "SLICED_NOT_STARTED"
    assert phase6_env.starts == []


def test_phase6_stable_color_mapping_across_two_runs_real_orca(phase6_env):
    """Two cached runs of the same 2-plate, 2-color project produce identical color decisions."""
    _, _, job1 = _run_cached_link(phase6_env, mid="p6-run1", receipt_dir=phase6_env.root / "r1")
    _, _, job2 = _run_cached_link(phase6_env, mid="p6-run2", receipt_dir=phase6_env.root / "r2")
    assert job1["color_decisions"] == job2["color_decisions"]
    assert jobs_slice.decisions_digest(job1["color_decisions"]) == jobs_slice.decisions_digest(
        job2["color_decisions"]
    )
    assert job1["color_decisions"]["mode"] == "per_part"


def test_phase6_verified_artifact_hash_real_orca(phase6_env):
    """Real Orca produces a verified artifact whose SHA-256 matches the bound JOB record."""
    _, _, job = _run_cached_link(phase6_env, mid="p6-artifact-hash")
    assert job["gcode_verified"] is True
    gcode = Path(job["gcode"])
    assert gcode.is_file()
    digest = hashlib.sha256(gcode.read_bytes()).hexdigest()
    stored_hash = job["artifact_binding"]["gcode_sha256"]
    if isinstance(stored_hash, dict):
        assert digest in stored_hash.values()
    else:
        assert stored_hash == digest
    text = gcode.read_text(errors="replace")
    assert "OrcaSlicer" in text
    prov = job.get("provenance") or ((job.get("artifacts") or [{}])[0].get("provenance") or {})
    tool_mapping = job.get("tool_mapping") or prov.get("tool_mapping") or {}
    tool_slots = {
        int(str(tool).lstrip("T")): int(slot)
        for tool, slot in tool_mapping.items()
    }
    assert tool_slots, f"expected non-empty tool_mapping in job/provenance: {sorted(job)} / {sorted(prov)}"
    filament_paths = [
        p for p in (prov.get("config_sha256") or {})
        if Path(p).is_file() and "filament" in Path(p).name.lower()
    ]
    printer = printers.get("flashforge.ad5x")
    post = slice_guard.post_slice(
        gcode,
        tool_slots=tool_slots,
        filament_slots=int(printer.slot_count),
        templates=printer.templates_dir(),
        profile_paths=filament_paths,
        envelope=printer.motion_envelope_mm,
    )
    assert post.status != "blocked", post.blocked
    assert post.blocked == []


def test_phase6_forced_refusal_exact_failure_facts(phase6_env):
    """A forced slice refusal reports exact typed failure facts and non-retryable plain cause."""
    bad = phase6_env.root / "notes.txt"
    bad.write_bytes(b"not a valid 3mf or geometry")
    job_dir = phase6_env.archive / "forced-refusal"
    job_dir.mkdir(parents=True, exist_ok=True)
    jp = job_dir / "JOB.json"
    jp.write_text(json.dumps({
        "downloaded_file": str(bad),
        "printer_model": "flashforge.ad5x",
        "audit": {"plates": 1},
    }), encoding="utf-8")
    with pytest.raises(SliceRefusal) as caught:
        jobs_slice._slice_job(jp)
    explained = slice_failure.explain(caught.value)
    rep = slice_failure.report(caught.value)
    assert caught.value.diagnostic_category == "configuration"
    assert "only STL/3MF can be sliced" in str(caught.value)
    assert explained.retryable is False
    assert explained.stage == "slice"
    assert explained.category == diagnostics.Category.CONFIGURATION
    assert explained.plain == caught.value.plain and explained.plain
    assert explained.next_step == caught.value.next_step and explained.next_step
    assert rep.retryable is False
    assert rep.stage == "slice"
    assert rep.cause == caught.value.plain


def test_phase6_progress_timers_stop_after_terminal_and_cancel(monkeypatch):
    """Injected-clock FitStatus progress timer stops cleanly on finish and cancellation."""
    monkeypatch.setattr(intake_fit_flow, "FIT_HEARTBEAT_S", 0.01)
    monkeypatch.setattr(intake_fit_flow, "FIT_QUIET_S", 0.0)
    clock = type("_C", (), {"now": 50.0, "__call__": lambda self: self.now})()
    adapter = _PolicyAdapter([])
    src = S(chat_id="c1", thread_id=None, user_id="u-owner")

    async def main():
        status = intake_fit_flow.FitStatus(adapter, src, {}, clock=clock)

        async def work():
            await asyncio.sleep(0.025)
            clock.now += 15
            return "ok"

        assert await status.run("checking plate", work()) == "ok"
        await status.finish("ok")
        settled = (len(adapter.sent), len(adapter.message_edits))
        await asyncio.sleep(0.05)
        assert (len(adapter.sent), len(adapter.message_edits)) == settled

        cancel_adapter = _PolicyAdapter([])
        cancel_status = intake_fit_flow.FitStatus(cancel_adapter, src, {}, clock=clock)

        async def cancelled_work():
            await asyncio.Event().wait()

        task = asyncio.create_task(cancel_status.run("checking plate", cancelled_work()))
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await cancel_status.finish("cancelled")
        cancel_settled = (len(cancel_adapter.sent), len(cancel_adapter.message_edits))
        await asyncio.sleep(0.05)
        assert (len(cancel_adapter.sent), len(cancel_adapter.message_edits)) == cancel_settled

    asyncio.run(main())


def test_phase6_authorization_boundary_requires_owner_approval(phase6_env):
    """No print starts without owner approval, and typed replies from another user are rejected."""
    _adapter, receipt, _job = _run_cached_link(phase6_env, mid="p6-auth-boundary")
    assert phase6_env.starts == []
    assert receipt.get("started") is not True

    owner = S(chat_id="c1", thread_id=None, user_id="u-owner")
    intruder = S(chat_id="c1", thread_id=None, user_id="u-intruder")
    cid = "p6-owner-cid"
    prompts_gateway().register(cid, "p6-owner-key", "Slice and print now?", ["Slice and print now", "Cancel"], approval=True)
    link_intake._typed_prompts[("c1", "", "u-owner", "p6-owner-key")] = (cid, lambda text: text)
    try:
        assert link_intake.typed_reply(intruder, "Slice and print now") is None
        assert prompts_gateway().is_open(cid) is True
        assert link_intake.typed_reply(owner, "Slice and print now") == ""
        assert prompts_gateway().wait_for_response(cid, 0.01) == "Slice and print now"
    finally:
        link_intake._typed_prompts.pop(("c1", "", "u-owner", "p6-owner-key"), None)
        prompts_gateway().cancel_session("p6-owner-key")


def test_phase6_approval_exact_plates_artifact_stage_and_quantity_scope(phase6_env):
    """Approval flow pins plate, artifact hash, stage, quantity scope, and rejects stale artifacts."""
    # Per-part multicolor job narrows extra copies to 1 on one plate (#37).
    adapter_mc, receipt_mc, job_mc = _run_cached_link(
        phase6_env,
        mid="p6-scope-mc",
        receipt_dir=phase6_env.root / "r-mc",
    )
    assert job_mc["selected_plates"] == ["1"]
    assert int(job_mc.get("copies", 1)) == 1
    assert jobs_slice.copies_supported(job_mc) is False
    assert any(
        "Extra copies only work for jobs that print on one plate in one color" in msg
        for msg in adapter_mc.sent
    )
    assert receipt_mc["slice_approval"]["stage"] == "slice"
    assert receipt_mc["slice_approval"]["selected_plates"] == job_mc["selected_plates"] == ["1"]
    assert receipt_mc["slice_approval"]["recipe_sha256"] == job_mc["artifact_binding"]["recipe_sha256"]
    assert "bed_clear_approval" not in receipt_mc
    assert receipt_mc["status"] == "SLICED_NOT_STARTED"

    # 1-plate, 1-color job supports 2 copies and drives "Slice and print now" through approval -> print_next.start.
    adapter, receipt, job = _run_cached_link(
        phase6_env,
        mid="p6-approval-scope",
        link_url=SINGLE_LINK_URL,
        text_suffix="",
        receipt_dir=phase6_env.root / "r-print",
        rules=["slot 1", "white", "Two copies", "Slice and print now"],
    )
    ready_q = next(q for q in adapter.questions if q["question"].startswith("Ready to slice"))
    assert "2 copies" in ready_q["question"]
    assert int(job["copies"]) == 2
    assert jobs_slice.copies_supported(job) is True
    assert receipt["slice_approval"]["intake_id"] == job["intake_id"]
    assert receipt["slice_approval"]["source_sha256"] == job["artifact_binding"]["source_sha256"]
    assert receipt["slice_approval"]["stage"] == "slice"
    assert receipt["slice_approval"]["selected_plates"] == ["1"]
    assert receipt["slice_approval"]["recipe_sha256"] == job["artifact_binding"]["recipe_sha256"]
    assert receipt["status"] == "START_REFUSED"
    assert receipt["bed_clear_approval"]["stage"] == "start"
    assert receipt["bed_clear_approval"]["part_id"] == "plate1"
    assert receipt["bed_clear_approval"]["selected_plates"] == ["1"]
    assert receipt["bed_clear_approval"]["gcode_sha256"] == job["artifact_binding"]["gcode_sha256"]
    assert len(phase6_env.starts) == 1
    assert phase6_env.starts[0]["stage"] == "start"
    assert phase6_env.starts[0]["part_id"] == receipt["bed_clear_approval"]["part_id"] == "plate1"
    assert phase6_env.starts[0]["selected_plates"] == receipt["bed_clear_approval"]["selected_plates"] == ["1"]
    assert phase6_env.starts[0]["gcode_sha256"] == receipt["bed_clear_approval"]["gcode_sha256"] == job["artifact_binding"]["gcode_sha256"]

    gcode = Path(job["gcode"])
    assert gcode.is_file()
    gcode.write_text(gcode.read_text(encoding="utf-8", errors="replace") + "\n; tampered\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="stale color artifact"):
        launch_gates.require_current_artifact(job, gcode)
