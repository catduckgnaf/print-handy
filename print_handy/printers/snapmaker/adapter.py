"""Snapmaker U1: four toolheads on a Klipper-based firmware, reached through Moonraker.

Toolheads are tools, not IFS slots. Slicer tool i always prints with toolhead
i. A mapping that asks for anything else is refused. Spool remain is read only
when a status sample already carries a number; the U1's object names are not
confirmed on hardware.
"""
from ..base import MultiColorUnsupported
from ..calibration_requirements import UNKNOWN, BASIS_NONE, CalibrationRequirement
from ..klipper.adapter import KlipperAdapter
from . import facts, guard, print_task

# The U1 start of OrcaSlicer's Snapmaker U1 (0.4 nozzle) machine profile (start dated 20260128; compared
# with v2.5.4, commit 74449c731fb5, resources/profiles/Snapmaker/machine), with one block left out: the
# per-head SM_PRINT_CHECK_SWITCH_EXTRUDER / SM_PRINT_EXTRUDER_PREHEAT / SM_PRINT_AUTO_FEED /
# SM_PRINT_FLOW_CALIBRATE run and the M104 S0 resets after it. Those macros act only on heads flagged in
# print_task_config.extruders_used. Print Handy flags the heads a file uses before it starts it (print_task.py),
# for SM_PRINT_PREEXTRUDE_FILAMENT, which is kept, so with the block back in they would also preheat, feed
# and calibrate those heads. tests/printers/test_u1_official_profile_2230.py
# holds this text to a copy of the profile, and docs/SNAPMAKER.md explains each difference.
UNIFIED_START = """SET_PRINT_AUTO_BED_LEVELING ENABLE=1
SET_TIME_LAPSE_CAMERA ENABLE=1
PRINT_START
DEFECT_DETECTION_START
SET_PRINT_STATS_INFO TOTAL_LAYER={total_layer_count} CURRENT_LAYER=0
TIMELAPSE_START
M140 S{bed_temperature_initial_layer_single}
M104 T{initial_extruder} S140
M204 S10000
{if min_vitrification_temperature <= 50}
SET_PURIFIER_MODE MODE=1 DESIRE_TEMP=42 ALARM_TEMP=48 FAN_SPEED=0.6 DELAY_OFF=0 ; strong cooling
{elsif min_vitrification_temperature <= 70}
SET_PURIFIER_MODE MODE=1 DESIRE_TEMP=45 ALARM_TEMP=51 FAN_SPEED=0.6 DELAY_OFF=0 ; weak cooling
{else}
SET_PURIFIER_MODE MODE=3 DESIRE_TEMP=45 FAN_SPEED=0.6 DELAY_OFF=600 ; keep warm
{endif}
G28 X Y
DEFECT_DETECT_NOODLE_FIRST
T{initial_extruder}
G90
DEFECT_DETECTION_DETECT_BED
; pre-extrude the printing head
M104 T{initial_extruder} S{nozzle_temperature[initial_extruder]}
T{initial_extruder}
M109 T{initial_extruder} S{nozzle_temperature[initial_extruder]}
SM_PRINT_PREEXTRUDE_FILAMENT INDEX={initial_extruder}
M104 T{initial_extruder} S{nozzle_temperature[initial_extruder] - 90}
; coarse Z home
T{initial_extruder}
M106 S255
M106 P2 S0
MOVE_TO_DISCARD_FILAMENT_POSITION
M109 T{initial_extruder} S{nozzle_temperature[initial_extruder] - 90}
ROUGHLY_CLEAN_NOZZLE_WITH_DISCARD
MOVE_TO_XY_IDLE_POSITION_EXTRUDER
M107
G28 Z I140 J140
; build plate check
M107
DETECT_BED_PLATE
; deep nozzle clean
M106 S255
G90
G0 Z5 F10000
MOVE_TO_DISCARD_FILAMENT_POSITION
M109 S{nozzle_temperature[initial_extruder] - 50}
ROUGHLY_CLEAN_NOZZLE
MOVE_TO_XY_IDLE_POSITION_EXTRUDER
FINELY_CLEAN_NOZZLE_STAGE_1
M104 S{nozzle_temperature[initial_extruder] - 90}
G0 Z5 F10000
MOVE_TO_DISCARD_FILAMENT_POSITION
ROUGHLY_CLEAN_NOZZLE
MOVE_TO_XY_IDLE_POSITION_EXTRUDER
FINELY_CLEAN_NOZZLE_STAGE_2
; fine Z home
M106 S255
M109 S{nozzle_temperature[initial_extruder] - 90}
M190 S{bed_temperature_initial_layer_single}
M107 P2
G90
G0 Z5 F10000
WAIT_CHAMBER_TEMP TIMEOUT=180
M107
{if curr_bed_type=="High Temp Plate"}
G28 Z Z_OFFSET -0.07
{else}
G28 Z
{endif}
; bed mesh (ADAPTIVE=0 and ADAPTIVE_MARGIN=0: Orca has already applied adaptive_bed_mesh_margin)
M107
{if curr_bed_type=="High Temp Plate"}
BED_MESH_CALIBRATE mesh_min={adaptive_bed_mesh_min[0]},{adaptive_bed_mesh_min[1]} mesh_max={adaptive_bed_mesh_max[0]},{adaptive_bed_mesh_max[1]} ALGORITHM=[bed_mesh_algo] PROBE_COUNT={bed_mesh_probe_count[0]},{bed_mesh_probe_count[1]} ADAPTIVE=0 ADAPTIVE_MARGIN=0 Z_OFFSET=-0.07
{else}
BED_MESH_CALIBRATE mesh_min={adaptive_bed_mesh_min[0]},{adaptive_bed_mesh_min[1]} mesh_max={adaptive_bed_mesh_max[0]},{adaptive_bed_mesh_max[1]} ALGORITHM=[bed_mesh_algo] PROBE_COUNT={bed_mesh_probe_count[0]},{bed_mesh_probe_count[1]} ADAPTIVE=0 ADAPTIVE_MARGIN=0
{endif}
; prime line
G90
G1 Z1.5
G0 X85 Y1 Z2 F18000
M109 S{nozzle_temperature_initial_layer[initial_extruder]}
G1 Z0.2
M83
G1 X185 E15 F360
G1 Z1.5
G90
M106 S0"""


