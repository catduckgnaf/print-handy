"""A printer's personality: a TOML data file, laid over responses recorded from the real printer.

See ``personalities/*.toml`` and "Adding a personality" in the README for the format.
"""
from __future__ import annotations

import copy
import json
import os
import tomllib
from pathlib import Path

from .gcode import AMBIENT_C, Machine, Rules

HERE = Path(__file__).resolve().parents[1]
PERSONALITIES = HERE / "personalities"
KNOWN_KEYS = {"title", "recordings", "recorded", "printer_info", "server_info", "machine", "filament", "faults",
              "macros", "commands", "objects", "responses", "config", "demo"}


def recordings_root():
    """Where the recorded responses are: SIM_RECORDINGS in the container, tests/fixtures in a checkout."""
    configured = os.environ.get("SIM_RECORDINGS")
    return Path(configured) if configured else HERE.parents[1] / "tests" / "fixtures" / "printers"


def merge(base, extra):
    """extra laid over base, table by table; anything that is not a table replaces what was there."""
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


class Personality:
    def __init__(self, name, data):
        unknown = set(data) - KNOWN_KEYS
        if unknown:
            raise ValueError(f"personality {name}: unknown tables {sorted(unknown)}")
        self.name, self.title = name, data.get("title", name)
        recorded, self.objects = data.get("recorded", {}), {}

        def recording(file):
            path = recordings_root() / data["recordings"] / file
            return json.loads(path.read_text(encoding="utf-8"))["result"]

        for file in recorded.get("objects", ()):
            merge(self.objects, recording(file)["status"])
        merge(self.objects, data.get("objects", {}))
        self.printer_info, self.server_info = {}, {}
        for table in ("printer_info", "server_info"):
            if table in recorded:
                setattr(self, table, recording(recorded[table]))
            merge(getattr(self, table), data.get(table, {}))

        machine = data["machine"]
        self.gcodes_root = machine.get("gcodes_root", "/home/printer/printer_data/gcodes")
        self.unpack_3mf = machine.get("unpack_3mf", "")
        self.spoolman = bool(machine.get("spoolman", False))
        self.restart_s = float(machine.get("restart_s", 3))
        self.filament = data.get("filament", {})
        self.faults = data.get("faults", {})
        self.responses = data.get("responses", {})
        self.config = data.get("config", {})
        self.demo = data.get("demo", {})

        heaters = tuple(machine.get("heaters", ["extruder"]))
        self.heaters = (*heaters, "heater_bed")
        toolhead = self.objects.setdefault("toolhead", {})
        limits = None
        if machine.get("enforce_limits"):
            limits = {a: (toolhead["axis_minimum"][i], toolhead["axis_maximum"][i]) for i, a in enumerate("xyz")}
        hotend, bed = machine.get("hotend_rate", [3.0, 1.0]), machine.get("bed_rate", [0.6, 0.1])
        self.rules = Rules(
            heaters=heaters, tools=machine.get("tools", "single"), tool_count=machine.get("tool_count", 1),
            toolchange_s=machine.get("toolchange_s", 0.0), toolchange_home=machine.get("toolchange_home", {}),
            macros={k.upper(): v for k, v in data.get("macros", {}).items()},
            ignored=frozenset(data.get("commands", {}).get("ignored", ())), limits=limits,
            min_extrude_c=machine.get("min_extrude_c", 170.0),
            heat_rate={n: (bed if n == "heater_bed" else hotend)[0] for n in self.heaters},
            cool_rate={n: (bed if n == "heater_bed" else hotend)[1] for n in self.heaters})

    def machine(self):
        position = (*self.objects["toolhead"].get("position", ()), 0.0, 0.0, 0.0)[:3]
        return Machine(*position, homed=self.objects["toolhead"].get("homed_axes", ""),
                       heaters={name: [AMBIENT_C, 0.0] for name in self.heaters})

    def listed_objects(self):
        """/printer/objects/list: the status objects plus one gcode_macro per macro and vendor command."""
        macros = {f"gcode_macro {name}" for name in (*self.rules.macros, *self.rules.ignored)}
        return sorted({"gcode", "gcode_move", "webhooks", *self.objects} | macros)


def load(name):
    """A personality by name (personalities/<name>.toml) or by path to a .toml file."""
    path = Path(name) if str(name).endswith(".toml") else PERSONALITIES / f"{name}.toml"
    return Personality(path.stem, tomllib.loads(path.read_text(encoding="utf-8")))
