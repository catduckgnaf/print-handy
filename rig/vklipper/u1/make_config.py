#!/usr/bin/env python3
"""Turn Snapmaker's own U1 config (u1-klipper/lava) into one the simulated boards can run.

    make_config.py <u1-klipper/lava> <output dir>

Only what is listed here changes; everything else is Snapmaker's text.
"""
import re
import sys
from pathlib import Path

# Sections whose Python side talks to hardware or services outside the MCU protocol
DROP = {
    "mqtt": "needs the printer's MQTT broker",
    "timelapse": "needs the camera service",
    "phase_stepping stepper_x": "STM32-only motor commands",
    "phase_stepping stepper_y": "STM32-only motor commands",
    "phase_stepping_calibrate": "STM32-only motor commands",
}


def convert(text):
    out, keep = [], True
    for line in text.splitlines():
        header = re.match(r"\[([^\]]+)\]", line)
        if header:
            keep = header.group(1) not in DROP
            if not keep:
                out.append(f"# [{header.group(1)}] left out: {DROP[header.group(1)]}")
        if keep:
            out.append(line)
    text = "\n".join(out) + "\n"
    names = iter(["mcu", "e0", "e1", "e2", "e3"])
    text = re.sub(r"(?m)^serial: .*$", lambda _: f"serial: /tmp/mcu_{next(names)}", text)
    text = text.replace("/home/lava/printer_data", "/home/printer/printer_data")
    return text.replace("/userdata/gcodes", "/home/printer/printer_data/gcodes")


def main():
    source, target = Path(sys.argv[1]), Path(sys.argv[2])
    target.mkdir(parents=True, exist_ok=True)
    for name in ("printer.cfg", "fluidd.cfg", "xyz_offset_calibration.cfg"):
        (target / name).write_text(convert((source / name).read_text(encoding="utf-8")), encoding="utf-8")


if __name__ == "__main__":
    main()
