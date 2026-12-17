"""Tests for shared-channel parallel status reads and link prefetch (#2164)."""
from __future__ import annotations

import asyncio
import copy
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy import settings
from print_handy.bot import runtime
from print_handy.core import (
    orca_adapter,
    prompts,
    site_accounts,
    source_colors,
    support_clearance,
)
from print_handy.jobs import audit as jobs_audit
from print_handy.jobs import common as jobs_common
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from print_handy.runtime import _config, print_control
from tests.bound_names import setattr_bound
from tests.handler_namespace import plugin

OPERATOR = "200000000000000002"
HOME = "100000000000000001"
GARAGE = "flashforge-ad5x"
WORKSHOP = "workshop-ad5x"
LINK = "https://www.printables.com/model/123456-shared-prefetch-test"


@pytest.fixture
def two_printers(tmp_path, monkeypatch):
    data = copy.deepcopy(_config.cfg())
    base = copy.deepcopy(data["printers"][0])
    garage = {**base, "id": GARAGE, "name": "Garage AD5X", "chat_id": ""}
    workshop = {**base, "id": WORKSHOP, "name": "Workshop AD5X", "chat_id": HOME}
    data["printers"] = [garage, workshop]
    monkeypatch.setattr(_config, "_override", data)
    # The intake stamps the picked printer on the job through settings.by_id,
    # which reads the settings override rather than the runtime one.
    monkeypatch.setattr(settings, "_override", data)
    monkeypatch.setattr(_config, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(_config, "cache_dir", lambda: tmp_path / "cache")
    setattr_bound(monkeypatch, jobs_common, "ARCHIVE", tmp_path / "archive")
    return tmp_path


class _SharedGateway:
    def __init__(self, adapter):
        self._adapter = adapter

    def _is_user_authorized_for_source(self, source):
        return str(source.chat_id) == HOME

    def _delivery_adapter_for(self, source):
        return self._adapter

    def _session_key_for_source(self, source):
        return f"{source.chat_id}:{source.user_id}"

    def shared_printer_ids_for(self, source):
        return [GARAGE, WORKSHOP]


def _shared_event(text=LINK, message_id="m-2164"):
    source = runtime.make_source(
        OPERATOR, HOME, platform_name="discord", shared_printer_ids=[GARAGE, WORKSHOP]
    )
    return S(source=source, text=text, internal=False, metadata={}, media_urls=[], message_id=message_id)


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


def test_candidate_statuses_reads_two_printers_in_parallel(two_printers, monkeypatch):
    # Both reads must be inside status() at the same moment to pass the
    # barrier. A sequential reader leaves the first read alone at the barrier,
    # which then breaks and fails the assertion below.
    barrier = threading.Barrier(2, timeout=3.0)
    seen = []
    overlapped = []

    def fake_status(**kwargs):
        pid = kwargs.get("printer_id") or GARAGE
        seen.append(pid)
        try:
            barrier.wait()
            overlapped.append(pid)
        except threading.BrokenBarrierError:
            pass
        if pid == WORKSHOP:
            raise TimeoutError("printer offline")
        return {"state": "printing", "filename": "bench.gcode"}

    monkeypatch.setattr(print_control, "status", fake_status)
    monkeypatch.setattr(jobs_sources, "inventory_for_url", lambda url: {
        "site": "printables", "slug": "test", "title": "Test", "sources": []
    })

    questions = []

    class _Adapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, chat_id, question, choices, clarify_id=None, session_key=None, metadata=None):
            questions.append((question, list(choices)))
            prompts.resolve_gateway_clarify(clarify_id, prompts.CANCELLED)
            return S(success=True)

    out = asyncio.run(plugin.model_link_dispatch(_shared_event(), _SharedGateway(_Adapter())))
    assert out == {"action": "skip", "reason": "shared channel: no printer chosen for intake"}
    assert sorted(seen) == sorted([GARAGE, WORKSHOP])
    assert sorted(overlapped) == sorted([GARAGE, WORKSHOP]), "status reads did not overlap"
    assert not barrier.broken
    # The unreachable printer stays in the picker with no status suffix, as
    # before; the reachable one keeps its busy label.
    assert [choices for _q, choices in questions] == [
        ["Garage AD5X \u2014 printing bench.gcode", "Workshop AD5X"]
    ]


