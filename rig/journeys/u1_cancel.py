"""Journey: stop a running print from chat on the simulated U1; nothing may be left running and the spool is not charged for the whole part."""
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
    chat = rig.Chat("u1 cancel")
    started = rig.start_single_color(chat, MODEL)
    grams = float(started["body"].split("Filament:")[1].split("g")[0])
    rig.wait_state(PRINTER, ("printing",), 60)
    time.sleep(6)

    chat.say("/print-stop")
    chat.answer("Stop Corpus model", "Stop print now", timeout=60)
    rig.wait_state(PRINTER, ("cancelled", "standby"), 90)
    rig.check(True, "simulator stopped after the confirmed stop")
    post = chat.first_of(("cancel", "stopped"), 90)[1]
    rig.check("complete" not in post["body"].lower(), "the post after a stop does not call it complete")
    time.sleep(10)
    used = round(before[1] - rig.spools()[1], 2)
    rig.check(used < grams / 2, f"a print stopped in its first seconds charged {used} g, not the full {grams} g")
    chat.expect_absent("Print complete:")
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
