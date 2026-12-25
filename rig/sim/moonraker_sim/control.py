"""/_sim/...: what a person at the printer, a broken printer or a slow network would do."""
from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field

from . import gcode
from .gcode import GcodeError
from .personality import merge
from .server import ApiError, Raw


@dataclass
class Hold:
    id: int
    path: str
    method: str = ""
    contains: str = ""          # text the G-code script or file name must contain
    seconds: float | None = None  # wall seconds; None waits for DELETE /_sim/hold
    count: int = 1              # requests to hold; 0 means every one
    before: bool = False        # hold before the printer acts instead of after
    status: int = 0             # answer with this HTTP error instead
    message: str = "held by the simulator"
    drop: bool = False          # close the connection instead of answering
    used: int = 0
    released: asyncio.Event = field(default_factory=asyncio.Event)

    def matches(self, request, when):
        return (when == ("before" if self.before else "after") and request.path == self.path
                and self.method in ("", request.method) and self.contains in str(request.args))


def _flag(name, value):
    """A yes or no argument: JSON sends a boolean, a query string sends the word."""
    if isinstance(value, bool):
        return value
    known = {"true": True, "1": True, "false": False, "0": False}.get(str(value).strip().lower())
    if known is None:
        raise ApiError(400, f"{name} must be true or false, not {value!r}")
    return known


