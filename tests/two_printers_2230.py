"""One AD5X (the default) and one Snapmaker U1 with simulated Moonrakers, and a service that can die (#2230).

``Disk`` holds everything Print Handy persists. A simulated kill copies it at that instant and
raises ``Killed``; ``restart`` puts the copy back, so nothing the dying code wrote while it
unwound survives, and drops what lived in the process. ``Fleet`` is both printers' HTTP
transport, at ``urllib.request.urlopen``. Nothing here contacts a printer.
"""
import asyncio
import contextlib
import copy
import io
import json
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
from types import SimpleNamespace

import pytest

from print_handy import instance, listeners, settings
from print_handy.core import launch_state, printer_state, prompts
from print_handy.gcode import artifact as gcode_artifact
from print_handy.gcode import verify as gcode_verify
from print_handy.jobs import common as jobs_common
from print_handy.jobs import store as jobs_store
from print_handy.launch import gates as launch_gates
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import (_config, klipper_report, print_alert_buttons, print_control, print_next,
                                 print_records, print_stop, start_claims)
from print_handy.runtime import discord_print_summary as summary
from print_handy.runtime import moonraker_discord_announcements as announcer
from print_handy.runtime import moonraker_event_listener as mel
from tests.bound_names import patch_bound, setattr_bound
from tests.corpus.u1_roster import _run_print_now_in_process

AD5X, U1 = "garage-ad5x", "workshop-u1"
NAME = {AD5X: "Garage AD5X", U1: "Workshop U1"}
MODEL = {AD5X: "flashforge.ad5x", U1: "snapmaker.u1"}
HOST = {AD5X: "ad5x.test", U1: "u1.test"}
URL = {pid: f"http://{host}:7125" for pid, host in HOST.items()}
PAIRS = [(AD5X, U1), (U1, AD5X)]

ROSTER = f"""
discord:
  chat_id: "111"
webui:
  enabled: true
  port: 8765
  controls_enabled: true
printers:
  - id: {AD5X}
    name: {NAME[AD5X]}
    model: {MODEL[AD5X]}
    moonraker_url: {URL[AD5X]}
  - id: {U1}
    name: {NAME[U1]}
    model: {MODEL[U1]}
    moonraker_url: {URL[U1]}
"""


class Killed(BaseException):
    """The service process was killed here."""


def load_roster(tmp_path, root=None):
    local = tmp_path / "two-printers.yaml"
    local.write_text(ROSTER)
    data = settings.load(home=settings.HOME, local=local, environ={})
    data["paths"] = copy.deepcopy(_config.cfg()["paths"])
    if root is not None:
        data["paths"].update(archive=root / "archive", records_vault=root / "vault", cache=root / "cache")
    return data


class Disk:
    """What survives the process: one folder, as it was when the process died."""

    def __init__(self, tmp_path):
        self.root, self._copy = tmp_path / "disk", tmp_path / "disk-at-kill"
        self.root.mkdir()

    def kill(self):
        assert not self._copy.exists(), "killed twice without a restart"
        shutil.copytree(self.root, self._copy)
        raise Killed("the service was killed")

    def restart(self):
        if self._copy.exists():
            shutil.rmtree(self.root)
            self._copy.rename(self.root)
        gone = subprocess.Popen(["true"])
        gone.wait()
        for db in self.root.rglob("jobs.db"):  # the process that wrote these leases no longer exists
            with sqlite3.connect(db) as con:
                con.execute("UPDATE leases SET pid=?", (gone.pid,))
            con.close()
        launch_state.reset_submitted()
        instance.set_printer_id(None)
        prompts._prompts.clear()
        prompts._approval_marks.clear()


class _Reply(io.BytesIO):
    status, headers = 200, {}


