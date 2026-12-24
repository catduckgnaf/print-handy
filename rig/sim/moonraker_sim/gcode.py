"""G-code read the way Klipper reads it, turned into a timed list of what happens.

``Interpreter`` runs a file or a console script against a copy of the machine's state and returns a
``Timeline``: position samples and events (heater targets, homing, tool changes, console lines,
pauses, errors), each stamped with the printer second it happens at. ``printer.Printer`` plays the
timeline back on its scaled clock. Both a 30 MB print and a one-line ``M140 S60`` go through here,
so a macro behaves the same from a file and from the console.

Timing is distance over feed rate plus heater ramps. Acceleration is ignored, so a simulated print
is somewhat shorter than the slicer's estimate.
"""
from __future__ import annotations

import bisect
import copy
import math
import re
from array import array
from dataclasses import dataclass, field

AMBIENT_C = 25.0
HOME_S = 12.0          # one G28
MESH_S = 60.0          # one BED_MESH_CALIBRATE
SAMPLE_EVERY_S = 1.0   # position sample spacing in printer seconds
MAX_MACRO_DEPTH = 12

_COMPACT = re.compile(r"([GMT]\d+(?:\.\d+)?)(?=[A-Z])")
_WORDS = re.compile(r"([A-Z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")
_PARAM = re.compile(r"([A-Za-z_]\w*)=(\"[^\"]*\"|'[^']*'|\S+)")
_FIELD = re.compile(r"\{([\w.]+)(?:\|([^}]*))?\}")
_TOOL = re.compile(r"T(\d+)")
_AXIS = re.compile(r"[XYZ][-+.\d]*")

# Commands a stock Klipper accepts that change nothing this simulator reports.
IGNORED = frozenset("""
G21 M18 M73 M105 M110 M114 M115 M204 M220 M221 M400 BED_MESH_OUTPUT BED_MESH_MAP CLEAR_PAUSE DUMP_TMC
EXCLUDE_OBJECT_END EXCLUDE_OBJECT_START GET_POSITION SET_FAN_SPEED SET_GCODE_OFFSET SET_IDLE_TIMEOUT
SET_KINEMATIC_POSITION SET_LED SET_PRESSURE_ADVANCE SET_RETRACTION SET_VELOCITY_LIMIT STATUS SAVE_CONFIG
""".split())


class GcodeError(Exception):
    """A command the printer refuses; the text is what Klipper prints after ``!! ``."""


@dataclass
class Machine:
    """The machine state commands act on: where the head is and how hot things are."""
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    e: float = 0.0             # total extruded, never reset
    e_word: float = 0.0        # the E position G-code sees (G92 resets it)
    absolute: bool = True
    e_absolute: bool = True
    feed: float = 25.0         # mm/s
    homed: str = ""
    tool: int = 0
    heaters: dict = field(default_factory=dict)  # name -> [temperature, target]


@dataclass
class Rules:
    """What the interpreter needs to know about one printer. Built from a personality."""
    heaters: tuple = ("extruder",)       # hotend object per physical extruder
    tools: str = "single"                # single | slots | toolheads
    tool_count: int = 1
    toolchange_s: float = 0.0
    toolchange_home: dict = field(default_factory=dict)  # axis -> error text
    macros: dict = field(default_factory=dict)
    ignored: frozenset = frozenset()
    limits: dict | None = None           # axis -> (min, max); None: not enforced
    min_extrude_c: float = 170.0
    heat_rate: dict = field(default_factory=dict)  # heater -> degrees per printer second
    cool_rate: dict = field(default_factory=dict)


class Timeline:
    def __init__(self):
        self.events = []  # (t, kind, value), in order
        self.t, self.pos = array("d"), array("d")
        self.x, self.y, self.z, self.e = array("d"), array("d"), array("d"), array("d")
        self.duration = 0.0
        self.machine = None  # the state after the last command

    def at(self, t):
        """(file position, x, y, z, e) at printer second t, interpolated."""
        i = bisect.bisect_right(self.t, t)
        columns = (self.pos, self.x, self.y, self.z, self.e)
        if i == 0:
            return tuple(c[0] for c in columns)
        if i >= len(self.t):
            return tuple(c[-1] for c in columns)
        t0, t1 = self.t[i - 1], self.t[i]
        f = (t - t0) / (t1 - t0) if t1 > t0 else 1.0
        return tuple(c[i - 1] + (c[i] - c[i - 1]) * f for c in columns)


