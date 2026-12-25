"""One simulated printer: Klipper's state machine, playing uploaded G-code on a scaled clock.

Everything here runs on the event loop's thread. ``advance()`` brings the printer up to the current
moment and is called by the ticker and before every request, so no answer is ever stale.

Two clocks: ``now`` is printer time (wall time multiplied by ``speed``) and drives motion, heat and
the durations Klipper reports. File dates and history start and end times are wall time, as the bot
compares them with its own clock.
"""
from __future__ import annotations

import ast
import asyncio
import copy
import json
import time
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import gcode
from .gcode import GcodeError
from .personality import merge
from .spoolman import Spoolman

TICK_S = 0.25
MAX_STEP_S = 1.0        # longest slice of printer time simulated at once
CONSOLE_LINES = 1000    # Moonraker's default gcode_store_size
REPAUSE_S = 2.0         # printer seconds until a resume onto an empty sensor pauses again
NOT_CONNECTED = "Klippy Host not connected"


@dataclass
class Job:
    name: str
    path: Path
    tool_map: dict
    started: float                 # wall time
    timeline: gcode.Timeline | None = None
    t: float = 0.0                 # printer seconds into the timeline
    index: int = 0                 # next event
    total: float = 0.0             # Klipper's total_duration
    paused_s: float = 0.0
    before_extrusion: float | None = None
    e0: float = 0.0
    e: float = 0.0
    pos: float = 0.0
    tool: int = 0
    used: dict = field(default_factory=dict)  # tool -> mm
    layer: int = 0                 # layer comments passed: the simulator's own count
    resumed_at: float = -1e9
    history: dict = field(default_factory=dict)


@dataclass
class Script:
    timeline: gcode.Timeline
    done: asyncio.Future
    t: float = 0.0
    index: int = 0


