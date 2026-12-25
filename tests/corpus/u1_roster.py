"""A two-printer roster for the corpus harness: an AD5X (the default) and a Snapmaker U1 (#2230).

The entry-point journeys to a U1 print run on this roster so routing is exercised: both printers
share the chat, the bot asks which printer, and the journey picks the U1. The settings are read by
the real loader from a YAML written into the run's work folder.

The start is the real one. The corpus harness normally replaces print-now with a stub script and
skips the live checks; here print_next.start makes its own fresh idle check and runs the real
``print-now`` (in this process, so the fakes apply), with its launch lock, live verification,
bed-clear approval, upload and start readback. Only the printers' transport is simulated
(``SimulatedPrinters``). Nothing here contacts a printer.

This module does not import pytest.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import hashlib
import io
import json
import os
import re
import threading
import urllib.error
import urllib.parse
from email.message import Message
from pathlib import Path
from unittest import mock

from print_handy import settings
from print_handy.core import printer_state
from print_handy.gcode import verify as gcode_verify
from print_handy.jobs import cli as jobs_cli
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import _config, print_next
from print_handy.runtime import discord_print_summary as print_summary
from tests.bound_names import patch_bound

from . import harness

AD5X = "garage-ad5x"
U1 = "workshop-u1"
AD5X_NAME = "Garage AD5X"
U1_NAME = "Workshop U1"
WHICH_PRINTER = "Which printer should I print this on?"
# The default printer keeps the suite's Moonraker host (the runtime helpers read it at import).
HOSTS = {"printer.test": AD5X, "ad5x.test": AD5X, "u1.test": U1}

ROSTER = f"""
services:
  spoolman_url: http://spoolman.test:7912
printers:
  - id: {AD5X}
    name: {AD5X_NAME}
    model: flashforge.ad5x
    moonraker_url: http://ad5x.test:7125
  - id: {U1}
    name: {U1_NAME}
    model: snapmaker.u1
    moonraker_url: http://u1.test:7125
"""

# Toolhead, brand, material, color, grams: the text /spool new accepts (spool_fixture.SPOOLS shape).
U1_SPOOLS = (
    (1, "Corpus", "PLA", "White", 1000),
    (2, "Corpus", "PLA", "Black", 1000),
    (3, "Corpus", "PLA", "Red", 1000),
    (4, "Corpus", "PLA", "Blue", 1000),
)


def u1_state():
    """The U1's hardware record before its spools are bound: bed, height, one nozzle size."""
    return {
        "printer": "Snapmaker U1",
        "moonraker_url": "http://u1.test:7125",
        "spoolman_url": "http://spoolman.test:7912",
        "bed_mm": [270, 270],
        "max_print_height_mm": 270,
        "nozzle": {"diameter_mm": 0.4, "type": "stainless_steel", "installed": "2026-01-01T00:00:00"},
        "temps_c": {"nozzle": 210, "bed": 60},
        "axis_limits_mm": {"x": [0, 270], "y": [0, 270], "z": [0, 270]},
    }


def roster_settings(work):
    """The suite's settings with the two-printer roster, loaded by the real settings loader."""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    local = work / "roster.yaml"
    local.write_text(ROSTER)
    environ = {key: value for key, value in os.environ.items() if key.startswith("PRINT_HANDY__")}
    data = settings.load(local=local, environ=environ)
    base = _config.cfg()
    for section in ("paths", "llm", "timelapse"):
        data[section] = copy.deepcopy(base[section])
    data["discord"]["chat_id"] = base["discord"]["chat_id"]
    data["vision"]["local_detector_enabled"] = False
    return data


@contextlib.contextmanager
def installed(work):
    """Make the roster this process's settings for one run, then restore what was there."""
    data = roster_settings(work)
    with mock.patch.object(_config, "_override", data), mock.patch.object(settings, "_override", data):
        yield data


# The harness patches these for its stubbed start; a roster journey puts the real ones back.
_VERIFY_GCODE = gcode_verify.verify_gcode
_LIVE_PRINTER_CHECK = gcode_verify._run_live_printer_check
_FIND_JOB = print_summary.find_job
_SAVE_STATE = printer_state.save
_BED_HEAT = re.compile(r"M140 S(\d+(?:\.\d+)?)")