def test_shared_channel_link_prefetches_before_pick_and_reuses_file_and_audit(two_printers, monkeypatch):
    tmp_path = two_printers
    src_3mf = _tiny_3mf(tmp_path / "fixture.3mf")
    counts = {"inventory": 0, "download": 0, "audit": 0}
    audit_ready = threading.Event()

    def fake_inventory(url):
        counts["inventory"] += 1
        return {
            "site": "printables",
            "slug": "shared-prefetch",
            "title": "Shared Prefetch",
            "sources": [{"id": 1, "name": "fixture.3mf", "kind": "3mfs"}],
        }

    def fake_download(job, chosen, dest):
        counts["download"] += 1
        target_dir = Path(dest)
        target_dir.mkdir(parents=True, exist_ok=True)
        out = target_dir / "fixture.3mf"
        out.write_bytes(src_3mf.read_bytes())
        return str(out)

    def fake_audit(path, printer_model=None, checked_sha256=None):
        counts["audit"] += 1
        manifest = source_colors.inventory(path, checked_sha256=checked_sha256)
        audit_ready.set()
        return {"plates": 1, "color_manifest": manifest}

    monkeypatch.setattr(print_control, "status", lambda **kw: {"state": "standby"})
    monkeypatch.setattr("print_handy.core.printer_state.load", lambda **kw: _printer_state())
    monkeypatch.setattr(jobs_sources, "inventory_for_url", fake_inventory)
    monkeypatch.setattr(jobs_sources, "download_for_site", fake_download)
    setattr_bound(monkeypatch, jobs_audit, "audit", fake_audit)
    monkeypatch.setattr(support_clearance, "safe_analyze", lambda path, **kw: {"ok": True})
    monkeypatch.setattr(orca_adapter, "orca_plate_capacity", lambda path, st, **kw: 1)

    cache_entries_before_pick = []
    questions = []

    class _Adapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, chat_id, question, choices, clarify_id=None, session_key=None, metadata=None):
            questions.append((question, list(choices)))
            if question == "Which printer should I print this on?":
                # Wait until background prefetch has downloaded and audited before answering picker.
                for _ in range(300):
                    if audit_ready.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert audit_ready.is_set(), "prefetch did not complete download and audit while picker was open"
                cache_entries_before_pick.extend((tmp_path / "cache").rglob("*.json"))
                pick = next(c for c in choices if c.startswith("Workshop AD5X"))
                prompts.resolve_gateway_clarify(clarify_id, pick)
            else:
                prompts.resolve_gateway_clarify(clarify_id, prompts.CANCELLED)
            return S(success=True)

    out = asyncio.run(plugin.model_link_dispatch(_shared_event(), _SharedGateway(_Adapter())))
    assert out["action"] == "skip"
    assert counts == {"inventory": 1, "download": 1, "audit": 1}
    assert cache_entries_before_pick == []
    assert list((tmp_path / "cache" / "intake-inspections").rglob("*.json")), "expected printer-scoped cache after pick"
    assert not list((tmp_path / "state" / "model-link-intakes").glob("link-prefetch-*"))