def ramp(temperature, target, seconds, heat, cool):
    """Heater temperature after ``seconds``: a straight ramp to the target (ambient when off)."""
    goal = target if target > 0 else AMBIENT_C
    if temperature < goal:
        return min(goal, temperature + heat * seconds)
    return max(goal, temperature - cool * seconds)


def params(text):
    return {k.upper(): v.strip("\"'") for k, v in _PARAM.findall(text)}


class Interpreter:
    """``lookup`` answers what a macro or a start may ask of the printer:

    ``lookup.file(name)`` -> metadata dict, or raises GcodeError when it cannot be printed;
    ``lookup.meshes()`` -> saved bed mesh names.
    """

    def __init__(self, rules, machine, lookup):
        self.rules, self.lookup = rules, lookup
        self.m = copy.deepcopy(machine)
        self.out = Timeline()
        self.t = 0.0
        self.pos = 0
        self.stop = False
        self._warm = {}         # heater -> the time its temperature in self.m was true
        self._hot = False       # the active hotend is known to be above min_extrude_c
        self._selected = False  # a T<n> already ran
        self._running = []      # macro names being expanded
        self._modes = {}
        self._box = [bound for axis in "xyz" for bound in rules.limits[axis]] if rules.limits else None
        self._sample()

    # ---------------------------------------------------------------- entry points
    def script(self, text):
        return self._run((0, line) for line in text.splitlines())

    def file(self, path):
        with open(path, "rb") as handle:
            def lines():
                pos = 0
                for raw in handle:
                    pos += len(raw)
                    yield pos, raw.decode("utf-8", "replace")
            return self._run(lines())

    def _run(self, lines):
        try:
            for self.pos, raw in lines:
                self._line(raw)
                if self.stop:
                    break
        except GcodeError as exc:
            self._event("error", str(exc))
        self._sample()
        for name in self.m.heaters:
            self._settle(name)
        self.out.duration, self.out.machine = self.t, self.m
        return self.out

    # ---------------------------------------------------------------- recording
    def _sample(self):
        out, m = self.out, self.m
        for column, value in ((out.t, self.t), (out.pos, self.pos), (out.x, m.x), (out.y, m.y),
                              (out.z, m.z), (out.e, m.e)):
            column.append(value)

    def _event(self, kind, value=None):
        self._sample()
        self.out.events.append((self.t, kind, value))

    # ---------------------------------------------------------------- one line
    def _line(self, raw):
        if raw.startswith(("G1 ", "G0 ")):
            self._move(raw[3:].partition(";")[0])
            return
        if raw[:1] == ";":
            if raw.startswith((";LAYER_CHANGE", ";LAYER:")):
                self._event("layer")
            return
        line = raw.partition(";")[0].strip()
        if not line:
            return
        name, _, rest = line.partition(" ")
        if name in ("G1", "G0"):
            self._move(rest)
            return
        name = name.upper()
        compact = _COMPACT.match(name)
        if compact:
            line = line[:compact.end()] + " " + line[compact.end():]
            name, _, rest = line.partition(" ")
            name = name.upper()
        macro = self.rules.macros.get(name)
        if macro is not None and name not in self._running:
            self._macro(name, macro, params(rest))
            return
        handler = getattr(self, "_do_" + name.lower(), None)
        if handler is not None:
            handler(rest.strip())
        elif _TOOL.fullmatch(name) and int(name[1:]) < self.rules.tool_count and self.rules.tools != "single":
            self._tool(int(name[1:]))
        elif name not in IGNORED and name not in self.rules.ignored:
            self._event("console", f'// Unknown command:"{name}"')

    def _macro(self, name, macro, given):
        if len(self._running) >= MAX_MACRO_DEPTH:
            raise GcodeError(f"Macro {name} called recursively")

        def value(match):
            key, default = match.group(1), match.group(2)
            scope, _, item = key.rpartition(".")
            if scope == "file":
                found = self.lookup.file(given.get("FILENAME", "")).get(item)
            else:
                found = given.get(item)
            if found is None:
                found = default
            if found is None:
                raise GcodeError(f"Error evaluating 'gcode_macro {name}:gcode': {item} is required")
            if scope == "mesh":  # the mesh's name when it is saved, else blank
                return found if found in self.lookup.meshes() else ""
            return str(found)

        def fill(node):
            if isinstance(node, str):
                return _FIELD.sub(value, node)
            if isinstance(node, dict):
                return {k: fill(v) for k, v in node.items()}
            return node

        for patch in macro.get("set", ()):
            self._event("patch", fill(patch))
        self._running.append(name)
        try:
            for line in macro.get("gcode", "").strip().splitlines():
                text = fill(line.strip())
                if macro.get("tool_map") and text.startswith("SDCARD_PRINT_FILE"):
                    text += "".join(f" {k}={v}" for k, v in given.items() if _TOOL.fullmatch(k))
                self._line(text)
        finally:
            self._running.pop()

    # ---------------------------------------------------------------- motion
    def _move(self, rest, arc=None):
        m = self.m
        x, y, z, de = m.x, m.y, m.z, 0.0
        i = j = 0.0
        try:  # nearly every line of a file is a plain "X1 Y2 E.3"
            words = [(word[0], float(word[1:])) for word in rest.split()]
        except ValueError:
            words = [(letter, float(number)) for letter, number in _WORDS.findall(rest.upper())]
        for letter, v in words:
            if letter == "X":
                x = v if m.absolute else m.x + v
            elif letter == "Y":
                y = v if m.absolute else m.y + v
            elif letter == "Z":
                z = v if m.absolute else m.z + v
            elif letter == "E":
                de = v - m.e_word if m.absolute and m.e_absolute else v
            elif letter == "F":
                if v <= 0:
                    raise GcodeError(f"Invalid speed in 'G1 {rest}'")
                m.feed = v / 60.0
            elif letter == "I":
                i = v
            elif letter == "J":
                j = v
        dx, dy, dz = x - m.x, y - m.y, z - m.z
        if dx or dy or dz:
            box = self._box
            if m.homed != "xyz" or (box and not (box[0] <= x <= box[1] and box[2] <= y <= box[3]
                                                 and box[4] <= z <= box[5])):
                self._check_reach(x, y, z, de, dx, dy, dz)
            flat = _arc_length(dx, dy, i, j, arc) if arc else math.hypot(dx, dy)
            distance = math.hypot(flat, dz) if dz else flat
        else:
            distance = abs(de)
        if de > 0 and not self._hot:
            self._check_hot()
        m.x, m.y, m.z = x, y, z
        m.e += de
        m.e_word += de
        if distance:
            self.t += distance / m.feed
            if self.t - self.out.t[-1] >= SAMPLE_EVERY_S:
                self._sample()

    def _check_reach(self, x, y, z, de, dx, dy, dz):
        where = f"{x:.3f} {y:.3f} {z:.3f} [{self.m.e + de:.3f}]"
        limits = self.rules.limits
        for axis, delta, end in (("x", dx, x), ("y", dy, y), ("z", dz, z)):
            if not delta:
                continue
            if axis not in self.m.homed:
                raise GcodeError(f"Must home axis first: {where}")
            if limits and not limits[axis][0] <= end <= limits[axis][1]:
                raise GcodeError(f"Move out of range: {where}")

    def _do_g0(self, rest):
        self._move(rest)

    _do_g1 = _do_g0

    def _do_g2(self, rest):
        self._move(rest, arc="cw")

    def _do_g3(self, rest):
        self._move(rest, arc="ccw")

    def _do_g4(self, rest):
        words = dict(_WORDS.findall(rest.upper()))
        self.t += float(words.get("P", 0)) / 1000.0 + float(words.get("S", 0))
        self._sample()

    def _do_g28(self, rest):
        axes = {w[0].lower() for w in rest.upper().split() if _AXIS.fullmatch(w)} or set("xyz")
        self.t += HOME_S
        self.m.homed = "".join(a for a in "xyz" if a in axes or a in self.m.homed)
        if "z" in axes:
            self.m.z = 5.0
        self._event("homed", self.m.homed)

    def _do_g90(self, _rest):
        self.m.absolute = True

    def _do_g91(self, _rest):
        self.m.absolute = False

    def _do_m82(self, _rest):
        self.m.e_absolute = True

    def _do_m83(self, _rest):
        self.m.e_absolute = False

    def _do_g92(self, rest):
        words = dict(_WORDS.findall(rest.upper()))
        if "E" in words:
            self.m.e_word = float(words["E"])
        elif not words:
            self.m.e_word = 0.0

    def _do_m84(self, _rest):
        self.m.homed = ""
        self._event("homed", "")

    def _do_save_gcode_state(self, rest):
        m = self.m
        self._modes[params(rest).get("NAME", "default")] = (m.absolute, m.e_absolute, m.e_word)

    def _do_restore_gcode_state(self, rest):
        saved = self._modes.get(params(rest).get("NAME", "default"))
        if saved is None:
            raise GcodeError(f"Unknown g-code state: {params(rest).get('NAME', 'default')}")
        self.m.absolute, self.m.e_absolute, self.m.e_word = saved

    # ---------------------------------------------------------------- tools
    def _tool(self, tool):
        m = self.m
        if self.rules.tools == "toolheads":
            for axis, text in self.rules.toolchange_home.items():
                # The first selection of a file happens before Z is homed on the only toolhead
                # printer known here (its own start does that); a change to another head may not.
                if axis not in m.homed and (axis != "z" or (self._selected and tool != m.tool)):
                    raise GcodeError(text)
        if tool != m.tool or not self._selected:
            if tool != m.tool:
                self.t += self.rules.toolchange_s
            self._hot = False
        m.tool, self._selected = tool, True
        self._event("tool", tool)

    # ---------------------------------------------------------------- heat
    def _hotend(self, tool=None):
        tool = self.m.tool if tool is None else tool
        heaters = self.rules.heaters
        if self.rules.tools != "toolheads":
            return heaters[0]
        if not 0 <= tool < len(heaters):
            raise GcodeError("Extruder not configured")
        return heaters[tool]

    def _settle(self, name):
        """Bring one heater's temperature up to the current time."""
        heater = self.m.heaters[name]
        elapsed = self.t - self._warm.get(name, 0.0)
        if elapsed > 0:
            heater[0] = ramp(*heater, elapsed, self.rules.heat_rate[name], self.rules.cool_rate[name])
        self._warm[name] = self.t
        return heater

    def _target(self, name, target, wait=False):
        if name not in self.m.heaters:
            raise GcodeError(f"The value '{name}' is not valid for HEATER")
        heater = self._settle(name)
        heater[1] = target
        self._hot = False
        self._event("target", (name, target))
        if wait and target > 0:
            self._await(name, target)

    def _await(self, name, goal):
        heater = self._settle(name)
        rate = self.rules.heat_rate[name] if goal > heater[0] else self.rules.cool_rate[name]
        self.t += abs(goal - heater[0]) / rate
        self._settle(name)
        self._sample()

    def _check_hot(self):
        heater = self._settle(self._hotend())
        if heater[0] < self.rules.min_extrude_c:
            raise GcodeError("Extrude below minimum temp\n"
                             "See the 'min_extrude_temp' config option for details")
        self._hot = heater[1] >= self.rules.min_extrude_c

    def _classic_heat(self, rest, bed, wait):
        words = dict(_WORDS.findall(rest.upper()))
        if "S" not in words:
            return
        name = "heater_bed" if bed else self._hotend(int(float(words["T"])) if "T" in words else None)
        self._target(name, float(words["S"]), wait)

    def _do_m104(self, rest):
        self._classic_heat(rest, False, False)

    def _do_m109(self, rest):
        self._classic_heat(rest, False, True)

    def _do_m140(self, rest):
        self._classic_heat(rest, True, False)

    def _do_m190(self, rest):
        self._classic_heat(rest, True, True)

    def _do_set_heater_temperature(self, rest):
        given = params(rest)
        self._target(given.get("HEATER", ""), float(given.get("TARGET", 0)))

    def _do_temperature_wait(self, rest):
        given = params(rest)
        name = given.get("SENSOR", "")
        if name in self.m.heaters and "MINIMUM" in given:
            goal, heater = float(given["MINIMUM"]), self._settle(name)
            if heater[1] < goal and heater[0] < goal:
                raise GcodeError(f"TEMPERATURE_WAIT would never finish: {name} target is {heater[1]:g}")
            if heater[0] < goal:
                self._await(name, goal)

    def _do_turn_off_heaters(self, _rest):
        for name in list(self.m.heaters):
            self._target(name, 0.0)

    # ---------------------------------------------------------------- bed mesh, fan, display, console
    def _do_bed_mesh_calibrate(self, rest):
        self.t += MESH_S
        self._event("mesh", ("save", params(rest).get("PROFILE", "default")))

    def _do_bed_mesh_clear(self, _rest):
        self._event("mesh", ("load", ""))

    def _do_bed_mesh_profile(self, rest):
        for action, name in params(rest).items():
            if action == "LOAD" and name not in self.lookup.meshes():
                raise GcodeError(f"bed_mesh: Unknown profile [{name}]")
            if action in ("LOAD", "SAVE", "REMOVE"):
                self._event("mesh", (action.lower(), name))

    def _do_m106(self, rest):
        words = dict(_WORDS.findall(rest.upper()))
        if "P" not in words:
            self._event("fan", min(1.0, float(words.get("S", 255)) / 255.0))

    def _do_m107(self, rest):
        if "P" not in rest.upper():
            self._event("fan", 0.0)

    def _do_m117(self, rest):
        self._event("display", rest)

    def _do_set_display_text(self, rest):
        self._event("display", params(rest).get("MSG", ""))

    def _do_m118(self, rest):
        self._event("console", f"echo: {rest}")

    def _do_respond(self, rest):
        given = params(rest)
        prefix = given.get("PREFIX") or {"error": "!!", "command": "//"}.get(given.get("TYPE", ""), "echo:")
        self._event("console", f"{prefix} {given.get('MSG', '')}")

    # ---------------------------------------------------------------- job
    def _do_set_print_stats_info(self, rest):
        given = params(rest)
        self._event("info", {k: int(float(given[k])) for k in ("TOTAL_LAYER", "CURRENT_LAYER") if k in given})

    def _do_sdcard_print_file(self, rest):
        given = params(rest)
        name = given.get("FILENAME", "").lstrip("/")
        self.lookup.file(name)
        self._event("start_file", (name, {int(k[1:]): int(v) for k, v in given.items() if _TOOL.fullmatch(k)}))

    def _do_sdcard_reset_file(self, _rest):
        self._event("reset_file")

    def _do_pause(self, _rest):
        self._event("pause")

    def _do_resume(self, _rest):
        self._event("resume")

    def _do_cancel_print(self, _rest):
        self._event("cancel")

    def _do_m112(self, _rest):
        self._event("shutdown", "Shutdown due to M112 command")
        self.stop = True

    def _do_firmware_restart(self, _rest):
        self._event("restart")
        self.stop = True

    _do_restart = _do_firmware_restart

    # ---------------------------------------------------------------- objects and settings
    def _do_exclude_object_define(self, rest):
        given = params(rest)
        self._event("object", {"name": given.get("NAME", "")} if "NAME" in given else None)

    def _do_exclude_object(self, rest):
        self._event("exclude", params(rest).get("NAME"))

    def _do_set_filament_sensor(self, rest):
        given = params(rest)
        self._event("sensor", (given.get("SENSOR", ""), given.get("ENABLE") == "1"))

    def _do_save_variable(self, rest):
        given = params(rest)
        self._event("variable", (given.get("VARIABLE", "").lower(), given.get("VALUE", "")))

    def _do_set_pin(self, rest):
        given = params(rest)
        self._event("pin", (given.get("PIN", ""), float(given.get("VALUE", 0))))


