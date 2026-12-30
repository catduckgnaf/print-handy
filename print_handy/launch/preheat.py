"""Heat the bed during the first slice, only after the operator says the bed is clear.

The Ready question waits for the first slice (#1373), so on a large plate the operator watched
"Slicing" for a minute and only then confirmed the bed and started a cold printer (Snapmaker U1,
2026-12-17). This module lets an intake heat the bed during that wait instead.

Safety rules, all enforced here rather than by callers:

- Bed only, never the nozzle. Moonraker printers without a native screen only: the AD5X's
  native idle guard reads the screen's own bed target, which can lag a Klipper change and would
  refuse the start, so it is left out until that is proven.
- Heat only an idle printer (print_stats standby/complete/cancelled, not busy) whose bed and
  nozzle targets are both 0: never a printer that is printing, paused, preparing, or heating
  for anything else. One preheat per printer per process.
- The target is the lowest bed temperature the job's materials ask for on this printer,
  capped by the printer's bed ceiling, and lowered to the sliced G-code's own bed target once
  the slice is known. It is never raised above what the slice asks for.
- ``hand_off`` sets the bed target back to 0 just before print-now runs. The bed keeps its heat,
  the start G-code's own M140/M190 takes over, and every start guard and readback (heater
  targets 0 before the start, heater targets as start evidence) sees exactly the state it sees
  today.
- ``cancel`` sets the target to 0 when the intake ends without a start (slice failed or refused,
  Stop, Cancel, Slice and Download, timeout, error) but only while the printer is still idle
  and the bed target is still the one set here: it never turns off someone else's heat.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Iterable

logger = logging.getLogger(__name__)

IDLE_STATES = frozenset({"standby", "complete", "cancelled"})
# Klipper's idle_timeout reads "Printing" for a moment after any heater command, M140 S0
# included: the read-back right after the hand-off's reset saw that blip and refused a start
# its own reset caused (Snapmaker U1, 2026-12-19). The read-back waits this long for it to pass.
RESET_SETTLE_READS = 8
RESET_SETTLE_S = 0.5
_ALIASES = {"FLEXIBLE": "TPU", "NYLON": "PA", "POLYAMIDE": "PA"}

_active_lock = threading.Lock()
_active: dict[str, "BedPreheat"] = {}


class PreheatRefused(RuntimeError):
    """The printer may not be heated now; the message says why, in plain words."""


def material_bed_c(material: str, view: dict | None = None) -> float | None:
    """The configured bed temperature for one material on one printer, or None when unknown."""
    from ..core import build_plate, printer_state
    if not material:
        return None
    family = printer_state.material_family(material)
    if family.endswith(("-CF", "-GF", "-CARBONFIBER", "-GLASSFIBER")):
        family = family.split("-", 1)[0]
    family = _ALIASES.get(family, family)
    # The plate's own target comes first, as it does for the slice: a cool plate offered a
    # 60 °C PLA preheat because this read only the material table (2026-12-19).
    if view is not None:
        plate_bed = build_plate.bed_temperature_for_config(view, family)
        if plate_bed is not None:
            return float(plate_bed[0])
    temps = {k: dict(v) for k, v in printer_state.DEFAULT_MATERIAL_TEMPS.items()}
    if view is not None:
        for mat_key, row in (view.get("material_temps") or {}).items():
            if isinstance(row, dict):
                temps.setdefault(mat_key, {}).update(row)
    row = temps.get(family)
    try:
        bed = float((row or {}).get("bed"))
    except (TypeError, ValueError):
        return None
    return bed if bed > 0 else None


def bed_target_c(materials: Iterable[str], view: dict | None = None) -> float | None:
    """The lowest bed temperature the job's materials ask for, or None when any is unknown.

    Lowest, not highest: a multi-material U1 job is sliced at one bed temperature, and a
    preheat below it is always safe (the start G-code raises it); above it never is.
    """
    beds = [material_bed_c(m, view) for m in materials if m]
    if not beds or any(b is None for b in beds):
        return None
    return float(min(beds))


def materials_of(job: dict | None, state: dict | None = None) -> list[str]:
    """The materials a job's color decisions chose, else the loaded spool's."""
    found: list[str] = []
    decisions = (job or {}).get("color_decisions") or {}
    choices = decisions.get("choices") if isinstance(decisions, dict) else None
    if isinstance(choices, dict):
        for choice in choices.values():
            if isinstance(choice, dict) and choice.get("material"):
                found.append(str(choice["material"]))
    selection = decisions.get("selection") if isinstance(decisions, dict) else None
    if not found and isinstance(selection, dict) and selection.get("material"):
        found.append(str(selection["material"]))  # one color for everything
    if not found:
        # Before the color questions are answered: every loaded slot, so the lowest bed any
        # of them could ask for is the target (settle_to_slice lowers it further, never raises).
        slots = (state or {}).get("filament_slots") or {}
        for slot in (slots.values() if isinstance(slots, dict) else ()):
            if isinstance(slot, dict) and slot.get("material"):
                found.append(str(slot["material"]))
    if not found:
        spool = (state or {}).get("spool") or {}
        if spool.get("material"):
            found.append(str(spool["material"]))
    return found


def _moonraker_transport(state: dict) -> tuple[Callable[[str], dict], Callable[[str], Any]]:
    from ..jobs.common import _mr

    def query(path: str) -> dict:
        return _mr(state, path, timeout=8)["result"]["status"]

    def script(gcode: str) -> Any:
        return _mr(state, "/printer/gcode/script", data={"script": gcode}, timeout=10)
    return query, script


class BedPreheat:
    """One intake's bed preheat on one printer. Methods block: call them off the event loop."""

    def __init__(self, printer_id: str, target_c: float, *, query: Callable[[str], dict],
                 script: Callable[[str], Any], ceiling_refusal: Callable[[float], str | None] | None = None):
        self.printer_id = str(printer_id)
        self.target_c = float(target_c)
        self._query = query
        self._script = script
        self._ceiling_refusal = ceiling_refusal
        self.heating = False   # our target is (believed to be) set on the printer
        self.done = False      # handed off or cancelled: never acts again
        self.abandoned = False  # its intake ended with the release still failing: retried by the next preheat
        self.cold = False       # the last release read the printer back idle with the bed target at 0
        self.readback = ""      # what that release read back, for a refusal that names it
        self._owned = {self.target_c}  # every bed target this session has sent: any of them is still ours

    @classmethod
    def for_printer(cls, printer_id: str, materials: Iterable[str]) -> "BedPreheat":
        """Build a preheat for a roster printer, or raise PreheatRefused when it cannot have one."""
        from .. import printers, settings
        from ..core import heater_ceiling, printer_state
        entry = settings.by_id(printer_id)
        view = settings.view_for(printer_id)
        adapter = printers.get(entry["model"], view)
        if getattr(adapter, "connection", None) != "moonraker":
            raise PreheatRefused("only Moonraker printers can be preheated")
        if getattr(adapter, "has_native_screen", False):
            raise PreheatRefused("this printer's own screen guard needs a cold bed at start")
        target = bed_target_c(materials, view)
        if target is None:
            raise PreheatRefused("the bed temperature for this material is not known")
        state = printer_state.load(printer_id)
        if not state.get("moonraker_url"):
            raise PreheatRefused("this printer has no Moonraker address")
        query, script = _moonraker_transport(state)
        return cls(printer_id, target, query=query, script=script,
                   ceiling_refusal=lambda c: heater_ceiling.refusal(adapter, "bed", c, state=state, view=view))

    # -- reads -------------------------------------------------------------------------------
    def _status(self) -> dict:
        return self._query("/printer/objects/query?print_stats&idle_timeout&heater_bed&extruder")

    @staticmethod
    def _target(status: dict, name: str) -> float | None:
        try:
            return float(((status or {}).get(name) or {}).get("target"))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _idle(status: dict) -> bool:
        state = ((status or {}).get("print_stats") or {}).get("state")
        busy = ((status or {}).get("idle_timeout") or {}).get("state")
        return state in IDLE_STATES and busy != "Printing"

    @classmethod
    def describe(cls, status: dict) -> str:
        """One plain line on the state a release read back: job state, busy flag, bed target."""
        job = ((status or {}).get("print_stats") or {}).get("state") or "unknown"
        busy = ((status or {}).get("idle_timeout") or {}).get("state") or "unknown"
        bed = cls._target(status, "heater_bed")
        return f"printer state {job}, {busy.lower()}, bed target {'unknown' if bed is None else f'{bed:g} °C'}"

    def _settled_status(self) -> dict:
        """The status after our own reset, once Klipper's post-command "Printing" blip has passed.

        Only that blip is waited out: print_stats still idle, bed target already 0, idle_timeout
        "Printing". A real start (print_stats printing) or someone else's target returns at once.
        """
        import time
        status = self._status()
        for _ in range(RESET_SETTLE_READS):
            blip = (((status or {}).get("print_stats") or {}).get("state") in IDLE_STATES
                    and self._target(status, "heater_bed") == 0
                    and ((status or {}).get("idle_timeout") or {}).get("state") == "Printing")
            if not blip:
                break
            time.sleep(RESET_SETTLE_S)
            status = self._status()
        return status

    def _ours(self, status: dict) -> bool:
        target = self._target(status, "heater_bed")
        return target is not None and any(abs(target - owned) < 0.5 for owned in self._owned)

    def check(self) -> None:
        """Raise PreheatRefused unless the printer could be preheated right now. Read-only."""
        status = self._status()
        if not self._idle(status):
            raise PreheatRefused("the printer is not idle")
        if self._target(status, "heater_bed") != 0 or self._target(status, "extruder") != 0:
            raise PreheatRefused("the printer is already heating")

    # -- actions -----------------------------------------------------------------------------
    def heat(self) -> str:
        """Set the bed target. Returns the chat note; raises PreheatRefused with the reason."""
        if self.done or self.heating:
            raise PreheatRefused("the bed preheat was already handled")
        if self._ceiling_refusal is not None:
            refused = self._ceiling_refusal(self.target_c)
            if refused:
                raise PreheatRefused(refused)
        with _active_lock:
            other = _active.get(self.printer_id)
            if other is not None and other is not self and not other.done and other.abandoned:
                # An ended intake whose heat could not be turned off: finish that first.
                try:
                    other._release("retried by a new preheat", locked=True)
                except Exception as exc:
                    raise PreheatRefused("an earlier preheat on this printer could not be turned off yet") from exc
            if other is not None and other is not self and not other.done:
                raise PreheatRefused("another job is already preheating this printer")
            status = self._status()
            if not self._idle(status):
                raise PreheatRefused("the printer is not idle")
            if self._target(status, "heater_bed") != 0 or self._target(status, "extruder") != 0:
                raise PreheatRefused("the printer is already heating")
            # Owned and registered before the command goes out: one that lands but loses its
            # reply leaves heat this session still turns off (cancel reads the printer back).
            self.heating = True
            _active[self.printer_id] = self
            self._script(f"M140 S{self.target_c:g}")
        return f"Bed heating to {self.target_c:g} °C."

    def settle_to_slice(self, sliced_bed_c: float | None) -> None:
        """Lower the target to the sliced G-code's bed target when that is lower. Never raises it."""
        if not self.heating or self.done or sliced_bed_c is None or sliced_bed_c <= 0:
            return
        if sliced_bed_c >= self.target_c:
            return
        status = self._status()
        if self._idle(status) and self._ours(status):
            lowered = float(sliced_bed_c)
            # Owned before it is sent: a command that lands but reports an error (or is
            # read back late) still leaves a target this session will turn off.
            self._owned.add(lowered)
            self._script(f"M140 S{lowered:g}")
            after = self._status()
            if self._target(after, "heater_bed") is not None and abs(self._target(after, "heater_bed") - lowered) < 0.5:
                self.target_c = lowered

    def hand_off(self) -> bool:
        """Just before print-now: back to target 0 so the start sees today's state; the bed stays warm.

        True only when the printer was read back idle with its bed target at 0. False when the
        release was skipped because the printer is busy or someone else changed the bed target:
        that heat is left alone, and the caller must not start.
        """
        self._release("handed off to the start")
        return self.cold

    def cancel(self, reason: str = "") -> bool:
        """The intake ended without a start: turn our heat off. True when a cool command was sent."""
        return self._release(reason or "cancelled")

    def _release(self, reason: str, *, locked: bool = False) -> bool:
        """Turn our heat off when the printer is still idle at our target.

        Raises when the printer cannot be read or written; the session then stays
        heating and registered, so a later release can try again (2026-12-17 review).
        """
        if self.done:
            return False
        sent = False
        cold = not self.heating  # nothing of ours to turn off
        if self.heating:
            status = self._status()
            if self._idle(status) and self._ours(status):
                self._script("M140 S0")
                sent = True
                after = self._settled_status()
                cold = self._idle(after) and self._target(after, "heater_bed") == 0
                if not cold and self._idle(after) and self._ours(after):
                    # The reset did not take: still our heat, so stay heating and registered
                    # and let the caller retry, rather than finish with the bed still hot.
                    raise RuntimeError(f"bed target still {self.target_c:g} °C after M140 S0")
            else:
                # Already 0 (an earlier try's M140 S0 landed before its read-back failed) is
                # still cold; busy or someone else's target is not, and is left alone.
                cold = self._idle(status) and self._target(status, "heater_bed") == 0
                logger.info("bed preheat on %s left alone (%s): the printer is no longer idle at our target",
                            self.printer_id, reason)
        self.cold = cold
        if not cold:
            last = after if sent else status
            self.readback = self.describe(last)
        self.done = True
        self.heating = False
        if locked:
            self._unregister()
        else:
            with _active_lock:
                self._unregister()
        logger.info("bed preheat on %s released (%s)%s", self.printer_id, reason, ", bed target 0" if sent else "")
        return sent

    def _unregister(self) -> None:
        if _active.get(self.printer_id) is self:
            _active.pop(self.printer_id, None)


def sliced_bed_c(gcode_path) -> float | None:
    """The bed target a sliced file's start sequence sets, from its first 4000 lines only."""
    import itertools
    from ..runtime.print_control import gcode_start_targets
    try:
        with open(gcode_path, errors="replace") as handle:
            head = "".join(itertools.islice(handle, 4000))
    except (OSError, TypeError):
        return None
    return gcode_start_targets(head).get("bed")
