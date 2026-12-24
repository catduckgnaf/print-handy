#!/usr/bin/env python3
"""Turn Snapmaker's own U1 config (u1-klipper/lava) into one the simulated boards can run.

    make_config.py <u1-klipper/lava> <output dir> [--batch]

--batch makes the variant for batch_check.py. Batch mode has no moving machine, so what depends on
where an endstop really tripped or what a dock sensor reads goes too: Snapmaker's corner finding (its
G28 homes Y, then X, and stops there) and the dock sensors (tool changes keep their moves).
[homing_xyz_override] itself must stay: without it a tool change homes Z as well, and a file that never
homes Z would pass here and stop on the printer.

Only what is listed here changes; everything else is Snapmaker's text.
"""
import re
import sys
from pathlib import Path

# Sections whose Python side talks to hardware or services outside the MCU protocol
DROP = {
    "mqtt": "needs the printer's MQTT broker",
    "timelapse": "needs the camera service; its commands are empty macros at the end of printer.cfg",
    "phase_stepping stepper_x": "STM32-only motor commands",
    "phase_stepping stepper_y": "STM32-only motor commands",
    "phase_stepping_calibrate": "STM32-only motor commands",
}
STUBS = ("TIMELAPSE_START", "TIMELAPSE_STOP", "TIMELAPSE_TAKE_FRAME")
BATCH_DROP = {"homing_precise_corexy": "needs real endstop positions",
              **{f"park_detector extruder{n}": "needs dock sensors" for n in ("", 1, 2, 3)}}


def convert(text, drop, batch):
    out, keep = [], True
    for line in text.splitlines():
        header = re.match(r"\[([^\]]+)\]", line)
        if header:
            keep = header.group(1) not in drop
            if not keep:
                out.append(f"# [{header.group(1)}] left out: {drop[header.group(1)]}")
        if keep:
            out.append(line)
    text = "\n".join(out) + "\n"
    if batch:
        text = re.sub(r"(?m)^    HOMING_PRECISE_COREXY_ADVANCED .*$", "    SENSORLESS_HOME_Y\n    SENSORLESS_HOME_X", text)
        text = re.sub(r"(?m)^park_detector: .*\n", "", text)
        text = re.sub(r"(?m)^homing_tolerance: .*$", "homing_tolerance: 9999", text)
        text = text.replace("[bed_mesh]\n", "[bed_mesh]\npreheat_duration: 0\n")  # a minute of real waiting
    names = iter(["mcu", "e0", "e1", "e2", "e3"])
    text = re.sub(r"(?m)^serial: .*$", lambda _: f"serial: /tmp/mcu_{next(names)}", text)
    text = text.replace("/home/lava/printer_data", "/home/printer/printer_data")
    return text.replace("/userdata/gcodes", "/home/printer/printer_data/gcodes")


def main():
    source, target = Path(sys.argv[1]), Path(sys.argv[2])
    batch = "--batch" in sys.argv[3:]
    drop = {**DROP, **BATCH_DROP} if batch else DROP
    target.mkdir(parents=True, exist_ok=True)
    for name in ("printer.cfg", "fluidd.cfg", "xyz_offset_calibration.cfg"):
        (target / name).write_text(convert((source / name).read_text(encoding="utf-8"), drop, batch), encoding="utf-8")
    with (target / "printer.cfg").open("a", encoding="utf-8") as config:
        config.write("".join(f"\n[gcode_macro {name}]\ngcode:\n    # stub\n" for name in STUBS))


if __name__ == "__main__":
    main()