def _arc_length(dx, dy, i, j, direction):
    radius = math.hypot(i, j)
    if not radius:
        return math.hypot(dx, dy)
    start, end = math.atan2(-j, -i), math.atan2(dy - j, dx - i)
    sweep = (start - end if direction == "cw" else end - start) % (2 * math.pi)
    return radius * (sweep or 2 * math.pi)


# -------------------------------------------------------------------- what a slicer wrote in the file

_COMMENT = re.compile(r"^; ?([A-Za-z][\w \[\]().]*?) ?[=:] ?(.*)$", re.M)
_SPAN = re.compile(r"(\d+)([dhms])")
_WINDOW = 512 * 1024


def _numbers(text):
    return [float(v) for v in re.findall(r"\d+(?:\.\d+)?", text or "")]


def metadata(path):
    """The fields Moonraker's metadata scan reads from an OrcaSlicer file; absent ones are left out."""
    size = path.stat().st_size
    with open(path, "rb") as handle:
        head = handle.read(_WINDOW)
        if size > 2 * _WINDOW:
            handle.seek(size - _WINDOW)
        tail = handle.read()
    text = (head + b"\n" + tail).decode("utf-8", "replace")
    found = {}
    for key, value in _COMMENT.findall(text):
        found.setdefault(key.strip().lower(), value.strip())
    out = {"size": size, "modified": path.stat().st_mtime, "slicer": "Unknown"}
    generated = re.search(r"generated by (\S+) (\S+)", text)
    if generated:
        out["slicer"], out["slicer_version"] = generated.groups()

    def number(name, *keys, whole=False):
        for key in keys:
            values = _numbers(found.get(key))
            if values:
                out[name] = int(values[0]) if whole else values[0]
                return

    number("layer_count", "total layer number", "total layers count", whole=True)
    number("object_height", "max_z_height")
    number("nozzle_diameter", "nozzle_diameter")
    number("layer_height", "layer_height")
    number("first_layer_height", "first_layer_height", "initial_layer_print_height")
    number("first_layer_extr_temp", "nozzle_temperature_initial_layer", "first_layer_temperature")
    number("first_layer_bed_temp", "first_layer_bed_temperature", "hot_plate_temp_initial_layer")
    span = _SPAN.findall(found.get("estimated printing time (normal mode)", ""))
    if span:
        out["estimated_time"] = sum(int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u] for n, u in span)
    lengths = _numbers(found.get("filament used [mm]"))
    if lengths:
        out["filament_total"] = round(sum(lengths), 2)
    weights = _numbers(found.get("filament used [g]"))
    if weights:
        out["filament_weights"], out["filament_weight_total"] = weights, round(sum(weights), 2)
    colors = re.findall(r"#[0-9A-Fa-f]{6}", found.get("filament_colour", ""))
    if colors:
        out["filament_colors"] = colors
    for name, key in (("filament_type", "filament_type"), ("filament_name", "filament_settings_id")):
        if found.get(key):
            out[name] = found[key].replace('"', "")
    if found.get("printer_model"):
        out["printer_model"] = found["printer_model"]
    out["referenced_tools"] = sorted({int(t) for t in re.findall(r"^T(\d+)\s*$", text, re.M)})
    return out


