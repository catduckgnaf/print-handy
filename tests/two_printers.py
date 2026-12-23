"""One Flashforge AD5X (the default) and one Snapmaker U1 in one install, both able to print (#2230 section 7).

``TwoPrinters`` extends the corpus roster's simulated U1 transport with what a start on the AD5X
reads and sends: the ZMod variables and saved mesh, the slot list, the native status port and the
mapped start command. ``Shop`` slices jobs with the production ``slice_job`` (the slicer program is
the corpus stub) and starts them with the production ``print_now``, so its lock, lease, bed-clear
approval, gates, upload and readback are real. Nothing here contacts a printer.

This module does not import pytest.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import urllib.parse
from pathlib import Path
from unittest import mock

from print_handy import settings
from print_handy.core import control_lock, orca_adapter, printer_state, purge, source_colors, spoolman_client
from print_handy.gcode import bounds as gcode_bounds
from print_handy.gcode.artifact import file_sha256
from print_handy.jobs import common as jobs_common
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import store as jobs_store
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import _config, print_records, spool_sync
from tests.bound_names import patch_bound
from tests.corpus import harness, spool_fixture, u1_roster
from tests.corpus.u1_roster import AD5X, U1

PRINTERS = (AD5X, U1)
MODELS = {AD5X: "flashforge.ad5x", U1: "snapmaker.u1"}
STATES = {AD5X: lambda: json.loads(harness.FIXTURE_STATE.read_text()), U1: u1_roster.u1_state}
SPOOLS = {AD5X: spool_fixture.SPOOLS, U1: u1_roster.U1_SPOOLS}
CUBE = harness.CASES / "single-part" / "model.3mf"
FIRST_LAYER = ";LAYER_CHANGE\n;Z:0.2\n;HEIGHT:0.2\n;TYPE:Outer wall\n;WIDTH:0.42\n"
WAIT_S = 30


def other(printer):
    return U1 if printer == AD5X else AD5X


def slicer(stub, on_slice):
    """The corpus slicer stub, calling ``on_slice(printer)`` as each run begins."""
    def run(cmd, *args, **kwargs):
        if "--load-settings" not in cmd:
            return stub(cmd, *args, **kwargs)
        machine = json.loads(Path(cmd[cmd.index("--load-settings") + 1].split(";")[0]).read_text())
        printer = U1 if machine.get("printer_model") == "Snapmaker U1" else AD5X
        on_slice(printer)
        done = stub(cmd, *args, **kwargs)
        if printer == AD5X:  # the stub's AD5X file leaves out what only the launch check reads
            out = Path(cmd[cmd.index("--outputdir") + 1]) / "plate_1.gcode"
            out.write_text(out.read_text().replace("; FEATURE: Outer wall\n", FIRST_LAYER, 1))
        return done
    return run


class TwoPrinters(u1_roster.SimulatedPrinters):
    """Both printers' transport. ``sent`` is every upload and start: (printer, what, remote name).

    At each of them the printer it reaches must be the one whose control lock is held and whose
    settings the start is running with. ``on_upload(printer)`` runs during an upload, so a test can
    hold one printer's start there while it does something with the other.
    """

    def __init__(self, offline=()):
        super().__init__(offline)
        self.sent = []
        self.on_upload = lambda printer: None

    def _reached(self, host, what, name):
        printer = u1_roster.HOSTS[host]
        assert control_lock.control_lock(printer).locked(), f"{what} on {printer} without its control lock"
        assert settings.current()["printer"]["model"] == MODELS[printer], f"{what} on {printer} with other settings"
        self.sent.append((printer, what, name))

    def printing(self, printer):
        """The file each of the printer's hosts reports printing."""
        return [name for host, name in self._printing.items() if u1_roster.HOSTS[host] == printer]

    def asked(self, printer):
        """Every request that reached this printer."""
        return [row for row in self.requests
                if u1_roster.HOSTS.get(urllib.parse.urlsplit(row[1]).hostname) == printer]

    def _status(self, host):
        status = super()._status(host)
        if u1_roster.HOSTS[host] == AD5X:
            slots = [{"ID": slot, "Material": material, "Color": color, "hasFilament": True,
                      "HEX": printer_state.load(AD5X)["filament_slots"][str(slot)]["hex"]}
                     for slot, _brand, material, color, _grams in SPOOLS[AD5X]]
            status.update({
                "save_variables": {"variables": {"display_off": 0, "print_leveling": 0}},
                "bed_mesh": {"profiles": {"MESH_DATA": {}}}, "zmod_color": {"slots": slots},
                "filament_switch_sensor head_switch_sensor": {"enabled": True, "filament_detected": False},
                "configfile": {"settings": {"extruder": {"nozzle_diameter": 0.4}, "probe": {"z_offset": 0.025}}}})
        return status

    def _ad5x(self, method, parts, body, host):
        """The answers only a ZMod AD5X gives, or None for a request both printers answer."""
        if method == "POST" and parts.port == 8898 and parts.path == "/detail":
            idle = {key: 0 for key in ("leftTargetTemp", "rightTargetTemp", "platTargetTemp", "chamberTargetTemp",
                                       "printProgress", "printDuration")}
            rows = [{"slotId": row[0], "hasFilament": True} for row in SPOOLS[AD5X]]
            return {"code": 0, "detail": {"status": "ready", "errorCode": "", **idle, "hasMatlStation": True,
                                          "matlStationInfo": {"currentLoadSlot": 1, "slotInfos": rows}}}
        if method == "GET" and parts.path == "/server/files/config/Adventurer5M.json":
            return {"leftExtruderOffset": {"zProbeOffset": 0.025}}
        if method == "GET" and parts.path == "/server/files/list":
            return {"result": []}
        if method == "GET" and parts.path == "/server/gcode_store":
            return {"result": {"gcode_store": []}}
        if method == "GET" and parts.path == "/server/database/item":  # the slot records its screen keeps
            return {"result": {"namespace": "lane_data", "value": {}}}
        script = str((body or {}).get("script") or "") if parts.path == "/printer/gcode/script" else ""
        if method == "POST" and script.startswith("SET_ZCOLOR FILENAME="):
            name = script.split("FILENAME=", 1)[1].split()[0]
            assert (host, name) in [(h, remote) for h, remote, _sha in self.uploads], "started a file never sent"
            self._reached(host, "start", name)
            self.starts.append((host, name))
            self._printing[host] = name
            return {"result": "ok"}
        return None

    def __call__(self, request, *args, **kwargs):
        parts = urllib.parse.urlsplit(getattr(request, "full_url", str(request)))
        host, body = parts.hostname, json.loads(getattr(request, "data", None) or b"null")
        method = (request.get_method() if hasattr(request, "get_method") else "GET").upper()
        if u1_roster.HOSTS.get(host) == AD5X and host not in self.offline:
            with self._lock:
                answer = self._ad5x(method, parts, body, host)
                if answer is not None:
                    self.requests.append((method, parts.geturl()))
                    return u1_roster._Reply(json.dumps(answer).encode())
        if method == "POST" and parts.path == "/printer/print/start" and host in u1_roster.HOSTS:
            self._reached(host, "start", (body or {}).get("filename")
                          or urllib.parse.parse_qs(parts.query).get("filename", [""])[0])
        return super().__call__(request, *args, **kwargs)

    def upload(self, st, upload_path, remote, upload_sha, job_path, *, failure):
        host = urllib.parse.urlsplit(st["moonraker_url"]).hostname
        self._reached(host, "upload", remote)
        self.on_upload(u1_roster.HOSTS[host])
        return super().upload(st, upload_path, remote, upload_sha, job_path, failure=failure)


