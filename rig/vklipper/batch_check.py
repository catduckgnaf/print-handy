#!/usr/bin/env python3
"""Run G-code files through real Klipper in batch mode: no board, no waiting, first error wins.

    batch_check.py [--bad] printer.cfg file.gcode [more.gcode ...]

Runs inside the virtual printer image. Klipper is /home/printer/klipper, the board dictionary
/rig/klipper.dict; BOARDS lists the extra [mcu <name>] boards,
ALLOW_UNKNOWN commands that may be unknown. Prints one line per file and exits
0 only when Klipper accepted every file; with --bad, only when it rejected every file (the self-test).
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
LAUNCHER = str(Path(__file__).with_name("batch_klippy.py"))
ALLOWED = set(os.environ.get("ALLOW_UNKNOWN", "").split())
NOISE = re.compile(r"^(?:Traceback|  |During handling|Exiting|\s*$)|garbage collection|disconnected\. Stopping")


def check(config, gcode, timeout=60):
    """(accepted, seconds, reason) for one file."""
    boards = [arg for name in os.environ.get("BOARDS", "").split() for arg in ("-d", f"{name}={DICT}")]
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "klippy.log"
        began = time.monotonic()
        try:
            done = subprocess.run([PYTHON, LAUNCHER, KLIPPY, str(config), "-i", str(gcode),
                                   "-o", str(Path(tmp) / "out"), "-d", DICT, *boards, "-l", str(log)],
                                  capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, timeout, f"no result after {timeout}s"
        took = time.monotonic() - began
        text = log.read_text(errors="replace") if log.exists() else done.stderr
    accepted, reason = verdict(done.returncode, text, done.stderr)
    return accepted, took, reason


def verdict(returncode, log, stderr, allowed=ALLOWED):
    """(accepted, reason) from what Klipper left behind."""
    lines = [re.sub(r"^\d\d-\d\d [\d:.]+:", "", line) for line in log.splitlines()]  # Snapmaker's log time stamps
    text = "\n".join(lines)
    printed = re.search(r"Exiting \(print time ([\d.]+)s\)", text)
    # Klipper only logs a command it does not know and carries on, in batch mode and on a printer
    unknown = sorted(set(re.findall(r'Unknown command:"([^"]*)"', text)) - allowed)
    if returncode == 0 and unknown:
        return False, "unknown command " + ", ".join(unknown)
    if returncode == 0 and printed:
        return True, f"(print time {printed.group(1)}s)"
    errors = re.findall(r"(?m)^GCODE ERROR: (.*)$", stderr)
    if errors:
        return False, errors[0] + (f" (and {len(errors) - 1} more errors)" if len(errors) > 1 else "")
    last = [line for line in lines if not NOISE.search(line)][-1:]
    return False, f"exit {returncode}: " + "".join(last)


def main():
    args = sys.argv[1:]
    want = "--bad" not in args
    args = [arg for arg in args if arg != "--bad"]
    if len(args) < 2:
        sys.exit(__doc__)
    config, files = args[0], [Path(arg) for arg in args[1:]]
    wrong = 0
    for path in files:
        accepted, took, reason = check(config, path)
        wrong += accepted != want
        print(f"{'ACCEPTED' if accepted else 'REJECTED'} {took:6.1f}s {path.name} {reason}", flush=True)
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
