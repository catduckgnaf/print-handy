"""Every supported backend through its real adapter, with only the wire simulated (#2230 section 7).

One roster holds a printer per vendor package. Status, upload, start, pause, resume and cancel go through
the adapter and client the service builds from settings; the fakes stand where the client opens a
connection (urlopen, the MQTT and FTPS factories, the SDCP socket). Each fake splits what it receives
into reads and writes, so a refused operation can be shown to have written nothing, and here nothing was
even read. No socket is opened and no printer is contacted.
"""
import asyncio
import json
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest import mock

import pytest

from print_handy import printer_control, printers, settings
from print_handy.core import model_job, printer_state
from print_handy.jobs import common as jobs_common
from print_handy.launch import print_now as launch_print_now
from print_handy.printers.bambulab import client as bambu_client
from print_handy.printers.elegoo_sdcp import client as sdcp_client
from print_handy.printers.flashforge_stock import client as stock_client
from print_handy.printers.octoprint import client as octo_client
from print_handy.printers.prusa import client as prusa_client
from print_handy.runtime import panic
from print_handy.webui import controls, status
from tests import roster_2230 as rosters
from tests.printers.test_bambu_print import FakeFTP, FakeMqtt, snapshot_script
from tests.printers.test_elegoo import FakeSdcpServer, FakeWs
from tests.printers.test_prusa import FakePrusaLink
from tests.test_per_printer_state import _make_job, moonraker as moonraker

LOAD_RECORD = printer_state.load
SECRETS = {"BAMBU_LAN_PASSWORD": "12345678", "PRUSA_LINK_API_KEY": "key", "OCTOPRINT_API_KEY": "key",
           "AD5X_SERIAL": "SN1", "AD5X_CHECK_CODE": "code"}
ADDRESS = {"moonraker": lambda pid: {"moonraker_url": rosters.url(pid)},
           "octoprint": lambda pid: {"octoprint_url": f"http://{rosters.host(pid)}"},
           "bambulab_lan": lambda pid: {"lan_host": rosters.host(pid), "lan_serial": "00M00A000000000"},
           "prusalink": lambda pid: {"link_host": rosters.host(pid)},
           "elegoo_sdcp": lambda pid: {"host": rosters.host(pid)},
           "flashforge_stock": lambda pid: {"host": rosters.host(pid)}}
# vendor package -> the model that stands for it. A vendor that is not here fails the coverage test.
MODELS = {"anycubic": "anycubic.kobra2", "bambulab": "bambulab.a1", "creality": "creality.k1",
          "elegoo": "elegoo.neptune4", "elegoo_sdcp": "elegoo_sdcp.centauricarbon",
          "flashforge": "flashforge.ad5x", "flashforge_forgex": "flashforge_forgex.ad5m",
          "flashforge_opencreator": "flashforge_opencreator.creator5",
          "flashforge_reforge": "flashforge_reforge.creator5", "flashforge_stock": "flashforge_stock.ad5x",
          "klipper": "klipper.generic", "octoprint": "octoprint.marlin", "prusa": "prusa.mk4s",
          "qidi": "qidi.q1pro", "snapmaker": "snapmaker.u1", "sovol": "sovol.sv08",
          "sovol_marlin": "sovol_marlin.sv06"}
CONNECTION = {vendor: printers.VENDORS[vendor].connection for vendor in MODELS}
MOONRAKER = sorted(vendor for vendor in MODELS if CONNECTION[vendor] == "moonraker")
FAMILIES = sorted(set(MODELS) - set(MOONRAKER))
SCRIPT = "M117 hello"
POWER = ("emergency_stop", "firmware_restart", "server_restart")


def pid_of(vendor):
    return vendor.replace("_", "-")


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """One printer per vendor package, installed as this process's settings."""
    entries = [{"id": pid_of(vendor), "name": vendor, "model": model, **ADDRESS[CONNECTION[vendor]](pid_of(vendor))}
               for vendor, model in MODELS.items()]
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    return rosters.install(monkeypatch, tmp_path, entries)


# ---------------------------------------------------------------- the wires

class Wire:
    """What one simulated printer received: ``reads`` and ``writes``, in order."""

    def __init__(self):
        self.reads, self.writes = [], []


