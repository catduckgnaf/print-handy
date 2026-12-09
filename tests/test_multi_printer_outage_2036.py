"""Issue #2036 criterion 3: an unreachable or removed printer leaves the rest
of a three or four printer roster alone, and nothing addressed to a missing
printer falls back to another one.

Every test drives a production entry point: the Web UI server over HTTP,
the readiness and listener-health aggregations, the outage tick, print-now,
the /print-next start and the alert buttons. Offline only: every HTTP read goes through a
fake urlopen keyed by host, and no printer or chat service is contacted.
"""
import asyncio
import hashlib
import http.client
import io
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import pytest

from print_handy import healthcheck, settings, supervisor_state
from print_handy.bot import outage_alert
from print_handy.core import launch_state, model_job
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import print_alert_buttons, print_next, spool_sync
from print_handy.webui import server
from tests.test_per_printer_state import _make_job, _spool_client, _MR, moonraker  # noqa: F401
from tests.test_webui_status import FAKE_SNAPSHOT

TOKEN = "test-token-2036"
AUTH = {server.TOKEN_HEADER: TOKEN}

ENTRIES = {
    "p1": "flashforge.ad5x",
    "p2": "flashforge.ad5x",
    "p3": "klipper.generic",
    "p4": "snapmaker.u1",
}


def roster_yaml(ids):
    lines = ["printers:"]
    for pid in ids:
        lines += [f"  - id: {pid}", f"    model: {ENTRIES[pid]}",
                  f"    moonraker_url: http://{pid}.test:7125"]
    return "\n".join(lines) + "\n"


def load(tmp, ids=("p1", "p2", "p3", "p4"), extra=""):
    local = Path(tmp) / f"local-{len(ids)}.yaml"
    local.write_text(f"paths:\n  state_home: {tmp}/hermes\n  archive: {tmp}/archive\n"
                     "webui:\n  enabled: true\n  port: 8765\n  controls_enabled: true\n"
                     + roster_yaml(ids) + extra)
    return settings.load(local=local, environ={})


STANDBY = {"result": {"status": {
    "print_stats": {"state": "standby", "filename": ""},
    "extruder": {"temperature": 25.0, "target": 0.0},
    "heater_bed": {"temperature": 24.0, "target": 0.0}}}}


class Network:
    """A fake urlopen: healthy printers answer standby, dead ones fail like the real thing."""

    def __init__(self):
        self.refused, self.timeout, self.hung = set(), set(), {}
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, request, timeout=None, **_kw):
        url = request.full_url if isinstance(request, urllib.request.Request) else str(request)
        host = urllib.request.urlparse(url).hostname or ""
        pid = host.split(".")[0] if host.endswith(".test") else ""
        with self.lock:
            self.calls.append(pid or host)
        if pid in self.hung:
            entered, release = self.hung[pid]
            entered.set()
            release.wait(10)
            raise TimeoutError("timed out")
        if pid in self.refused:
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        if pid in self.timeout:
            raise TimeoutError("timed out")
        if pid not in ENTRIES:
            raise urllib.error.URLError("offline test host")
        body = STANDBY if "/printer/objects/query" in url else {"result": {}}
        return io.BytesIO(json.dumps(body).encode())


@pytest.fixture
def net(monkeypatch):
    fake = Network()
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return fake


@pytest.fixture
def roster(tmp_path, monkeypatch):
    """The 4-printer roster installed as this process's settings, with per-printer launch databases."""
    monkeypatch.delenv("PRINT_HANDY_LAUNCH_DB", raising=False)
    data = load(tmp_path)
    settings.set_override(data)
    yield data
    settings.set_override(None)


def serve(data, **kw):
    kw.setdefault("snapshot_func", lambda: FAKE_SNAPSHOT)
    httpd = server.make_server(data, environ={"WEBUI_ACCESS_TOKEN": TOKEN}, port=0, **kw)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1]