class Fleet:
    """Both Moonrakers. ``on_start[pid]`` runs once, instead of answering that printer's next start."""

    def __init__(self):
        self.printers = {pid: SimpleNamespace(state="standby", filename="", offline=False, jobs=[], display="")
                         for pid in (AD5X, U1)}
        self.posts, self.uploads, self.starts, self.on_start = [], [], [], {}

    def __getitem__(self, pid):
        return self.printers[pid]

    def begin(self, pid, name, *, at=None):
        """The printer runs ``name`` and numbers it itself: both printers count from 000001."""
        printer = self.printers[pid]
        printer.state, printer.filename = "printing", name
        if at is not None:
            printer.jobs.insert(0, {"job_id": f"{len(printer.jobs) + 1:06X}", "filename": name,
                                    "status": "in_progress", "start_time": at, "end_time": None})

    def end(self, pid, status="completed", *, at, mm=1000.0, seconds=600.0):
        printer = self.printers[pid]
        printer.state = {"completed": "complete", "cancelled": "cancelled", "error": "error"}[status]
        printer.jobs[0].update(status=status, end_time=at, print_duration=seconds, filament_used=mm,
                               total_duration=seconds)

    def check_idle(self, pid):
        if self.printers[pid].offline:
            raise ConnectionError("offline")
        if self.printers[pid].state in ("printing", "paused"):
            raise RuntimeError(f"printer is not idle ({self.printers[pid].state})")

    def _status(self, printer):
        used = printer.jobs[0] if printer.jobs else {}
        return {"print_stats": {"state": printer.state, "filename": printer.filename, "info": {}, "message": "",
                                "print_duration": used.get("print_duration", 60.0),
                                "filament_used": used.get("filament_used", 10.0)},
                "virtual_sdcard": {"progress": 0.5}, "webhooks": {"state": "ready"},
                "idle_timeout": {"state": "Idle"}, "toolhead": {"homed_axes": ""},
                "display_status": {"message": printer.display}, "configfile": {"settings": {}},
                "extruder": {"temperature": 25.0, "target": 0.0}, "heater_bed": {"temperature": 25.0, "target": 0.0}}

    def urlopen(self, request, *_args, **_kwargs):
        url = getattr(request, "full_url", str(request))
        parts = urllib.parse.urlsplit(url)
        pid = next((pid for pid, host in HOST.items() if host == parts.hostname), None)
        assert pid, f"request to a host that is neither printer: {url}"
        printer = self.printers[pid]
        if printer.offline:
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        if getattr(request, "get_method", lambda: "GET")() == "POST":
            return self._post(pid, printer, parts, json.loads(getattr(request, "data", None) or b"null") or {})
        if parts.path == "/printer/objects/query":
            wanted = {part.split("=")[0] for part in urllib.parse.unquote(parts.query).split("&")}
            result = {"status": {key: value for key, value in self._status(printer).items() if key in wanted}}
        elif parts.path == "/server/history/list":
            result = {"jobs": printer.jobs}
        elif parts.path == "/printer/objects/list":
            result = {"objects": sorted(self._status(printer))}
        else:
            result = {}
        return _Reply(json.dumps({"result": result}).encode())

    def _post(self, pid, printer, parts, body):
        if parts.path == "/printer/print/start":
            name = body.get("filename") or urllib.parse.parse_qs(parts.query)["filename"][0]
            self.starts.append((pid, name))
            special = self.on_start.pop(pid, None)
            if special is not None:
                special(name)
            else:
                self.begin(pid, name)
        elif parts.path == "/printer/gcode/script":
            script = body.get("script") or urllib.parse.parse_qs(parts.query).get("script", [""])[0]
            if script.startswith("M117"):
                printer.display = script[4:].strip()
        else:
            self.posts.append((pid, parts.path))
            state = {"/printer/print/pause": "paused", "/printer/print/resume": "printing",
                     "/printer/print/cancel": "cancelled"}.get(parts.path)
            printer.state = state or printer.state
        return _Reply(b'{"result": "ok"}')

    def upload(self, command, *_args, env=None, **_kwargs):
        """moonrakerctl, the one upload path, aimed by its environment."""
        if len(command) < 4 or command[1] != "upload":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        pid = next(pid for pid, url in URL.items() if url == env["MOONRAKER_URL"])
        if self.printers[pid].offline:
            return SimpleNamespace(returncode=1, stdout="", stderr="connection refused")
        self.uploads.append((pid, command[3]))
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
            {"result": {"item": {"root": "gcodes", "path": command[3]}}}))


def make_job(archive, pid, name=None, title="Cube"):
    """A job on one printer. Same title and G-code on both, so both upload one remote name."""
    folder = archive / (name or f"job-{pid}")
    (folder / "out").mkdir(parents=True)
    gcode = folder / "out" / "x.gcode"
    gcode.write_text("; one G-code for both printers\nG28\n")
    job_json = folder / "JOB.json"
    job_json.write_text(json.dumps({"title": title, "gcode": str(gcode), "printer_id": pid,
                                    "printer_model": MODEL[pid]}))
    return {"plan_id": folder.name, "part_id": "plate1", "copy": 1, "label": "Cube", "gcode": str(gcode),
            "gcode_sha256": gcode_artifact.file_sha256(gcode), "job_json": str(job_json), "printer_id": pid}


def start(fleet, disk, target):
    """One approved start: print_next.start, then print-now itself, with the printers simulated."""
    return asyncio.run(print_next.start(target, claims_dir=disk.root / "claims",
                                        idle_check=lambda: fleet.check_idle(target["printer_id"]), timeout=60))