class MoonrakerWire(Wire):
    def __init__(self, monkeypatch, host):
        super().__init__()
        self.machine = rosters.Fleet([host.split(".")[0]], filename="cube.gcode")
        monkeypatch.setattr(urllib.request, "urlopen", self)

    def __call__(self, request, *args, **kwargs):
        method = "GET" if isinstance(request, str) else request.get_method()
        (self.reads if method == "GET" else self.writes).append(self._name(request))
        return self.machine(request)

    @staticmethod
    def _name(request):
        path = urllib.request.urlparse(request if isinstance(request, str) else request.full_url).path
        body = None if isinstance(request, str) or not request.data else json.loads(request.data)
        return (path, body["script"]) if body else path

    def set_state(self, state):
        self.machine.state = dict.fromkeys(self.machine.state, state)


class OctoPrintWire(Wire):
    def __init__(self, monkeypatch, host):
        super().__init__()
        self.state, self.host = "standby", host
        monkeypatch.setattr(octo_client, "urlopen", self)

    def set_state(self, state):
        self.state = state

    def __call__(self, request, timeout=None):
        parts = urllib.request.urlparse(request.full_url)
        assert parts.hostname == self.host and request.headers["X-api-key"] == "key"
        if request.get_method() == "GET":
            self.reads.append(parts.path)
            flags = {"operational": True, "ready": self.state == "standby", "printing": self.state == "printing",
                     "paused": self.state == "paused"}
            reply = {"/api/printer": {"state": {"flags": flags}, "temperature": {}},
                     "/api/job": {"job": {"file": {"path": "cube.gcode"}}, "progress": {"completion": 10}}}
            return rosters.Reply(json.dumps(reply[parts.path]).encode())
        if parts.path == "/api/files/local":
            self.writes.append("upload")
            return rosters.Reply(b'{"files": {"local": {"origin": "local", "path": "cube.gcode"}}}')
        body = json.loads(request.data)
        self.writes.append((parts.path, body))
        if parts.path == "/api/files/local/cube.gcode":
            self.state = "printing"
        if parts.path == "/api/job":
            self.state = {"pause": "paused", "resume": "printing"}.get(body.get("action"), "standby")
        return rosters.Reply(b"{}")


class PrusaWire(Wire):
    def __init__(self, monkeypatch, host):
        super().__init__()
        self.link, self.host = FakePrusaLink(), host
        monkeypatch.setattr(prusa_client, "urlopen", self)

    def set_state(self, state):
        self.link.state = {"standby": "IDLE"}.get(state, state.upper())
        self.link.job = {} if state == "standby" else {"id": 7, "file": {"name": "cube.gcode"}}

    def __call__(self, request, timeout=None):
        parts = urllib.request.urlparse(request.full_url)
        assert parts.hostname == self.host
        (self.reads if request.get_method() == "GET" else self.writes).append((request.get_method(), parts.path))
        reply = self.link(request, timeout)
        if parts.path.endswith("/pause"):
            self.link.state = "PAUSED"
        if parts.path.endswith("/resume"):
            self.link.state = "PRINTING"
        return reply


class SdcpWire(Wire):
    READS = (0, 260)

    def __init__(self, monkeypatch, host):
        super().__init__()
        self.server, self.host = FakeSdcpServer(), host
        answer = self.server.answer

        def record(cmd, data):
            (self.reads if cmd in self.READS else self.writes).append(cmd)
            reply = answer(cmd, data)
            self.server.status_code = {129: 5, 130: 0, 131: 1}.get(cmd, self.server.status_code)
            return reply
        self.server.answer = record

        def connect(url):
            assert url == f"ws://{host}:3030/websocket"
            return FakeWs(self.server)

        def upload(request, timeout=None):
            assert urllib.request.urlparse(request.full_url).hostname == host
            self.writes.append("upload")
            return rosters.Reply(b"")
        monkeypatch.setattr(sdcp_client, "_default_ws_factory", connect)
        monkeypatch.setattr(sdcp_client, "_default_udp", lambda _host, _timeout: b'{"Data": {"MainboardID": "M1"}}')
        monkeypatch.setattr(urllib.request, "urlopen", upload)

    def set_state(self, state):
        self.server.status_code, self.server.filename = {"standby": 0, "printing": 1, "paused": 5}[state], "cube.gcode"