class _Reply(io.BytesIO):
    status = 200
    headers: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def http_error(code, message):
    """A Moonraker error answer, with its own words in the body."""
    body = json.dumps({"error": {"code": code, "message": message}}).encode()
    return urllib.error.HTTPError("http://u1.test:7125", code, "error", Message(), io.BytesIO(body))


class SimulatedPrinters:
    """The roster's Moonraker transport, simulated. Everything above it is the production code.

    Each host answers status reads as an idle, ready printer until a start names a file that was
    uploaded to it; then it reports that file printing. A host in ``offline`` refuses the
    connection. The U1 answers 404 on the Spoolman route, as its stock Moonraker does (#2184).
    ``uploads`` and ``starts`` say what each printer was given. Any other request (another host,
    an unknown command) is recorded in ``refused`` and fails, so a journey that reached past the
    simulation is caught by ``assert_contained`` even when the code under test swallowed the error.
    """

    def __init__(self, offline=()):
        self.offline = set(offline)
        self.requests = []
        self.uploads = []   # (host, remote name, sha256)
        self.starts = []    # (host, remote name)
        self.active_spool = None  # what Moonraker's Spoolman component would name; None: no such component
        self.scripts = []   # (host, G-code sent to the console)
        self.refused = []
        # The U1's print task (#2328). None: a firmware without it. ``task_ignores``: it answers, sets nothing.
        self.print_task = {"extruders_used": [False] * 4, "auto_bed_leveling": False}
        self.task_ignores = False
        self.task_at_start = None
        self.task_refused = False  # the firmware answers its print task commands with an error, as during a print
        self.on_start = None  # called for a start request before it is accepted; raises what the caller sees
        self._printing = {}
        self._bed_target = {}
        self._lock = threading.Lock()

    def _status(self, host):
        name = self._printing.get(host)
        heaters = {name_: {"temperature": 25.0, "target": 0.0, "nozzle_diameter": 0.4}
                   for name_ in ("extruder", "extruder1", "extruder2", "extruder3")}
        task = {} if HOSTS.get(host) != U1 or self.print_task is None else {
            "gcode": {"commands": {"SET_PRINT_USED_EXTRUDERS": {}, "SET_PRINT_PREFERENCES": {}}},
            "print_task_config": copy.deepcopy(self.print_task)}
        return {
            **task,
            "print_stats": {"state": "printing" if name else "standby", "filename": name or "", "message": ""},
            "virtual_sdcard": {"progress": 0.0, "is_active": bool(name), "file_path": name},
            "idle_timeout": {"state": "Printing" if name else "Idle"},
            "webhooks": {"state": "ready", "state_message": "Printer is ready"},
            "toolhead": {"extruder": "extruder", "homed_axes": ""},
            "heater_bed": {"temperature": 25.0, "target": self._bed_target.get(host, 0.0)}, "exclude_object": {"objects": []},
            "configfile": {"settings": {"extruder": {"nozzle_diameter": 0.4}},
                           "config": {axis: {"position_min": "0", "position_max": "270"}
                                      for axis in ("stepper_x", "stepper_y", "stepper_z")}}, **heaters}

    def _set_print_task(self, host, script):
        """Snapmaker's two print task commands: each EXTRUDERS list replaces the last one."""
        heads = re.fullmatch(r"SET_PRINT_USED_EXTRUDERS EXTRUDERS=(\d(?:,\d)*)", script)
        if not heads and script != "SET_PRINT_PREFERENCES BED_LEVEL=1":
            return False
        assert not self._printing.get(host), "the firmware refuses this during a print"
        if self.task_refused:
            raise http_error(400, "not allow to set used_extruders during printing!")
        self.scripts.append((host, script))
        if not self.task_ignores:
            if heads:
                used = {int(head) for head in heads.group(1).split(",")}
                self.print_task["extruders_used"] = [head in used for head in range(4)]
            else:
                self.print_task["auto_bed_leveling"] = True
        return True

    def _refuse(self, method, url):
        self.refused.append((method, url))
        raise AssertionError(f"journey reached past the simulated transport: {method} {url}")

    def __call__(self, request, *args, **kwargs):
        url = getattr(request, "full_url", str(request))
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        method = (request.get_method() if hasattr(request, "get_method") else "GET").upper()
        body = json.loads(getattr(request, "data", None) or b"null")
        with self._lock:
            self.requests.append((method, url))
            if host not in HOSTS:
                self._refuse(method, url)
            if host in self.offline:
                raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
            if method == "GET" and parts.path == "/printer/objects/query":
                wanted = {name.split("=")[0] for name in urllib.parse.unquote(parts.query).split("&")}
                status = {name: value for name, value in self._status(host).items() if name in wanted}
                return _Reply(json.dumps({"result": {"status": status}}).encode())
            if method == "GET" and parts.path == "/printer/objects/list":
                return _Reply(json.dumps({"result": {"objects": sorted(self._status(host))}}).encode())
            if method == "GET" and parts.path == "/server/info":
                return _Reply(json.dumps({"result": {"klippy_state": "ready", "components": []}}).encode())
            if method == "GET" and parts.path == "/server/history/list":
                return _Reply(json.dumps({"result": {"jobs": []}}).encode())
            if method == "GET" and parts.path == "/server/history/totals":
                return _Reply(json.dumps({"result": {"job_totals": {"total_print_time": 0.0}}}).encode())
            if method == "POST" and parts.path == "/server/database/item":  # the printer screen's job card
                return _Reply(json.dumps({"result": {}}).encode())
            if method == "GET" and parts.path == "/server/spoolman/spool_id" and self.active_spool is not None:
                return _Reply(json.dumps({"result": {"spool_id": self.active_spool}}).encode())
            if parts.path == "/server/config" or parts.path.startswith("/server/spoolman/"):
                raise urllib.error.HTTPError(url, 404, "Not Found", Message(), io.BytesIO(b""))
            if method == "POST" and parts.path == "/printer/print/start":
                name = (body or {}).get("filename") or urllib.parse.parse_qs(parts.query).get("filename", [""])[0]
                if (host, name) not in [(h, remote) for h, remote, _sha in self.uploads]:
                    self._refuse(method, url)  # a real printer cannot start a file it was never sent
                if self.on_start is not None:
                    self.on_start()
                self.starts.append((host, name))
                if HOSTS[host] == U1:
                    self.task_at_start = copy.deepcopy(self.print_task)
                self._printing[host] = name
                return _Reply(json.dumps({"result": "ok"}).encode())
            if method == "POST" and parts.path == "/printer/gcode/script":
                script = str((body or {}).get("script") or "")
                if HOSTS[host] == U1 and self.print_task is not None and self._set_print_task(host, script):
                    return _Reply(json.dumps({"result": "ok"}).encode())
                bed = _BED_HEAT.fullmatch(script)
                if bed or script.startswith("SET_DISPLAY_TEXT "):  # the bed preheat and the screen's print name
                    self.scripts.append((host, script))
                    if bed:
                        self._bed_target[host] = float(bed.group(1))
                    return _Reply(json.dumps({"result": "ok"}).encode())
                self._refuse(f"{method} {script!r}", url)
            self._refuse(method, url)

    def upload(self, st, upload_path, remote, upload_sha, job_path, *, failure):
        """print_now._upload_via_moonrakerctl: the one upload call, checked as Moonraker checks it."""
        host = urllib.parse.urlsplit(st["moonraker_url"]).hostname
        if host in self.offline:
            raise failure("The file could not be uploaded to the printer, so nothing started.")
        actual = hashlib.sha256(Path(upload_path).read_bytes()).hexdigest()
        assert actual == upload_sha, "the bytes sent are not the bytes print-now checked"
        with self._lock:
            self.uploads.append((host, remote, actual))
        return json.dumps({"result": {"item": {"root": "gcodes", "path": remote}}})

    def assert_contained(self):
        assert not self.refused, self.refused


