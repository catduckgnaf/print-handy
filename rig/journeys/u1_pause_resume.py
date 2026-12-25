"""Journey: pause from chat, resume from chat, then finish, on the simulated U1."""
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
    chat = rig.Chat("u1 pause resume")
    started = rig.start_single_color(chat, MODEL)
    grams = float(started["body"].split("Filament:")[1].split("g")[0])
    rig.wait_state(PRINTER, ("printing",), 60)
    time.sleep(6)

    chat.say("/print-pause")
    paused = chat.wait_for("Print paused:", 60)
    rig.check(rig.print_state(PRINTER)[0] == "paused", "simulator is paused after /print-pause")
    rig.check("/print-resume" in paused["body"], "pause alert says how to resume")
    chat.say("/print-resume")
    chat.answer("Resume Corpus model", "Resume print now", timeout=60)
    rig.wait_state(PRINTER, ("printing",), 60)
    rig.check(True, "simulator is printing again after the confirmed resume")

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