class StockWire(Wire):
    def __init__(self, monkeypatch, host):
        super().__init__()
        self.state, self.host = "ready", host
        monkeypatch.setattr(stock_client, "urlopen", self)

    def set_state(self, state):
        self.state = {"standby": "ready", "paused": "pause"}.get(state, state)

    def __call__(self, request, timeout=None):
        parts = urllib.request.urlparse(request.full_url)
        assert parts.hostname == self.host
        if parts.path == stock_client.DETAIL_PATH:
            self.reads.append(parts.path)
            return rosters.Reply(json.dumps(
                {"code": 0, "detail": {"status": self.state, "printFileName": "cube.gcode"}}).encode())
        if parts.path == stock_client.UPLOAD_PATH:
            self.writes.append("upload")
            return rosters.Reply(b'{"code": 0}')
        body = json.loads(request.data)
        self.writes.append((parts.path, (body.get("payload") or {}).get("args") or body.get("fileName")))
        action = ((body.get("payload") or {}).get("args") or {}).get("action")
        self.state = {"pause": "pause", "continue": "printing", "cancel": "cancel"}.get(action, "printing")
        return rosters.Reply(b'{"code": 0}')


class BambuWire(Wire):
    READS = ("pushall", "get_version")

    def __init__(self, monkeypatch, host):
        super().__init__()
        self.state, self.host, self.ftp = "IDLE", host, FakeFTP()
        monkeypatch.setattr(bambu_client, "_paho_factory", self.mqtt)
        monkeypatch.setattr(bambu_client, "_ftps_factory", self.ftps)

    def set_state(self, state):
        self.state = {"standby": "IDLE", "printing": "RUNNING", "paused": "PAUSE"}[state]

    def ftps(self, host, _code):
        assert host == self.host
        self.writes.append("upload")
        return self.ftp

    def mqtt(self, host, _serial, _code, client_id=None):
        assert host == self.host
        wire, fake = self, FakeMqtt(snapshot_script(self.state, filename="cube.gcode.3mf"))
        send = fake.publish

        def publish(topic, payload):
            command = next(iter(json.loads(payload).values()))["command"]
            (wire.reads if command in wire.READS else wire.writes).append(command)
            wire.state = {"project_file": "RUNNING", "pause": "PAUSE", "resume": "RUNNING",
                          "stop": "FAILED"}.get(command, wire.state)
            return send(topic, payload)
        fake.publish = publish
        return fake


WIRES = {"moonraker": MoonrakerWire, "octoprint": OctoPrintWire, "prusalink": PrusaWire, "elegoo_sdcp": SdcpWire,
         "flashforge_stock": StockWire, "bambulab_lan": BambuWire}


@pytest.fixture
def backend(request, fleet, monkeypatch):
    """One vendor's printer: its id, its real adapter and its simulated wire."""
    vendor = request.param
    pid = pid_of(vendor)
    return SimpleNamespace(vendor=vendor, pid=pid, data=fleet, connection=CONNECTION[vendor],
                           adapter=printers.get(MODELS[vendor], settings.view_for(pid)),
                           wire=WIRES[CONNECTION[vendor]](monkeypatch, rosters.host(pid)))


every_backend = pytest.mark.parametrize("backend", sorted(MODELS), indirect=True)
every_family = pytest.mark.parametrize("backend", FAMILIES, indirect=True)


def test_every_registered_vendor_and_connection_is_driven_here():
    assert set(MODELS) == set(printers.VENDORS)
    assert set(WIRES) == {vendor.connection for vendor in printers.VENDORS.values()}


# ---------------------------------------------------------------- supported operations

def _live(backend):
    return status.printer_status(backend.data, backend.pid)[1]["status"]


@every_backend
def test_status_pause_resume_and_cancel_through_the_real_adapter(backend):
    backend.wire.set_state("printing")
    live = _live(backend)
    assert live["state"] == "printing" and live["filename"].startswith("cube.gcode")
    assert backend.wire.reads and not backend.wire.writes  # a status read never commands
    for action, reached in (("pause", ("paused",)), ("resume", ("printing",)),
                            ("cancel", ("standby", "cancelled", "error"))):
        before = len(backend.wire.writes)
        code, body = controls.control(backend.data, backend.pid, action, {"confirm": True})
        assert code == 200, body
        assert len(backend.wire.writes) == before + 1  # one command, never a retry
        assert _live(backend)["state"] in reached