class SnapmakerAdapter(KlipperAdapter):
    # Not a Bondtech INDX host (#1198): the INDX code inherited from KlipperAdapter never runs here.
    supported_accessories = frozenset()
    facts = facts.U1
    # No U1 calibration requirement is sourced in this repository (facts.py holds none), so it is
    # declared unknown on purpose: nothing is borrowed from the AD5X's Z offset authority.
    calibration_requirements = (CalibrationRequirement(
        key="snapmaker_u1_calibration",
        label="Snapmaker U1 calibration",
        enforcement=UNKNOWN,
        basis=BASIS_NONE,
        source="print_handy/printers/snapmaker/facts.py records no calibration fact for the U1",
        recovery="calibrate at the printer and keep its own record; Print Handy has no sourced U1 "
                 "requirement, so it holds no value and borrows none from another printer"),)

    def machine_start_gcode(self, template_start, mesh="auto"):
        """Snapmaker's own U1 start sequence (UNIFIED_START), the printer's preparation in the file.

        On a U1, PRINT_START only resets per-head state; homing, plate detection, nozzle cleaning,
        the bed mesh and the prime line are the slicer start's job. A start of bare PRINT_START,
        heaters and T<n> (2026-12-17) made the first toolchange move at Z 0.49 with Z never homed,
        and Klipper stopped the print: "Must home Z axis first".
        """
        return UNIFIED_START

    def machine_end_gcode(self, template_end):
        return "PRINT_END\nTIMELAPSE_STOP"

    def start_plan(self, bed_temp, nozzle_temp, *, mesh="auto", tool=0):
        """The U1 start's heating and homing milestones for one job, in order."""
        return ["PRINT_START", f"M140 S{bed_temp:g}", "G28 X Y", f"T{int(tool)}", "G28 Z I140 J140",
                "DETECT_BED_PLATE", f"M190 S{bed_temp:g}", "G28 Z", "BED_MESH_CALIBRATE",
                f"M109 S{nozzle_temp:g}"]

    def fact(self, name):
        return self.facts[name].value

    @property
    def tool_count(self):
        return int(self.config["printer"].get("tool_count", 1))

    @property
    def slot_count(self):
        return self.tool_count

    @staticmethod
    def _extruder_name(tool):
        return "extruder" if tool == 0 else f"extruder{tool}"

    def normalize_tool_mapping(self, mapping, state):
        out = {}
        for tool, head in (mapping or {}).items():
            try:
                t, h = int(tool), int(head)
            except (TypeError, ValueError):
                raise MultiColorUnsupported(
                    f"{self.label} tool mapping {tool!r} -> {head!r} is not a tool number") from None
            if not 0 <= t < self.tool_count:
                raise MultiColorUnsupported(
                    f"{self.label} has {self.tool_count} toolheads (T0-T{self.tool_count - 1}); "
                    f"this job uses tool T{t}.")
            if h != t + 1:
                raise MultiColorUnsupported(
                    f"{self.label} tool T{t} always prints with toolhead {t + 1}; "
                    f"a mapping to position {h} cannot be represented.")
            out[str(t)] = h
        return out or {"0": 1}

    def gcode_problems(self, text, state=None):
        return guard.gcode_problems(text, self, state=state)

    def prepare_start(self, text, query, run_gcode):
        return print_task.prepare(text, self.tool_count, query, run_gcode)

    def moonraker_objects(self):
        return ["webhooks", "print_stats", "virtual_sdcard", "toolhead",
                *[self._extruder_name(tool) for tool in range(self.tool_count)],
                "heater_bed", "exclude_object"]

    def normalize_status(self, raw):
        out = super().normalize_status(raw)
        toolhead = raw.get("toolhead") if isinstance(raw, dict) else None
        active = toolhead.get("extruder") if isinstance(toolhead, dict) else None
        heater = raw.get(active) if isinstance(active, str) else None
        if isinstance(heater, dict):
            out["hotend_c"] = heater.get("temperature")
            target = heater.get("target")
            out["hotend_target_c"] = (
                target if isinstance(target, (int, float)) and not isinstance(target, bool) else None
            )
        return out

    def spool_remain_g(self, status, tool):
        """Grams left on one toolhead, or None when the sample does not say.

        Looks for filament_spool_id's sibling remaining fields. Absence is not
        zero. This does not query the printer.
        """
        raw = status if isinstance(status, dict) else {}
        block = raw.get(self._extruder_name(int(tool)))
        if not isinstance(block, dict):
            return None
        for key in ("filament_remaining_g", "spool_remain_g"):
            value = block.get(key)
            if type(value) in (int, float):
                return float(value)
        return None