def test_canceling_picker_cleans_up_prefetch_and_never_uploads_or_slices(two_printers, monkeypatch):
    tmp_path = two_printers
    src_3mf = _tiny_3mf(tmp_path / "fixture.3mf")
    download_ready = threading.Event()
    sliced = []

    def fake_inventory(url):
        return {
            "site": "printables",
            "slug": "cancel-prefetch",
            "title": "Cancel Prefetch",
            "sources": [{"id": 1, "name": "fixture.3mf", "kind": "3mfs"}],
        }

    def fake_download(job, chosen, dest):
        target_dir = Path(dest)
        target_dir.mkdir(parents=True, exist_ok=True)
        out = target_dir / "fixture.3mf"
        out.write_bytes(src_3mf.read_bytes())
        download_ready.set()
        return str(out)

    monkeypatch.setattr(print_control, "status", lambda **kw: {"state": "standby"})
    monkeypatch.setattr(jobs_sources, "inventory_for_url", fake_inventory)
    monkeypatch.setattr(jobs_sources, "download_for_site", fake_download)
    setattr_bound(monkeypatch, jobs_audit, "audit", lambda path, **kw: {"plates": 1})
    setattr_bound(monkeypatch, jobs_slice, "slice_job", lambda *a, **k: sliced.append(a))

    saw_scratch_during_picker = []

    class _Adapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, chat_id, question, choices, clarify_id=None, session_key=None, metadata=None):
            for _ in range(300):
                if download_ready.is_set():
                    break
                await asyncio.sleep(0.01)
            assert download_ready.is_set()
            saw_scratch_during_picker.extend((tmp_path / "state" / "model-link-intakes").glob("link-prefetch-*"))
            prompts.resolve_gateway_clarify(clarify_id, prompts.CANCELLED)
            return S(success=True)

    out = asyncio.run(plugin.model_link_dispatch(_shared_event(), _SharedGateway(_Adapter())))
    assert out == {"action": "skip", "reason": "shared channel: no printer chosen for intake"}
    assert saw_scratch_during_picker, "prefetch scratch folder should exist while picker was open"
    assert not list((tmp_path / "state" / "model-link-intakes").glob("link-prefetch-*"))
    assert not list((tmp_path / "archive").rglob("JOB.json"))
    assert sliced == []


def test_login_needed_site_asks_only_after_printer_pick(two_printers, monkeypatch):
    login_attempted = threading.Event()
    logged_in = {"ok": False}

    def fake_inventory(url):
        if not logged_in["ok"]:
            login_attempted.set()
            raise site_accounts.SiteLoginNeeded("makerworld", "missing", "MakerWorld needs a saved login")
        return {
            "site": "makerworld",
            "slug": "login-test",
            "title": "Login Test",
            "sources": [{"id": 1, "name": "fixture.3mf", "kind": "3mfs"}],
        }

    monkeypatch.setattr(print_control, "status", lambda **kw: {"state": "standby"})
    monkeypatch.setattr("print_handy.core.printer_state.load", lambda **kw: _printer_state())
    monkeypatch.setattr(jobs_sources, "inventory_for_url", fake_inventory)
    monkeypatch.setattr(jobs_sources, "download_for_site", lambda *a, **k: pytest.fail("should not download before connect"))

    asked = []

    class _Adapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return S(success=True)

        async def send_clarify(self, chat_id, question, choices, clarify_id=None, session_key=None, metadata=None):
            asked.append(question)
            if question == "Which printer should I print this on?":
                for _ in range(300):
                    if login_attempted.is_set():
                        break
                    await asyncio.sleep(0.01)
                assert login_attempted.is_set()
                pick = next(c for c in choices if c.startswith("Workshop AD5X"))
                prompts.resolve_gateway_clarify(clarify_id, pick)
            else:
                prompts.resolve_gateway_clarify(clarify_id, "Cancel")
            return S(success=True)

    out = asyncio.run(
        plugin.model_link_dispatch(
            _shared_event("https://makerworld.com/en/models/123456-login-test"),
            _SharedGateway(_Adapter()),
        )
    )
    assert out["action"] == "skip"
    assert asked[0] == "Which printer should I print this on?"
    assert len(asked) >= 2 and "MakerWorld needs you to be signed in" in asked[1]