@every_family
def test_upload_then_start_through_the_real_client(backend, tmp_path):
    suffix = ".gcode.3mf" if backend.connection == "bambulab_lan" else ".gcode"
    package = tmp_path / f"cube{suffix}"
    package.write_bytes(b"G28\n" * 50)
    if backend.connection == "elegoo_sdcp":
        backend.wire.server.file_size = package.stat().st_size
    client = backend.adapter.client()
    assert client.upload(package, package.name) == package.name
    assert _live(backend)["state"] == "standby"  # an upload starts nothing
    start = {"octoprint": lambda: client.start(package.name, 60, 210),
             "flashforge_stock": lambda: client.print_gcode(package.name)}.get(
                 backend.connection, lambda: client.start_print(package.name))
    uploaded = len(backend.wire.writes)
    start()
    assert len(backend.wire.writes) > uploaded and _live(backend)["state"] == "printing"


@pytest.mark.parametrize("vendor", MOONRAKER)
def test_print_now_starts_each_moonraker_vendor_on_its_own_address(vendor, fleet, moonraker):
    pid = pid_of(vendor)
    printer_state.seed_hardware_record(pid)
    path, _gcode, job = _make_job(moonraker, "cube", pid)
    job["printer_model"] = MODELS[vendor]
    path.write_text(json.dumps(job))
    with mock.patch.object(model_job.printer_state, "load", LOAD_RECORD):
        assert launch_print_now.print_now(path)["started"] is True
    uploads = [call for call in model_job.subprocess.run.call_args_list
               if len(call.args[0]) >= 2 and call.args[0][1] == "upload"]
    assert {call.kwargs["env"]["MOONRAKER_URL"] for call in uploads} == {rosters.url(pid)}
    calls = jobs_common._mr.call_args_list
    assert calls and {call.args[0]["moonraker_url"] for call in calls} == {rosters.url(pid)}


@pytest.mark.parametrize("backend", MOONRAKER, indirect=True)
def test_the_moonraker_only_operations_reach_a_moonraker_printer(backend):
    backend.wire.set_state("standby")
    for action in POWER:
        code, body = controls.power_action(backend.data, backend.pid, action, {"confirm": True})
        assert code == 200, body
    assert controls.send_gcode(backend.data, backend.pid, {"script": SCRIPT})[0] == 200
    assert controls.set_temperature(backend.data, backend.pid, {"heater": "bed", "target": 40})[0] == 200
    assert backend.wire.writes == ["/printer/emergency_stop", "/printer/firmware_restart", "/server/restart",
                                   ("/printer/gcode/script", SCRIPT), ("/printer/gcode/script", "M140 S40")]


# ---------------------------------------------------------------- unsupported operations

def _web_refusals(data, pid, connection):
    """(operation, (code, body)) for every Web UI operation this connection does not have."""
    for action in POWER:
        yield action, controls.power_action(data, pid, action, {"confirm": True})
    yield "exclude", controls.exclude_object(data, pid, {"object": "cube", "confirm": True})
    yield "temperature", controls.set_temperature(data, pid, {"heater": "bed", "target": 40})
    yield "target", controls.set_targets(data, pid, {"bed_c": 40})
    if connection != "octoprint":
        yield "gcode", controls.send_gcode(data, pid, {"script": SCRIPT})


@every_family
@pytest.mark.parametrize("state", ["standby", "printing"])
def test_an_unsupported_web_operation_says_why_and_contacts_nothing(backend, state):
    backend.wire.set_state(state)
    for operation, (code, body) in _web_refusals(backend.data, backend.pid, backend.connection):
        assert code == 501, (operation, body)
        assert "not supported" in body["reason"] and "Nothing sent" in body["reason"], operation
        assert backend.connection in body["reason"], operation
    assert backend.wire.reads == [] and backend.wire.writes == []