@pytest.fixture
def two(tmp_path, monkeypatch):
    """The two-printer install: real settings, state files, print-now and records; simulated printers."""
    disk, fleet = Disk(tmp_path), Fleet()
    root, state = disk.root, disk.root / "state"
    data = load_roster(tmp_path, root)
    monkeypatch.setattr(settings, "_override", data)
    monkeypatch.setattr(_config, "_override", data)
    monkeypatch.setattr(settings, "state_dir", lambda data=None: state)
    monkeypatch.setattr(_config, "state_dir", lambda: state)
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(state))
    for name in ("PRINT_HANDY_LAUNCH_DB", "PRINTER_HARDWARE_STATE", "MOONRAKER_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PRINT_HANDY_CONTEXT_PATH", str(state / "context.json"))
    scratch = tmp_path / "scratch"  # print-now stops looking for a file's JOB.json at the temp root
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    (root / "archive").mkdir()
    claims = state / "print_handy_start_claims.json"
    for module in (start_claims, mel, launch_print_now):
        monkeypatch.setattr(module, "START_CLAIMS", claims)
    monkeypatch.setattr(launch_print_now, "INTAKE_RECEIPTS", state / "model-link-intakes")
    monkeypatch.setattr(print_next, "START_MESSAGES", state / "start_messages.json")
    monkeypatch.setattr(print_alert_buttons, "STATE", state / "print_alert_buttons.json")
    monkeypatch.setattr(klipper_report, "BOT_CANCEL", state / "last_bot_cancel.json")
    monkeypatch.setattr(print_control, "PRINT_NUMBERS", state / "print_numbers.json")
    monkeypatch.setattr(print_control, "ARCHIVE", root / "archive")
    monkeypatch.setattr(print_records, "PRINTS_DIR", root / "vault" / "Prints")
    monkeypatch.setattr(print_records, "PLANS_DIR", root / "vault" / "Plans")
    monkeypatch.setattr(summary, "ARCHIVE", root / "archive")
    monkeypatch.setattr(summary, "CONTEXT_PATH", state / "context.json")
    setattr_bound(monkeypatch, jobs_store, "CONTEXT", state / "context.json")
    setattr_bound(monkeypatch, jobs_common, "ARCHIVE", root / "archive")
    for module in (print_control, print_stop):  # what the bot's own process reads at import
        monkeypatch.setattr(module, "BASE", URL[AD5X])
    for pid in (AD5X, U1):
        printer_state.seed_hardware_record(pid, settings.view_for(pid, data))

    def on(st):
        return next(pid for pid, url in URL.items() if url == st["moonraker_url"])

    def phase(st, native=None):
        printer = fleet[on(st)]
        return printer.state, printer.filename, "Ready"

    def wait(st, remote, wait_s, **_kwargs):
        printer = fleet[on(st)]
        return "printing" if launch_state.same_remote(printer.filename, remote) else printer.state

    monkeypatch.setattr("urllib.request.urlopen", fleet.urlopen)
    monkeypatch.setattr(subprocess, "run", fleet.upload)
    monkeypatch.setattr(asyncio, "create_subprocess_exec",
                        _run_print_now_in_process(asyncio.create_subprocess_exec))
    monkeypatch.setattr(launch_print_now, "_wait_printing", wait)
    monkeypatch.setattr(launch_print_now, "_announce_print_name", lambda *a, **k: None)
    monkeypatch.setattr(launch_print_now, "_publish_job_card", lambda *a, **k: None)
    mesh = {"profile": "auto", "saved_at": None, "print_leveling": 0, "problem": None, "stale": None,
            "z_offset_mm": 0.0, "offset_source": "saved gcode offset"}
    with contextlib.ExitStack() as stack:
        # The gates these tests are not about; each has its own suite.
        stack.enter_context(patch_bound(launch_gates, "_printer_phase", side_effect=phase))
        stack.enter_context(patch_bound(gcode_verify, "verify_gcode"))
        stack.enter_context(patch_bound(launch_gates, "_verify_filament_readiness"))
        stack.enter_context(patch_bound(launch_gates, "mesh_readiness", return_value=mesh))
        stack.enter_context(patch_bound(launch_gates, "screen_z_offset", return_value=0.0))
        yield SimpleNamespace(disk=disk, fleet=fleet, data=data, root=root, state=state,
                              archive=root / "archive", tmp_path=tmp_path)
    instance.set_printer_id(None)
    launch_state.reset_submitted()


@contextlib.contextmanager
def listener_process(two, pid):
    """This printer's own listener process: its identity, settings view, addresses and state files."""
    view = listeners._instance_view(pid, two.data)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "_override", view)
        patch.setattr(_config, "_override", view)
        for module in (print_control, print_stop, announcer):
            patch.setattr(module, "BASE", URL[pid])
        folder = two.state / "printers" / pid
        patch.setattr(announcer, "STATE_PATH", folder / "announcements.json")
        patch.setattr(announcer, "_PROCESS_STARTED_AT", time.time())
        patch.setattr(mel, "NOTIFICATION_STATE", folder / "lifecycle_notifications.json")
        patch.setattr(mel, "log", lambda line: None)
        patch.setattr(mel, "warn", lambda line: None)
        instance.set_printer_id(pid)
        try:
            yield mel
        finally:
            instance.set_printer_id(None)
