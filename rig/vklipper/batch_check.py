#!/usr/bin/env python3
"""Run G-code files through real Klipper in batch mode: no board, no waiting, first error wins.

    batch_check.py printer.cfg file.gcode [more.gcode ...]

Runs inside the virtual printer image. Klipper is /home/printer/klipper, the board dictionary
/rig/klipper.dict; BOARDS lists the extra [mcu <name>] boards. Prints one line per file and exits
0 only when Klipper accepted every file.
"""
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KLIPPY = os.environ.get("KLIPPY", "/home/printer/klipper/klippy")
PYTHON = os.environ.get("KLIPPY_PYTHON", "/home/printer/python-env/bin/python")
DICT = os.environ.get("KLIPPER_DICT", "/rig/klipper.dict")
# Batch mode has no temperatures, so Klipper lets every extrusion through. Put back the part that
# needs none: a nozzle that was never told to reach min_extrude_temp cannot extrude.
LAUNCHER = """
import sys
sys.path.insert(0, sys.argv.pop(1))
import klippy
from extras import heaters
flag = "can_extrude" if "_can_extrude" not in open(heaters.__file__).read() else "_can_extrude"
init, set_temp = heaters.Heater.__init__, heaters.Heater.set_temp
def cold_init(self, *args, **kwargs):
    init(self, *args, **kwargs)
    setattr(self, flag, self.min_extrude_temp <= 0.)
def warm_set_temp(self, degrees):
    set_temp(self, degrees)
    if degrees >= self.min_extrude_temp:
        setattr(self, flag, True)
heaters.Heater.__init__, heaters.Heater.set_temp = cold_init, warm_set_temp
klippy.main()
"""
NOISE = re.compile(r"^(?:Traceback|  |During handling|\s*$)")


def check(config, gcode, timeout=600):
    """(accepted, seconds, reason) for one file."""
    boards = [arg for name in os.environ.get("BOARDS", "").split() for arg in ("-d", f"{name}={DICT}")]
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "klippy.log"
        began = time.monotonic()
        done = subprocess.run([PYTHON, "-c", LAUNCHER, KLIPPY, str(config), "-i", str(gcode), "-o", "/dev/null", "-d", DICT, *boards,
                               "-l", str(log)], capture_output=True, text=True, timeout=timeout)
        took = time.monotonic() - began
        lines = log.read_text(errors="replace").splitlines() if log.exists() else done.stderr.splitlines()
    log_text = "\n".join(lines)
    printed = re.search(r"Exiting \(print time ([\d.]+)s\)", log_text)
    # Klipper only logs a command it does not know and carries on, in batch mode and on a printer
    unknown = sorted(set(re.findall(r'Unknown command:"([^"]*)"', log_text)))
    if unknown:
        return False, took, "unknown command " + ", ".join(unknown)
    if done.returncode == 0 and printed:
        return True, took, f"(print time {printed.group(1)}s)"
    last = [line for line in lines if not NOISE.match(line) and "garbage collection" not in line
            and not line.startswith("Exiting")][-1:]
    return False, took, f"exit {done.returncode}: " + "".join(last)


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    config, files = sys.argv[1], [Path(arg) for arg in sys.argv[2:]]
    bad = 0
    for path in files:
        accepted, took, reason = check(config, path)
        bad += not accepted
        print(f"{'ACCEPTED' if accepted else 'REJECTED'} {took:6.1f}s {path.name} {reason}", flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