@every_family
def test_an_unsupported_service_operation_says_why_and_contacts_nothing(backend, monkeypatch, capsys):
    """The chat commands, alert buttons and the CLI use this service. Before #2230 these ran the Moonraker
    ladder against a printer with no Moonraker address, waited it out and listed steps never sent."""
    monkeypatch.setattr("time.sleep", lambda *_a: pytest.fail("waited on a printer that was sent nothing"))
    service = printer_control.for_printer(backend.pid)
    for refused, reason in (service.force_reboot(), service.clear_shutdown()):
        assert refused is False
        assert "not supported" in reason and backend.connection in reason and "Nothing sent" in reason
    assert "not supported" in service.purge()["error"]
    for operation in (service.emergency_stop, service.server_restart):
        with pytest.raises(ValueError, match="not supported"):
            operation()
    assert panic.main(["force-restart", backend.pid]) == 2
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is False and "Nothing sent" in printed["error"] and "steps" not in printed
    assert backend.wire.reads == [] and backend.wire.writes == []


def test_an_emergency_stop_is_never_held_back_by_unreadable_settings(monkeypatch):
    """Only a connection known to have no emergency stop refuses one."""
    def broken(_pid):
        raise OSError("settings unreadable")
    monkeypatch.setattr("print_handy.runtime.family_control.adapter_for", broken)
    with mock.patch.object(panic, "force_restart", return_value={"ok": True}) as ladder:
        assert printer_control.for_printer("p1").emergency_stop() == {"ok": True}
    ladder.assert_called_once_with(printer_id="p1")


@every_family
def test_an_unsupported_adapter_command_never_becomes_a_moonraker_request(backend):
    for call in (lambda: backend.adapter.moonraker_start_commands("cube.gcode"), backend.adapter.moonraker_objects):
        with pytest.raises(Exception, match="(?i)unsupported|not supported|not available"):
            call()
    with pytest.raises(Exception, match="(?i)unsupported"):
        backend.adapter.control("explode")
    assert backend.wire.reads == [] and backend.wire.writes == []


@every_family
def test_a_printer_with_no_address_is_refused_before_any_contact(backend, tmp_path, monkeypatch):
    bare = {"id": backend.pid, "name": backend.vendor, "model": MODELS[backend.vendor]}
    data = rosters.install(monkeypatch, tmp_path, [{"id": "other", "model": "klipper.generic"}, bare])
    adapter = printers.get(MODELS[backend.vendor], settings.view_for(backend.pid))
    with pytest.raises(Exception, match="(?i)not configured|requires an http|is required"):
        adapter.client()
    code, body = controls.control(data, backend.pid, "cancel", {"confirm": True})
    assert code == 502 and "Nothing sent" in body["reason"]
    assert backend.wire.reads == [] and backend.wire.writes == []


# ---------------------------------------------------------------- chat commands

@every_family
@pytest.mark.parametrize("command", ["/print-reboot", "/exclude cube"])
def test_an_unsupported_chat_command_answers_with_the_reason(backend, monkeypatch, command):
    from print_handy.bot.handlers import exclude, print_reboot
    module, dispatch = ((print_reboot, print_reboot.print_reboot_dispatch) if "reboot" in command
                        else (exclude, exclude.exclude_dispatch))
    sent = []

    class Chat:
        async def send(self, *, chat_id, content, metadata=None):
            sent.append(content)
    source = SimpleNamespace(chat_id="100", thread_id=None, user_id="1")
    monkeypatch.setattr(module, "_control_preamble", lambda *_a, **_k: (source, Chat()))
    monkeypatch.setattr(module, "_routed_printer_id", lambda *_a: backend.pid)
    monkeypatch.setattr(module, "_undecided_printer_ids", lambda *_a: None, raising=False)
    asyncio.run(dispatch(SimpleNamespace(text=command), SimpleNamespace(_session_key_for_source=lambda _s: "key")))
    [reply] = sent
    assert "not supported" in reply and "Nothing sent" in reply
    assert backend.wire.reads == [] and backend.wire.writes == []


def test_an_unreachable_printer_is_not_called_unsupported(fleet, monkeypatch):
    """The two refusals stay apart: a Moonraker printer that does not answer may answer later."""
    def refuse(*_a, **_k):
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    code, body = controls.send_gcode(fleet, pid_of("klipper"), {"script": SCRIPT})
    assert code == 502 and "unreachable" in body["reason"]