class Printer:
    def __init__(self, personality, data_dir, *, speed=30.0, spoolman_url=""):
        self.personality, self.data = personality, Path(data_dir)
        self.speed = float(speed)
        self.files = {"gcodes": self.data / "gcodes", "config": self.data / "config"}
        for root in self.files.values():
            root.mkdir(parents=True, exist_ok=True)
        for name, text in personality.config.items():
            target = self.files["config"] / name
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        self._load_records()
        self.spoolman = Spoolman(spoolman_url, self.records["spool_id"]) if personality.spoolman else None
        self.connections = set()   # each has .send(message) and .subscriptions
        self.console = deque(maxlen=CONSOLE_LINES)
        self.now, self._wall = 0.0, time.monotonic()
        self.lock = asyncio.Lock()  # Klipper's gcode mutex: one script at a time
        self._tasks = set()
        self.job, self.scripts = None, []
        self.klippy, self._back_at = "ready", None
        self._boot()

    # ---------------------------------------------------------------- records that survive a restart
    def _load_records(self):
        self._records_file = self.data / "records.json"
        self.records = {"history": [], "totals": {}, "database": {}, "spool_id": None, "next_job": 1}
        if self._records_file.exists():
            self.records.update(json.loads(self._records_file.read_text(encoding="utf-8")))
        for job in self.records["history"]:
            if job["status"] == "in_progress":  # the simulator stopped mid-print
                job.update(status="interrupted", end_time=time.time())

    def save_records(self):
        if self.spoolman:
            self.records["spool_id"] = self.spoolman.spool_id
        temporary = self._records_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.records), encoding="utf-8")
        temporary.replace(self._records_file)

    # ---------------------------------------------------------------- Klipper's life
    def _boot(self):
        """Klipper's state right after it starts."""
        self.machine = self.personality.machine()
        self.objects = copy.deepcopy(self.personality.objects)
        merge(self.objects, {"webhooks": {"state": "ready", "state_message": "Printer is ready"}})
        self.objects["print_stats"] = {}
        self.objects.setdefault("exclude_object", {"objects": [], "excluded_objects": [], "current_object": None})
        self.objects["display_status"] = {"progress": 0.0, "message": ""}
        self.fan = 0.0
        if self.spoolman:
            self.spoolman.highest = 0.0  # the extruder counts from zero again, so the next print is charged in full
        self._reset_stats()

    def _reset_stats(self, state="standby"):
        self.state, self.message = state, ""
        self.info = {"total_layer": None, "current_layer": None}
        self.last = Job("", Path(), {}, 0.0)  # what print_stats shows between jobs
        self._refresh()

    def klippy_down(self, seconds=None):
        """The host loses Klipper: a restart comes back by itself, a lost connection when told to."""
        self._end_job("klippy_disconnect", state=None)
        self._abort_scripts(NOT_CONNECTED)
        self.klippy = "disconnected"
        self._back_at = None if seconds is None else time.monotonic() + seconds
        for connection in self.connections:
            connection.subscriptions = {}
        self.notify("notify_klippy_disconnected")

    def klippy_up(self):
        self.klippy, self._back_at = "ready", None
        self._boot()
        self.notify("notify_klippy_ready")

    def shutdown(self, message):
        """M112 or a firmware fault: Klipper answers, but takes no commands until it is restarted."""
        if self.klippy != "ready":
            return
        self.klippy = "shutdown"
        self.objects["webhooks"] = {"state": "shutdown", "state_message": message}
        self.respond(f"!! {message}")
        self._end_job("klippy_shutdown", state=None)
        for heater in self.machine.heaters.values():
            heater[1] = 0.0
        self._abort_scripts(message)
        self._changed()
        self.notify("notify_klippy_shutdown")

    def _abort_scripts(self, message):
        scripts, self.scripts = self.scripts, []
        for script in scripts:
            if not script.done.done():
                script.done.set_exception(GcodeError(message))

    # ---------------------------------------------------------------- clock
    def advance(self):
        wall = time.monotonic()
        left, self._wall = (wall - self._wall) * self.speed, wall
        if self._back_at is not None and wall >= self._back_at:
            self.klippy_up()
        if self.klippy == "disconnected":
            return
        size = max(MAX_STEP_S, left / 200)
        while left > 0:
            step = min(size, left)
            left -= step
            self._step(step)
        self._refresh()

    def _step(self, seconds):
        self.now += seconds
        rules = self.personality.rules
        for name, heater in self.machine.heaters.items():
            heater[0] = gcode.ramp(*heater, seconds, rules.heat_rate[name], rules.cool_rate[name])
        for script in list(self.scripts):
            script.t += seconds
            self._play_script(script)
        if self.job:
            self._play_job(seconds)

    async def tick(self):
        while True:
            self.advance()
            self.publish()
            if self.spoolman:
                self.report_usage()
            await asyncio.sleep(TICK_S)

    def _background(self, work):
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ---------------------------------------------------------------- scripts
    async def run(self, text):
        """Run a console script as Moonraker does: returns when Klipper finished it, raises GcodeError."""
        async with self.lock:
            self.advance()
            if self.klippy != "ready":
                raise GcodeError(self.objects["webhooks"]["state_message"] if self.klippy == "shutdown"
                                 else NOT_CONNECTED)
            for line in text.splitlines():
                self.console.append({"message": line, "time": time.time(), "type": "command"})
            timeline = gcode.Interpreter(self.personality.rules, self.machine, self).script(text)
            script = Script(timeline, asyncio.get_running_loop().create_future())
            self.scripts.append(script)
            self._play_script(script)
            self._refresh()
            self.publish()
            await script.done

    def _play_script(self, script):
        events = script.timeline.events
        while script in self.scripts and script.index < len(events) and events[script.index][0] <= script.t:
            _t, kind, value = events[script.index]
            script.index += 1
            if kind == "error":
                self.respond(f"!! {value}")
                self.scripts.remove(script)
                script.done.set_exception(GcodeError(value))
                return
            if kind == "start_file":
                self._adopt(script.timeline.machine)
            self._apply(kind, value)
        if script in self.scripts and script.t >= script.timeline.duration:
            self.scripts.remove(script)
            if not self.job:
                self._adopt(script.timeline.machine)
            script.done.set_result(None)

    def _adopt(self, machine):
        """Take over position and modes from an interpreter; heaters stay on the live clock."""
        heaters, self.machine = self.machine.heaters, copy.deepcopy(machine)
        self.machine.heaters = heaters

    # ---------------------------------------------------------------- what the interpreter asks
    def meshes(self):
        return self.objects.get("bed_mesh", {}).get("profiles", {})

    def file(self, name):
        """Metadata of a printable file, or Klipper's refusal to start it."""
        if self.job:
            raise GcodeError("SD busy")
        path = self.path("gcodes", name)
        if path is None or not path.is_file():
            raise GcodeError("Unable to open file")
        if name.endswith(".3mf"):
            path = self._unpack(name, path)
        return gcode.metadata(path)

    def path(self, root, name):
        """The file a request names, or None when the root is unknown or the name leaves it."""
        base = self.files.get(root)
        if base is None or not name:
            return None
        path = (base / name).resolve()
        return path if path.is_relative_to(base.resolve()) else None

    def _printed_name(self, name):
        """ZMod prints X.gcode.3mf from the G-code it unpacks to 3mf_print/X.gcode."""
        folder = self.personality.unpack_3mf
        return f"{folder}/{Path(name).name[:-len('.3mf')]}" if folder and name.endswith(".gcode.3mf") else name

    def _unpack(self, name, package):
        target = self.path("gcodes", self._printed_name(name))
        if target == package:
            raise GcodeError("Unable to open file")
        try:
            with zipfile.ZipFile(package) as archive:
                inner = sorted(n for n in archive.namelist() if n.startswith("Metadata/") and n.endswith(".gcode"))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(inner[0]))
        except (zipfile.BadZipFile, IndexError):
            raise GcodeError("Unable to open file") from None
        return target

    # ---------------------------------------------------------------- the print
    def _start_file(self, name, tool_map):
        name = self._printed_name(name)
        path = self.path("gcodes", name)
        self._reset_stats("printing")
        tool = min(tool_map) if tool_map else 0
        self.machine.tool = tool
        job = self.job = self.last = Job(name, path, tool_map, time.time(), tool=tool, used={tool: 0.0},
                                         e0=self.machine.e, e=self.machine.e)
        self.objects["exclude_object"] = {"objects": [], "excluded_objects": [], "current_object": None}
        self._feed(tool)
        record = job.history = {
            "job_id": f"{self.records['next_job']:06d}", "user": "No User", "filename": name, "status": "in_progress",
            "start_time": job.started, "end_time": None, "print_duration": 0.0, "total_duration": 0.0,
            "filament_used": 0.0, "metadata": gcode.metadata(path), "auxiliary_data": [], "exists": True}
        self.records["next_job"] += 1
        self.records["history"].append(record)
        self.save_records()
        self._changed()
        self.notify("notify_history_changed", {"action": "added", "job": record})
        self._background(self._read_file(job))

    async def _read_file(self, job):
        """Interpret the file off the loop; the print's clock starts when that is done."""
        reader = gcode.Interpreter(self.personality.rules, self.machine, self)
        try:
            timeline = await asyncio.to_thread(reader.file, job.path)
        except Exception as exc:  # a simulator fault must show up as a failed print, not a silent hang
            print(f"simulator: could not read {job.name}: {exc!r}", flush=True)
            if self.job is job:
                self._fail(f"simulator could not read the file: {exc!r}")
            return
        self.advance()
        job.timeline = timeline

    def _play_job(self, seconds):
        job = self.job
        if job.timeline is None:
            return
        job.total += seconds
        if self.state == "paused":
            job.paused_s += seconds
            return
        end = job.t + seconds
        events = job.timeline.events
        while job.index < len(events) and events[job.index][0] <= end:
            t, kind, value = events[job.index]
            job.index += 1
            self._move_to(job, t)
            if kind == "error":
                self._fail(value)
            else:
                self._apply(kind, value)
            if self.job is not job or self.state == "paused":
                return
        self._move_to(job, min(end, job.timeline.duration))
        if self.now - job.resumed_at > REPAUSE_S and self._starved(job.tool):
            self.respond(*self.personality.faults.get("runout", {}).get("console", ()))
            self._pause()
        elif job.t >= job.timeline.duration:
            self._adopt(job.timeline.machine)
            self._end_job("completed", state="complete")

    def _move_to(self, job, t):
        job.t = t
        job.pos, self.machine.x, self.machine.y, self.machine.z, e = job.timeline.at(t)
        job.used[job.tool] = job.used.get(job.tool, 0.0) + e - job.e
        job.e = self.machine.e = e
        if job.before_extrusion is None and e - job.e0 > 1e-7:
            job.before_extrusion = job.total - job.paused_s
        if self.spoolman:
            self.spoolman.extruded(e)

    def _fail(self, message):
        self.respond(f"!! {message}")
        self.message = message
        for heater in self.machine.heaters.values():  # virtual_sdcard's default on_error_gcode
            heater[1] = 0.0
        self._end_job("error", state="error")

    def _end_job(self, status, state):
        """Close the running job. state None leaves print_stats as it is (Klipper went away)."""
        job, self.job = self.job, None
        if job is None:
            return
        if state:
            self.state = state
        self._refresh()
        stats = self.objects["print_stats"]
        record = job.history
        record.update(status=status, end_time=time.time(), exists=job.path.is_file(),
                      **{k: stats[k] for k in ("print_duration", "total_duration", "filament_used")})
        if self.spoolman and self.spoolman.spool_id is not None:
            record["auxiliary_data"] = [{"provider": "spoolman", "name": "spool_ids", "units": None,
                                         "value": [self.spoolman.spool_id], "description": "Spool IDs used"}]
        totals = self.records["totals"]
        for key, field_name in (("total_time", "total_duration"), ("total_print_time", "print_duration"),
                                ("total_filament_used", "filament_used")):
            totals[key] = totals.get(key, 0.0) + record[field_name]
        totals["total_jobs"] = totals.get("total_jobs", 0) + 1
        totals["longest_job"] = max(totals.get("longest_job", 0.0), record["total_duration"])
        totals["longest_print"] = max(totals.get("longest_print", 0.0), record["print_duration"])
        self.save_records()
        if self.spoolman:
            self.report_usage(force=True)
        self._changed()
        self.notify("notify_history_changed", {"action": "finished", "job": record})

    def _pause(self):
        if self.job and self.state == "printing":
            self.state = "paused"
            self._changed()

    # ---------------------------------------------------------------- what a command does
    def _apply(self, kind, value):
        getattr(self, "_on_" + kind)(value)

    def _on_target(self, value):
        name, target = value
        self.machine.heaters[name][1] = target

    def _on_homed(self, axes):
        self.machine.homed = axes

    def _on_tool(self, tool):
        self.machine.tool = tool
        if self.job:
            self.job.tool = tool
        self._feed(tool)

    def _on_layer(self, _value):
        if self.job:
            self.job.layer += 1

    def _on_info(self, given):
        total, info = given.get("TOTAL_LAYER"), self.info
        if total == 0:
            info.update(total_layer=None, current_layer=None)
        elif total is not None and total != info["total_layer"]:
            info.update(total_layer=total, current_layer=0)
        current = given.get("CURRENT_LAYER")
        if current is not None and info["total_layer"] is not None:
            info["current_layer"] = min(current, info["total_layer"])

    def _on_console(self, line):
        self.respond(line)

    def _on_display(self, text):
        self.objects["display_status"]["message"] = text

    def _on_fan(self, speed):
        self.fan = speed

    def _on_mesh(self, value):
        action, name = value
        mesh = self.objects.setdefault("bed_mesh", {"profiles": {}})
        if action == "remove":
            mesh["profiles"].pop(name, None)
            return
        if action == "save":
            mesh["profiles"].setdefault(name, {})
        mesh["profile_name"] = name

    def _on_object(self, item):
        if item:
            self.objects["exclude_object"]["objects"].append(item)

    def _on_exclude(self, name):
        if name:
            self.objects["exclude_object"]["excluded_objects"].append(name.upper())

    def _on_sensor(self, value):
        name, enabled = value
        for key, sensor in self.objects.items():
            if key.startswith("filament_") and key.endswith(" " + name):
                sensor["enabled"] = enabled

    def _on_variable(self, value):
        name, text = value
        try:
            parsed = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            parsed = text
        self.objects.setdefault("save_variables", {}).setdefault("variables", {})[name] = parsed

    def _on_pin(self, value):
        name, level = value
        for key in self.objects:
            if key.endswith("_pin " + name):
                self.objects[key]["value"] = level

    def _on_patch(self, patch):
        """A macro's ``set`` table: write fields of an object, or of one row of a list in it."""
        target = self.objects.setdefault(patch["object"], {})
        if "list" in patch:
            rows = [row for row in target.get(patch["list"], ())
                    if all(str(row.get(k)) == v for k, v in patch["match"].items())]
        else:
            rows = [target]
        for row in rows:
            merge(row, patch["values"])

    def _on_start_file(self, value):
        self._start_file(*value)

    def _on_reset_file(self, _value):
        self._end_job("cancelled", state="standby")
        self._reset_stats()
        self._changed()

    def _on_cancel(self, _value):
        self._end_job("cancelled", state="cancelled")

    def _on_pause(self, _value):
        if self.job and self.state == "paused":
            self.respond("// Print already paused")
        self._pause()

    def _on_resume(self, _value):
        if not (self.job and self.state == "paused"):
            self.respond("// Print is not paused, resume aborted")
            return
        self.state, self.message = "printing", ""
        self.job.resumed_at = self.now
        self._changed()

    def _on_shutdown(self, message):
        self.shutdown(message)

    def _on_restart(self, _value):
        self.klippy_down(self.personality.restart_s)

    # ---------------------------------------------------------------- filament
    def slot(self, tool):
        """The filament position (1-based) a tool prints from."""
        tool_map = self.last.tool_map
        return tool_map.get(tool, tool + 1)

    def _sensor(self, tool):
        """The filament sensor object a tool's filament passes, or None."""
        sensors = self.personality.filament.get("sensors", ())
        if not sensors:
            return None
        return self.objects.get(sensors[tool if len(sensors) > 1 and tool < len(sensors) else 0])

    def _slot_row(self, slot):
        settings = self.personality.filament
        for row in self.objects.get(settings.get("slot_object"), {}).get("slots", ()):
            if str(row.get("ID")) == str(slot):
                return row
        return None

    def _feed(self, tool):
        """A feeder printer loads the tool's slot: its channel fields and the head sensor follow."""
        if self.personality.rules.tools != "slots":
            return
        slot = self.slot(tool)
        for channel in self.personality.filament.get("channels", ()):
            name, _, item = channel.rpartition(".")
            self.objects.setdefault(name, {})[item] = slot
        row, sensor = self._slot_row(slot), self._sensor(tool)
        if row and sensor:
            sensor["filament_detected"] = row.get("hasFilament") is True

    def _starved(self, tool):
        sensor = self._sensor(tool)
        return bool(sensor) and sensor.get("enabled") is True and sensor.get("filament_detected") is False

    def set_filament(self, slot, present, *, slot_present=None):
        """Load or empty one filament position. slot_present: what the feeder's own switch says."""
        row = self._slot_row(slot)
        if row:
            row["hasFilament"] = present if slot_present is None else slot_present
        slots = self.personality.rules.tools == "slots"
        sensor = self._sensor(0 if slots else slot - 1)
        if sensor and (not slots or slot == self.slot(self.machine.tool)):
            sensor["filament_detected"] = present
        self._changed()

    # ---------------------------------------------------------------- faults
    def fault(self, name):
        """A pause the printer decided on: its console lines, its message, then the pause."""
        settings = self.personality.faults.get(name, {})
        self.message = settings.get("message", "")
        self.respond(*settings.get("console", ()))
        self._pause()

    def fail(self, message):
        if not self.job:
            raise GcodeError("no print is running")
        self._fail(message)

    # ---------------------------------------------------------------- what the printer reports
    def respond(self, *lines):
        for line in lines:
            self.console.append({"message": line, "time": time.time(), "type": "response"})
            self.notify("notify_gcode_response", line)

    def _refresh(self):
        m, job, objects = self.machine, self.last, self.objects
        rules = self.personality.rules
        active = self.job is not None and self.state == "printing"
        used = job.e - job.e0
        warmup = job.total - job.paused_s if job.before_extrusion is None else job.before_extrusion
        objects["print_stats"].update(
            filename=job.name, total_duration=job.total,
            print_duration=max(0.0, job.total - job.paused_s - warmup), filament_used=used,
            state=self.state, message=self.message, info=dict(self.info))
        size = job.history["metadata"]["size"] if job.name else 0
        progress = min(1.0, job.pos / size) if size else 0.0
        if self.state == "complete":
            progress = 1.0
        merge(objects.setdefault("virtual_sdcard", {}), {
            "file_path": f"{self.personality.gcodes_root}/{job.name}" if self.job else None, "progress": progress,
            "is_active": active, "file_position": int(progress * size), "file_size": size})
        objects["display_status"]["progress"] = progress
        for name, (temperature, target) in m.heaters.items():
            merge(objects.setdefault(name, {}), {"temperature": round(temperature, 2), "target": target,
                                                 "power": 0.5 if target else 0.0})
            if name != "heater_bed":
                objects[name]["can_extrude"] = temperature >= rules.min_extrude_c
        position = [m.x, m.y, m.z, m.e]
        head = rules.heaters[m.tool] if rules.tools == "toolheads" else rules.heaters[0]
        merge(objects["toolhead"], {"homed_axes": m.homed, "position": position, "extruder": head,
                                    "print_time": self.now, "estimated_print_time": self.now})
        merge(objects.setdefault("gcode_move", {}), {
            "gcode_position": list(position), "position": list(position), "absolute_coordinates": m.absolute,
            "absolute_extrude": m.e_absolute, "speed": m.feed * 60, "speed_factor": 1.0, "extrude_factor": 1.0,
            "homing_origin": [0.0, 0.0, 0.0, 0.0]})
        objects["idle_timeout"] = {"state": "Printing" if active or self.scripts else "Ready",
                                   "printing_time": job.total if active else 0.0}
        objects["pause_resume"] = {"is_paused": self.state == "paused"}
        objects["fan"] = {"speed": self.fan, "rpm": None}

    def query(self, wanted):
        """{object: [fields] or None} as Klipper answers it: {} for an object it does not have."""
        out = {}
        for name, fields in wanted.items():
            found = self.objects.get(name, {})
            out[name] = found if fields is None or not found else {f: found.get(f) for f in fields}
        return copy.deepcopy(out)

    # ---------------------------------------------------------------- websocket
    def notify(self, method, *arguments):
        for connection in list(self.connections):
            connection.send({"jsonrpc": "2.0", "method": method, "params": list(arguments)})

    def _changed(self):
        """A state change goes out at once, so a short state is never lost between two ticks."""
        self._refresh()
        self.publish()

    def publish(self):
        """Send each subscriber the fields that changed since it was last told."""
        for connection in list(self.connections):
            changed = {}
            for name, fields in self.query(connection.subscriptions).items():
                sent = connection.sent.setdefault(name, {})
                new = {k: v for k, v in fields.items() if k not in sent or sent[k] != v}
                if new:
                    changed[name] = new
                    sent.update(new)
            if changed:
                connection.send({"jsonrpc": "2.0", "method": "notify_status_update", "params": [changed, self.now]})

    # ---------------------------------------------------------------- spools
    def set_spool(self, spool_id):
        self.report_usage(force=True)
        self.spoolman.spool_id = spool_id
        self.save_records()
        self.notify("notify_active_spool_set", {"spool_id": spool_id})

    def report_usage(self, force=False):
        usage = self.spoolman.due(force)
        if usage:
            self._background(self._send_usage(usage))

    async def _send_usage(self, usage):
        for spool, length in await asyncio.to_thread(self.spoolman.report, usage):
            self.spoolman.pending[spool] = self.spoolman.pending.get(spool, 0.0) + length

    # ---------------------------------------------------------------- control
    def reset(self, everything=False):
        """Back to a cold, idle, loaded printer. everything: forget files, history and database too."""
        if self.job:
            self._end_job("cancelled", state="standby")
        self._abort_scripts("simulator reset")
        if everything:
            for root in self.files.values():
                for path in sorted(root.rglob("*"), reverse=True):
                    path.rmdir() if path.is_dir() else path.unlink()
            for name, text in self.personality.config.items():
                (self.files["config"] / name).parent.mkdir(parents=True, exist_ok=True)
                (self.files["config"] / name).write_text(text, encoding="utf-8")
            self.records = {"history": [], "totals": {}, "database": {}, "spool_id": None, "next_job": 1}
            if self.spoolman:
                self.spoolman.spool_id, self.spoolman.pending = None, {}
            self.console.clear()
            self.save_records()
        was_down, self.klippy, self._back_at = self.klippy != "ready", "ready", None
        self._boot()
        self._changed()
        if was_down:
            self.notify("notify_klippy_ready")

    def summary(self):
        """/_sim/state: the simulator's own view, including what Moonraker would not say."""
        job = self.last
        return {"personality": self.personality.name, "speed": self.speed, "klippy": self.klippy,
                "state": self.state, "message": self.message, "filename": job.name,
                "progress": self.objects["virtual_sdcard"]["progress"], "layer": job.layer,
                "reading_file": bool(self.job and job.timeline is None),
                "printer_seconds": round(job.t, 1),
                "printer_seconds_total": round(job.timeline.duration, 1) if job.timeline else None,
                "tool": self.machine.tool, "tool_map": job.tool_map,
                "used_mm_by_tool": {t: round(mm, 2) for t, mm in job.used.items()},
                "used_mm_by_slot": {self.slot(t): round(mm, 2) for t, mm in job.used.items()},
                "heaters": {n: {"temperature": round(t, 1), "target": goal}
                            for n, (t, goal) in self.machine.heaters.items()},
                "active_spool": self.spoolman.spool_id if self.spoolman else None,
                "spoolman_error": self.spoolman.error if self.spoolman else None}
