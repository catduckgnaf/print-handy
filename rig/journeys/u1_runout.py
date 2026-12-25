"""Journey: filament runs out mid-print on the simulated U1; the bot must post a pause alert, and the print must
finish after a reload and resume.

Whether the alert names the runout as the cause is reported, and enforced only with
RIG_REQUIRE_RUNOUT_REASON=1: what a real U1 reports on a runout pause is an assumption in the
simulator, so a hard failure here would not yet say anything about the product.
"""
import os
import pathlib
import sys
import time

import rig

PRINTER = "sim-u1"
MODEL = pathlib.Path(__file__).with_name("cube.3mf")


def main():
    state, _ = rig.print_state(PRINTER)
    rig.check(state in ("standby", "complete", "cancelled"), f"{PRINTER} is idle before the journey ({state})")
    before = rig.spools()
    rig.sim_post(PRINTER, "speed", {"factor": 2})  # slow enough to act mid-print
    chat = rig.Chat("u1 runout")
    started = rig.start_single_color(chat, MODEL)
    grams = float(started["body"].split("Filament:")[1].split("g")[0])
    rig.wait_state(PRINTER, ("printing",), 60)
    time.sleep(6)

    rig.sim_post(PRINTER, "runout")
    rig.wait_state(PRINTER, ("paused",), 60)
    paused = chat.wait_for("Print paused:", 90)
    rig.check(True, "bot posted a pause alert after the runout")
    # The alert always carries a "Filament: N g" line, so look for the cause outside that line.
    prose = " ".join(line for line in paused["body"].splitlines() if not line.startswith("Filament:")).lower()
    said_why = any(word in prose for word in ("filament", "runout", "ran out"))
    if os.environ.get("RIG_REQUIRE_RUNOUT_REASON") == "1":
        rig.check(said_why, "pause alert names the filament runout as the cause")
    else:
        print(f"  {'ok  ' if said_why else 'GAP '} pause alert names the filament runout as the cause (not enforced)")
    rig.sim_post(PRINTER, "filament", {"slot": 1})
    chat.say("/print-resume")
    chat.answer("Resume Corpus model", "Resume print now", timeout=60)
    rig.wait_state(PRINTER, ("printing",), 60)
    rig.check(True, "print resumed after the reload")

    rig.sim_post(PRINTER, "speed", {"factor": 60})
    rig.wait_state(PRINTER, ("complete",), 300)
    done = chat.wait_for("Print complete:", 120)
    rig.check("spool #1" in done["body"], "completion names spool #1")
    used = round(before[1] - rig.spools()[1], 2)
    rig.check(abs(used - grams) < 0.05, f"spool 1 charged {used} g for the whole print ({grams} g)")
    errors = rig.staging_errors(chat.started)
    rig.check(not errors, f"no errors in the staging log ({len(errors)}: {errors[:2]})")

if __name__ == "__main__":
    try:
        main()
    except rig.JourneyError as exc:
        print(f"JOURNEY FAILED: {exc}")
        rig.transcript(rig.LAST_CHAT, 6) if getattr(rig, "LAST_CHAT", None) else None
        sys.exit(1)
    finally:
        rig.sim_post(PRINTER, "speed", {"factor": 30})
    print("JOURNEY PASSED")