class Shop:
    """The two-printer install: ``printers`` is the transport, ``spoolman`` the one Spoolman they share."""

    def __init__(self, root, offline=()):
        self.root = Path(root)
        self.archive = self.root / "archive"
        self.printers = TwoPrinters(offline)
        self.spoolman = spool_fixture.FakeSpoolman()
        self.on_slice = lambda printer: None
        self._messages = 0

    def _build_records(self):
        for printer in PRINTERS:
            state = STATES[printer]()
            state.update(moonraker_url=settings.view_for(printer)["services"]["moonraker_url"],
                         filament_slots={}, spool={})
            printer_state.save(state, printer)
            for slot, brand, material, color, grams in SPOOLS[printer]:
                made = spool_sync.create_spool(spool_sync.parse_new(f"{brand}, {material}, {color}, {grams}"),
                                               client=self.spoolman)
                spool_sync.bind_slot(slot, made["spool_id"], client=self.spoolman, mr=spool_fixture.fake_moonraker,
                                     printer_id=printer, push_screen_update=False)

            def first_slot_is_active(state):
                row = state["filament_slots"]["1"]
                state["spool"] = {"spoolman_id": row["spoolman_id"], "name": row["color"],
                                  "material": row["material"], "density": 1.24, "diameter_mm": 1.75}
            printer_state.update(first_slot_is_active, printer)

    @contextlib.contextmanager
    def open(self):
        """Install the shop for one test and check at the end that nothing went past the simulation."""
        state = self.root / "state"
        scratch = self.root / "tmp"  # print-now stops looking for a file's JOB.json at the temp root
        scratch.mkdir(parents=True)
        hosts = {"PRINTER_HARDWARE_STATE": "", "TMPDIR": str(scratch), "AD5X_SERIAL": "simulated",
                 "AD5X_CHECK_CODE": "simulated"}
        stub = harness.fake_orca_run(orca_adapter.subprocess.run, orca_adapter.ORCA_COMMAND)
        with contextlib.ExitStack() as stack:
            stack.enter_context(u1_roster.installed(self.root / "settings"))
            stack.enter_context(mock.patch.dict(os.environ, hosts))
            os.environ.pop("PRINT_HANDY_LAUNCH_DB", None)  # each printer's own launch database, as installed
            for target, name, value in (
                    (settings, "state_dir", lambda data=None: state), (_config, "state_dir", lambda: state),
                    (printer_state, "STATE_ROOT", str(state)), (printer_state, "read_purge_mode", lambda st: None),
                    (source_colors, "_mapping_store_path", lambda path=None: path or state / "colors.json"),
                    (gcode_bounds, "BOUNDS_CACHE", state / "bounds"), (print_records, "PLANS_DIR", state / "plans"),
                    (launch_print_now, "START_CLAIMS", state / "claims.json"),
                    (launch_print_now, "INTAKE_RECEIPTS", state / "receipts"),
                    (launch_print_now, "_zmod_version", lambda st: None),
                    (launch_print_now, "_upload_via_moonrakerctl", self.printers.upload),
                    (purge, "refresh_best_effort", lambda *a, **k: {}),
                    (spoolman_client, "request", lambda method, path, body=None, **k: self.spoolman(method, path, body)),
                    (orca_adapter.subprocess, "run", slicer(stub, lambda printer: self.on_slice(printer)))):
                stack.enter_context(mock.patch.object(target, name, value))
            stack.enter_context(patch_bound(jobs_common, "ARCHIVE", self.archive))
            stack.enter_context(patch_bound(jobs_store, "CONTEXT", state / "context.json"))
            stack.enter_context(patch_bound(launch_print_now, "record_start", lambda *a, **k: None))
            stack.enter_context(mock.patch("urllib.request.urlopen", side_effect=self.printers))
            self._build_records()
            yield self
        self.printers.assert_contained()

    def take_in(self, printer, model=CUBE, slot=2, title="Cube"):
        """A new job for one posted copy of ``model``, in its own intake folder; returns its JOB.json."""
        self._messages += 1
        source = mock.Mock(chat_id="shared-channel", thread_id=None)
        intake = jobs_store.intake_id_from_message(source, f"message-{self._messages}")
        folder = jobs_store.intake_folder(self.archive, title, intake)
        (folder / "source").mkdir(parents=True, exist_ok=False)
        local = folder / "source" / Path(model).name
        shutil.copy(model, local)
        row = printer_state.load(printer)["filament_slots"][str(slot)]
        pick = {"slot": slot, **{key: row[key] for key in ("color", "material", "spoolman_id")}}
        decisions = {"source_sha256": source_colors.inventory(local)["source_sha256"], "schema": "part_slots_v1",
                     "mode": "single_color", "selection": pick}
        path = folder / "JOB.json"
        path.write_text(json.dumps({
            "title": title, "model_id": "1", "downloaded_file": str(local), "printer_id": printer,
            "printer_model": MODELS[printer], "intake_id": intake, "color_schema": "part_slots_v1",
            "audit": {"plates": 1, "size_x": "20", "size_y": "20", "size_z": "20"},
            "color_decisions": decisions, "filament_selection": pick}))
        return path

    def sliced(self, printer, **kwargs):
        path = self.take_in(printer, **kwargs)
        jobs_slice.slice_job(path)
        return path

    def start(self, path, confirmed=None):
        """print-now on a job, its bed confirmed clear for exactly this file on this printer.

        Returns the outcome, or the refusal it ended with.
        """
        job = json.loads(Path(path).read_text())
        gcode = Path(job["gcode"])
        try:
            return launch_print_now.print_now(gcode, wait_s=1, bed_clear=file_sha256(gcode),
                                              bed_clear_printer=confirmed or job["printer_id"])
        except SystemExit as exc:
            return str(exc)