class Control:
    def __init__(self, api):
        self.api, self.printer = api, api.printer
        self.next_hold = 1

    def handle(self, request):
        name = request.path.removeprefix("/_sim").strip("/")
        handler = getattr(self, f"{request.method.lower()}_{name.replace('.', '_')}", None) if name else self.index
        if handler is None:
            raise ApiError(404, f"no control {request.method} /_sim/{name}; GET /_sim lists them")
        arguments = dict(request.args)
        for parameter in inspect.signature(handler).parameters.values():
            if isinstance(parameter.default, bool) and parameter.name in arguments:
                arguments[parameter.name] = _flag(parameter.name, arguments[parameter.name])
        try:
            return handler(**arguments)
        except TypeError as exc:
            if exc.__traceback__.tb_next is None:  # the call itself: a wrong or missing argument
                raise ApiError(400, f"/_sim/{name}: {exc}") from None
            raise
        except GcodeError as exc:
            raise ApiError(409, str(exc)) from None

    def index(self):
        """Every control with its arguments."""
        out = {}
        for name, handler in inspect.getmembers(self, inspect.ismethod):
            verb, _, control = name.partition("_")
            if verb in ("get", "post", "delete") and control:
                arguments = ", ".join(map(str, inspect.signature(handler).parameters.values()))
                out[f"{verb.upper()} /_sim/{control.replace('demo_gcode', 'demo.gcode')}"] = \
                    f"({arguments}) {inspect.getdoc(handler)}"
        return out

    # ---------------------------------------------------------------- reading
    def get_state(self):
        """The simulator's own view: state, progress, layer, filament per tool and slot, heaters."""
        return self.printer.summary()

    def get_log(self, since=0, method="", path="", unhandled=False):
        """Every request received, oldest first. since: only entries numbered above it."""
        return [entry for entry in self.api.log
                if entry["n"] > int(since) and method in ("", entry["method"]) and entry["path"].startswith(path)
                and (not unhandled or entry.get("unhandled"))]

    def delete_log(self):
        """Forget the log. Numbering goes on."""
        self.api.log.clear()
        return "ok"

    def get_demo_gcode(self, layers=20, tools="0"):
        """A small file this printer can print. tools: comma separated, changed every layer."""
        return Raw(self._demo(int(layers), tools).encode(), "text/plain")

    def _demo(self, layers=20, tools="0"):
        demo = self.printer.personality.demo
        used = tuple(int(t) for t in str(tools).split(","))
        return gcode.demo(demo.get("start", "").replace("{tool}", str(used[0])), demo.get("end", ""),
                          layers=layers, tools=used)

    # ---------------------------------------------------------------- the printer's screen
    async def _screen(self, script):
        try:
            await self.printer.run(script)
        except GcodeError as exc:
            raise ApiError(409, str(exc)) from None
        return self.printer.summary()

    def post_pause(self):
        """Pause from the printer's screen."""
        return self._screen("PAUSE")

    def post_resume(self):
        """Resume from the printer's screen."""
        return self._screen("RESUME")

    def post_cancel(self):
        """Cancel from the printer's screen."""
        return self._screen("CANCEL_PRINT")

    def post_external_start(self, filename="", layers=40, tools="0"):
        """A print Print Handy did not start: a stored file, or a new demo file."""
        if not filename:
            filename = "Screen-Print.gcode"
            path = self.printer.path("gcodes", filename)
            if not (self.printer.job and self.printer.job.path == path):
                path.write_text(self._demo(int(layers), tools), encoding="utf-8")
        return self._screen(f'SDCARD_PRINT_FILE FILENAME="{filename}"')

    # ---------------------------------------------------------------- filament
    def post_runout(self, slot=None, slot_empty=True):
        """The filament runs out (default: at the tool in use). slot_empty false: the feeder still reads loaded."""
        slot = self.printer.slot(self.printer.machine.tool) if slot is None else int(slot)
        active = slot == self.printer.slot(self.printer.machine.tool)
        self.printer.set_filament(slot, False, slot_present=not slot_empty)
        if active and self.printer.job:
            self.printer.fault("runout")
        return self.printer.summary()

    def post_filament(self, slot, present=True):
        """Load (or, with present false, empty) one slot or toolhead, 1-based."""
        self.printer.set_filament(int(slot), present)
        return "ok"

    def post_jam(self):
        """The feeder reports a jam and pauses."""
        self.printer.fault("jam")
        return self.printer.summary()

    # ---------------------------------------------------------------- failures
    def post_error(self, message="Heater extruder not heating at expected rate"):
        """The running print fails with this Klipper error."""
        self.printer.fail(message)
        return self.printer.summary()

    def post_shutdown(self, message="MCU 'mcu' shutdown: Timer too close"):
        """Klipper shuts down and needs a firmware restart."""
        self.printer.shutdown(message)
        return self.printer.summary()

    def post_disconnect(self, seconds=None):
        """Moonraker loses Klipper, for this many wall seconds or until POST /_sim/reconnect."""
        self.printer.klippy_down(None if seconds is None else float(seconds))
        return "ok"

    def post_reconnect(self):
        """Klipper is back, freshly started."""
        self.printer.klippy_up()
        return "ok"

    def post_firmware_restart(self):
        """Restart Klipper, as from the screen."""
        self.printer.klippy_down(self.printer.personality.restart_s)
        return "ok"

    def post_hold(self, path, method="", contains="", seconds=None, count=1, before=False, status=0,
                  message="held by the simulator", drop=False):
        """Hold, fail (status) or hang up on (drop) the next count requests to a path.

        By default the printer acts and only the answer is late; before=true holds the request itself."""
        hold = Hold(self.next_hold, path, method.upper(), contains, None if seconds is None else float(seconds),
                    int(count), before, int(status), message, drop)
        self.next_hold += 1
        if seconds is None and (hold.status or hold.drop):
            hold.seconds = 0
        self.api.holds.append(hold)
        return {"id": hold.id}

    def delete_hold(self):
        """Release everything held and remove every hold."""
        for hold in (*self.api.holds, *self.api.holding):
            hold.released.set()
        self.api.holds.clear()
        return "ok"

    # ---------------------------------------------------------------- setting up
    def post_speed(self, factor):
        """Printer seconds per wall second."""
        if not 0 < float(factor) <= 100000:
            raise ApiError(400, "factor must be above 0")
        self.printer.speed = float(factor)
        return self.printer.summary()

    def post_objects(self, **patch):
        """Merge fields into the printer's status objects, for a state no other control reaches."""
        merge(self.printer.objects, patch)
        return "ok"

    def post_console(self, line):
        """Print one console line, as firmware would."""
        self.printer.respond(line)
        return "ok"

    def post_reset(self, everything=False):
        """Idle, cold and loaded. everything=true also forgets files, history, database and the log."""
        self.delete_hold()
        self.printer.reset(everything)
        if everything:
            self.delete_log()
        return self.printer.summary()