def demo(start, end, *, layers=20, tools=(0,), side=40.0, origin=(60.0, 60.0), height=0.2):
    """A small printable file: square rings, changing tool each layer when several are given."""
    lines = ["; HEADER_BLOCK_START", "; generated by OrcaSlicer 0.0.0 on a simulated bench",
             f"; total layer number: {layers}", "; HEADER_BLOCK_END", *start.strip().splitlines(),
             "G90", "M83", "G92 E0", f"SET_PRINT_STATS_INFO TOTAL_LAYER={layers}"]
    used = dict.fromkeys(tools, 0.0)
    x, y = origin
    for layer in range(layers):
        tool = tools[layer % len(tools)]
        lines += [";LAYER_CHANGE", f"SET_PRINT_STATS_INFO CURRENT_LAYER={layer + 1}"]
        if len(tools) > 1:
            lines.append(f"T{tool}")
        lines.append(f"G1 Z{(layer + 1) * height:.2f} F600")
        for ring in range(6):
            a, b = ring * 0.45, side - ring * 0.45
            lines.append(f"G1 X{x + a:.3f} Y{y + a:.3f} F9000")
            for cx, cy in ((b, a), (b, b), (a, b), (a, a)):
                length = (b - a) * 0.0333
                used[tool] += length
                lines.append(f"G1 X{x + cx:.3f} Y{y + cy:.3f} E{length:.5f} F3000")
    lines += end.strip().splitlines()
    grams = [round(mm * math.pi * 0.875 ** 2 / 1000 * 1.24, 2) for mm in used.values()]
    lines += ["; filament used [mm] = " + ", ".join(f"{mm:.2f}" for mm in used.values()),
              "; filament used [g] = " + ", ".join(map(str, grams)),
              "; estimated printing time (normal mode) = " + f"{max(1, layers * 20 // 60)}m 0s",
              f"; layer_height = {height}", "; nozzle_diameter = 0.4", "; filament_type = PLA", ""]
    return "\n".join(lines)