def call(port, method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        headers = dict(AUTH)
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, response.read().decode()
    finally:
        conn.close()


def get_json(port, path):
    code, body = call(port, "GET", path)
    return code, json.loads(body)


def down_entries(state_dir):
    """The printers the outage state still holds as down."""
    return {pid for pid, entry in outage_alert.load(state_dir).items() if isinstance(entry, dict)}


# ------------------------------------------------- one printer unreachable

def test_one_dead_printer_leaves_the_others_status_unchanged(tmp_path, net):
    data = load(tmp_path)
    httpd, port = serve(data)
    try:
        healthy = {pid: get_json(port, f"/api/printers/{pid}/status") for pid in ENTRIES}
        assert {pid: body["status"]["state"] for pid, (_c, body) in healthy.items()} == \
            dict.fromkeys(ENTRIES, "standby")
        net.refused.add("p3")
        net.timeout.add("p4")
        started = time.monotonic()
        outage = {pid: get_json(port, f"/api/printers/{pid}/status") for pid in ENTRIES}
        assert time.monotonic() - started < 5
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert outage["p1"] == healthy["p1"]
    assert outage["p2"] == healthy["p2"]
    for pid, cause in (("p3", "Connection refused"), ("p4", "timed out")):
        code, body = outage[pid]
        assert code == 200 and body["id"] == pid
        assert body["status"]["state"] == "unavailable"
        assert cause in body["status"]["detail"]


def test_a_hung_printer_does_not_hold_up_another_printers_status(tmp_path, net):
    data = load(tmp_path)
    entered, release = threading.Event(), threading.Event()
    net.hung["p3"] = (entered, release)
    httpd, port = serve(data)
    stuck = {}
    worker = threading.Thread(target=lambda: stuck.update(r=get_json(port, "/api/printers/p3/status")))
    try:
        worker.start()
        assert entered.wait(5)
        started = time.monotonic()
        code, body = get_json(port, "/api/printers/p1/status")
        elapsed = time.monotonic() - started
        assert code == 200 and body["status"]["state"] == "standby"
        assert elapsed < 2, f"p1 waited {elapsed:.1f}s behind the hung p3"
    finally:
        release.set()
        worker.join(10)
        httpd.shutdown()
        httpd.server_close()
    assert stuck["r"][1]["status"]["state"] == "unavailable"


def test_status_page_renders_every_card_with_two_printers_dead(tmp_path, net):
    data = load(tmp_path)
    net.refused.add("p3")
    net.timeout.add("p4")
    httpd, port = serve(data, spools_view_func=lambda pid: (200, {"ok": True, "slots": [], "shelf": []}))
    try:
        code, page = call(port, "GET", "/")
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert code == 200
    assert page.count('">standby</span>') == 2
    assert page.count("dash-card dash-unavailable") == 2
    assert "could not reach this printer" in page
    # Each dead printer costs one read, not a retry loop.
    assert net.calls.count("p3") == 1 and net.calls.count("p4") == 1


def test_readiness_rows_for_healthy_printers_ignore_a_down_one(tmp_path, net):
    data = load(tmp_path)
    for pid in ("p1", "p2", "p3"):
        healthcheck.beat(data=data, printer_id=pid, printer_connected=True)
    httpd, port = serve(data, snapshot_func=None)
    try:
        _code, healthy = get_json(port, "/readyz")
        healthcheck.beat(data=data, printer_id="p3", printer_connected=False)
        code, outage = get_json(port, "/readyz")
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert set(outage["printers"]) == set(ENTRIES)
    assert outage["printers"]["p1"] == healthy["printers"]["p1"]
    assert outage["printers"]["p2"] == healthy["printers"]["p2"]
    assert outage["printers"]["p1"]["ok"] is True
    assert outage["printers"]["p3"] == {"ok": False, "detail": "listener running, printer not connected"}
    assert outage["printers"]["p4"]["ok"] is None  # no heartbeat yet: unknown, not down
    # Documented in docs/WEBUI.md: one printer known down makes the install not ready.
    assert code == 503 and outage["ready"] is False


def test_outage_alert_names_only_the_printer_whose_listener_is_down(tmp_path):
    data = load(tmp_path)
    state_dir = settings.state_dir(data)
    for pid in ("p1", "p2", "p4"):
        healthcheck.beat(data=data, printer_id=pid, printer_connected=True)
    stale = healthcheck.heartbeat_path(data, "p3")
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text(json.dumps({"time": time.time() - 3600, "runtime": "moonraker"}))
    statuses = healthcheck.listener_statuses(data)
    assert {pid: row["ok"] for pid, row in statuses.items()} == {
        "p1": True, "p2": True, "p3": False, "p4": True}
    sent = []
    now = time.time()
    outage_alert.tick(statuses, state_dir, lambda pid, text: sent.append((pid, text)) or True, now=now)
    messages = outage_alert.tick(statuses, state_dir,
                                 lambda pid, text: sent.append((pid, text)) or True,
                                 now=now + outage_alert.DOWN_AFTER_S + 1)
    assert [(pid, kind) for pid, kind, _t in messages] == [("p3", "down")]
    assert [pid for pid, _t in sent] == ["p3"]
    assert down_entries(state_dir) == {"p3"}


@pytest.mark.usefixtures("moonraker")
def test_print_now_starts_on_its_printer_while_another_is_unreachable(roster, tmp_path, net):
    net.refused.add("p3")
    # p3 went away mid-launch and left an uncertain lease in its own database.
    launch_state.acquire("p3", remote="p3.gcode").uncertain("printer stopped answering")
    jp, _g, _job = _make_job(tmp_path, "a", "p2")
    assert launch_print_now.print_now(jp)["started"] is True
    loads = {c.args[0] if c.args else c.kwargs.get("printer_id")
             for c in model_job.printer_state.load.call_args_list}
    assert loads == {"p2"}
    assert "p3" not in net.calls
    assert launch_state.held("p3")["phase"] == "uncertain"


# ------------------------------------------------- missing or removed target

@pytest.mark.usefixtures("moonraker")
def test_print_now_for_a_removed_printer_refuses_by_name(roster, tmp_path, net):
    jp, _g, _job = _make_job(tmp_path, "a", "gone")
    with pytest.raises(SystemExit, match="no printer with id 'gone' is configured. Nothing uploaded"):
        launch_print_now.print_now(jp)
    uploads = [c for c in model_job.subprocess.run.call_args_list
               if len(c.args[0]) >= 2 and c.args[0][1] == "upload"]
    assert uploads == []
    assert net.calls == []
    assert launch_state.pending() == []
    assert not list(settings.state_dir(roster).glob("printers/*/jobs.db"))
    assert "approvals" not in json.loads(jp.read_text())


def test_print_next_for_a_removed_printer_refuses_before_any_claim(roster, tmp_path, net):
    gcode = tmp_path / "plate_2.gcode"
    gcode.write_text("; plate 2\n")
    job_json = tmp_path / "JOB.json"
    job_json.write_text(json.dumps({"title": "Ghost", "gcode": str(gcode), "printer_id": "gone"}))
    target = {"plan_id": "ghost", "part_id": "tail", "copy": 1, "gcode": str(gcode),
              "gcode_sha256": hashlib.sha256(gcode.read_bytes()).hexdigest(),
              "job_json": str(job_json)}
    claims = tmp_path / "claims"
    with mock.patch("asyncio.create_subprocess_exec") as spawn:
        ok, detail = asyncio.run(print_next.start(target, claims_dir=claims))
    assert not ok
    assert "no printer with id 'gone' is configured" in detail
    assert "Nothing uploaded or started" in detail
    spawn.assert_not_called()
    assert not claims.exists()
    assert net.calls == []


def test_web_controls_for_a_removed_printer_are_refused_by_name(tmp_path, net):
    data = load(tmp_path, ids=("p1", "p2", "p3"))
    httpd, port = serve(data)
    try:
        status_code, status_body = get_json(port, "/api/printers/p4/status")
        control_code, control_body = call(port, "POST", "/api/printers/p4/pause", body="{}")
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status_code == 404
    assert status_body["reason"] == "no printer with id 'p4' is configured"
    assert control_code == 404
    assert "no printer with id 'p4' is configured" in control_body
    assert net.calls == []


def test_alert_buttons_for_a_removed_printer_refuse_by_name(roster, net):
    # An alert posted before its printer left the roster: every button names
    # that printer and sends nothing, to it or to the default printer.
    for action, kind in (("cancel", "paused"), ("resume", "paused"),
                         ("pause", "visual"), ("recover", "shutdown")):
        alert = {"kind": kind, "filename": "x.gcode", "printer_id": "gone"}
        reply = print_alert_buttons.handle_click(action, alert)
        assert "'gone'" in reply and "no longer configured" in reply, action
        assert "Nothing sent" in reply, action
    assert net.calls == []


# ------------------------------------------------- restart after a removal

def test_restart_with_a_removed_printers_state_on_disk(tmp_path, monkeypatch, net):
    monkeypatch.delenv("PRINT_HANDY_LAUNCH_DB", raising=False)
    before = load(tmp_path)
    state_dir = settings.state_dir(before)
    # p4's footprint while it was configured: a heartbeat, a spent restart
    # budget, a held launch, a loaded spool and an outage notice already sent.
    for pid in ENTRIES:
        healthcheck.beat(data=before, printer_id=pid, printer_connected=True)
    supervisor_state.write("p4", restarts=6, budget=5, window_s=600, exhausted=True, data=before)
    settings.set_override(before)
    try:
        launch_state.acquire("p4", remote="p4.gcode").uncertain("printer removed mid-launch")
    finally:
        settings.set_override(None)
    p4_record = settings.printer_state_dir("p4", before) / "printer_hardware.json"
    p4_record.write_text(json.dumps({"spool": {}, "filament_slots": {"1": {"spoolman_id": 7}}}))
    outage_alert.save(state_dir, {"p4": {"since": time.time() - 7200, "notified_at": time.time() - 7000}})

    # Restart with p4 removed from the roster.
    after = load(tmp_path, ids=("p1", "p2", "p3"))
    settings.set_override(after)
    try:
        statuses = healthcheck.listener_statuses(after)
        assert set(statuses) == {"p1", "p2", "p3"}
        assert all(row["ok"] for row in statuses.values())
        assert "p4" not in supervisor_state.read_all(after)
        sent = []
        messages = outage_alert.tick(statuses, state_dir,
                                     lambda pid, text: sent.append(pid) or True)
        assert messages == [] and sent == []  # no false "back up" for a printer that is gone
        assert down_entries(state_dir) == set()

        httpd, port = serve(after, snapshot_func=None)
        try:
            code, roster_body = get_json(port, "/api/printers")
            assert code == 200
            assert "p4" not in json.dumps(roster_body)
            code, ready = get_json(port, "/readyz")
            assert set(ready["printers"]) == {"p1", "p2", "p3"}
            assert all(row["ok"] for row in ready["printers"].values())
            code, body = get_json(port, "/api/printers/p4/status")
            assert code == 404 and "'p4'" in body["reason"]
        finally:
            httpd.shutdown()
            httpd.server_close()

        # The removed printer's held launch stays readable by its own id.
        assert launch_state.held("p4")["detail"] == "printer removed mid-launch"
        # Its loaded spool is named, not silently reassigned.
        p2_record = settings.printer_state_dir("p2", after) / "printer_hardware.json"
        p2_record.parent.mkdir(parents=True, exist_ok=True)
        p2_record.write_text(json.dumps({"spool": {}, "filament_slots": {}}))
        with pytest.raises(spool_sync.SpoolError, match="already loaded on p4"):
            spool_sync.bind_slot(1, 7, client=_spool_client, mr=_MR, state_path=p2_record,
                                 push_screen_update=False)
        # The remaining printers launch as before.
        launch_state.acquire("p2", remote="p2.gcode").release()
    finally:
        settings.set_override(None)
