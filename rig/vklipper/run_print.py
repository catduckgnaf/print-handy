#!/usr/bin/env python3
"""Upload a G-code file to a virtual printer, start it over the Moonraker API and wait for the end.

    run_print.py http://localhost:7130 file.gcode [--timeout 600] [--start "GCODE"]

--start sends a G-code command instead of Moonraker's print/start; {file} is the file name. A colored
AD5X job needs it, as Print Handy does it: ZMod ignores T1 until SET_ZCOLOR has turned the IFS on.
    --start "SET_ZCOLOR FILENAME={file} SILENT=1 AUTO_ASSIGN=0 LEVELING=0 T0=1 T1=3"

Prints what Moonraker reports afterwards (state, durations, history, metadata, Klipper's
error message and console errors) and exits 0 only when the print completed. Standard library only.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


def call(base, path, data=None, headers=None):
    request = urllib.request.Request(base + path, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=600) as reply:
            answer = json.load(reply)
            return answer.get("result", answer)  # uploads answer without the wrapper
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"{path}: HTTP {exc.code} {exc.read().decode(errors='replace')[:600]}") from None


def upload(base, path):
    mark = uuid.uuid4().hex
    body = (f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{mark}--\r\n".encode()
    call(base, "/server/files/upload", body, {"Content-Type": f"multipart/form-data; boundary={mark}"})


def status(base):
    return call(base, "/printer/objects/query?print_stats&virtual_sdcard&webhooks&toolhead")["status"]


def wait_ready(base, limit=90):
    end = time.time() + limit
    while True:
        try:
            info = call(base, "/server/info")
            if info["klippy_state"] == "ready":
                time.sleep(3)  # a job started in the first moments is missing from Moonraker's history
                return
            problem = info["klippy_state"]
        except (OSError, RuntimeError) as exc:
            problem = str(exc)
        if time.time() > end:
            raise SystemExit(f"Klipper is not ready: {problem}")
        time.sleep(1)


def run(base, path, timeout, start=None):
    wait_ready(base)
    upload(base, path)
    quoted = urllib.parse.quote(path.name)
    meta = call(base, f"/server/files/metadata?filename={quoted}")
    before = time.time()
    start_error = None
    try:
        if start:
            call(base, "/printer/gcode/script?script=" + urllib.parse.quote(start.replace("{file}", path.name)), b"")
        else:
            call(base, f"/printer/print/start?filename={quoted}", b"")
    except RuntimeError as exc:
        start_error = str(exc)
    seen = []
    while True:
        now = status(base)
        state = now["print_stats"]["state"] if now["webhooks"]["state"] == "ready" else now["webhooks"]["state"]
        if not seen or seen[-1][1] != state:
            seen.append((round(time.time() - before, 1), state))
        if state in ("complete", "error", "cancelled", "shutdown", "paused") or start_error or time.time() - before > timeout:
            break
        time.sleep(0.25)
    wall = time.time() - before
    time.sleep(1)
    jobs = call(base, "/server/history/list?limit=1&order=desc")["jobs"]
    console = call(base, "/server/gcode_store?count=100")["gcode_store"]
    return {"file": path.name, "state": state, "states": seen, "wall_s": round(wall, 1),
            "slicer_estimate_s": meta.get("estimated_time"), "start_error": start_error,
            "print_stats": now["print_stats"], "progress": now["virtual_sdcard"]["progress"],
            "klipper": now["webhooks"].get("state_message"),
            "history": {k: jobs[0].get(k) for k in ("status", "total_duration", "print_duration", "filament_used")} if jobs else None,
            "metadata": {k: meta.get(k) for k in ("slicer", "slicer_version", "layer_count", "object_height", "filament_total",
                                                  "first_layer_bed_temp", "first_layer_extr_temp", "nozzle_diameter")},
            "console_errors": [m["message"] for m in console if m["time"] >= before - 1 and m["message"].startswith("!!")]}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("url")
    parser.add_argument("gcode", type=Path)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--start", help="G-code that starts the job instead of Moonraker's print/start")
    args = parser.parse_args()
    result = run(args.url.rstrip("/"), args.gcode, args.timeout, args.start)
    print(json.dumps(result, indent=1, ensure_ascii=False))
    return 0 if result["state"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
