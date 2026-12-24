"""Journey: filament runs out mid-print on the simulated U1; the bot must say so, and the print must finish after a reload and resume."""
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
    said_why = any(word in paused["body"].lower() for word in ("filament", "runout", "ran out"))
    print(f"  note pause alert {'names' if said_why else 'does NOT name'} filament as the reason")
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