class _PrintNowProcess:
    """The print-now child process of print_next.start, run in this process on a worker thread.

    It runs in an empty context, as a new process would: nothing the intake holds in context
    variables (its Spoolman read cache, an open printer scope) reaches it.
    """

    def __init__(self, argv):
        self.argv = list(argv)
        self.returncode = None

    def _run(self):
        out = io.StringIO()
        with mock.patch("sys.argv", ["model_job", *self.argv]), contextlib.redirect_stdout(out):
            try:
                jobs_cli.main()
                self.returncode = 0
            except SystemExit as exc:  # a refusal is SystemExit(text), which Python prints to stderr
                self.returncode = 0 if exc.code in (None, 0) else 1
                if isinstance(exc.code, str):
                    out.write(exc.code + "\n")
        return out.getvalue().encode(), None

    async def communicate(self):
        return await asyncio.get_running_loop().run_in_executor(None, contextvars.Context().run, self._run)


def _run_print_now_in_process(real_exec):
    async def create(*argv, **kwargs):
        if print_next.MODEL_JOB_MODULE in argv and "print-now" in argv:
            return _PrintNowProcess(argv[argv.index("print-now"):])
        return await real_exec(*argv, **kwargs)
    return create


def _install_real_start(ctx, printers, real_slicer=False):
    """Undo the harness's start stubs, leaving only the printers' transport simulated."""
    ctx.enter(mock.patch("urllib.request.urlopen", side_effect=printers))
    # print-now stops looking for a file's JOB.json at the temp root, and pytest works under the
    # system one: without its own, every journey's job would read as a loose file on the default printer.
    # The sandboxed real slicer inherits this, so there it is the repository's visible work folder.
    scratch = (harness.WORK if real_slicer else ctx.work) / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    ctx.enter(mock.patch.dict(os.environ, {"TMPDIR": str(scratch)}))
    ctx.enter(patch_bound(gcode_verify, "verify_gcode", _VERIFY_GCODE))
    ctx.patch(gcode_verify, "_run_live_printer_check", _LIVE_PRINTER_CHECK)
    ctx.patch(print_summary, "find_job", _FIND_JOB)
    ctx.patch(print_summary, "ARCHIVE", ctx.archive)
    ctx.patch(launch_print_now, "_upload_via_moonrakerctl", printers.upload)
    ctx.patch(printer_state, "save", _SAVE_STATE)  # the run's own hardware records, never the live one
    ctx.patch(asyncio, "create_subprocess_exec", _run_print_now_in_process(asyncio.create_subprocess_exec))

    async def start(target):
        ctx.starts.append(target)
        if ctx.before_start is not None:
            ctx.before_start()
        return await ctx.real_start(target, claims_dir=ctx.work / "claims", timeout=60)
    ctx.patch(print_next, "start", start)


def printer_click(name=U1_NAME):
    return {"question": "Which printer", "button": name}


def run(case, work, *, entry="discord", real_slicer=False, u1=None, spools=U1_SPOOLS, offline=(), before_run=None,
        **kwargs):
    """Run one case on the roster through an entry point: "discord" (fake discord.py client) or "webui".

    ``offline`` names the hosts whose simulated Moonraker refuses the connection; ``before_run(ctx)``
    gets the harness context with ``ctx.printers`` just before the entry point is driven.
    """
    transport = {"discord": "standalone", "webui": "webui"}[entry]
    printers = SimulatedPrinters(offline)

    def prepare(ctx):
        ctx.printers, ctx.before_start = printers, None
        _install_real_start(ctx, printers, real_slicer)
        if before_run is not None:
            before_run(ctx)

    with installed(work):
        result = harness.run_case(
            case, work, real_slicer=real_slicer, transport=transport, before_run=prepare,
            extra_printers={U1: {"state": u1 if u1 is not None else u1_state(), "spools": spools}}, **kwargs)
        result.u1_state = json.loads(
            (result.hardware_root / "printers" / U1 / "printer_hardware.json").read_text())
    result.printers = printers
    return result
