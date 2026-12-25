"""Journey: one single-color part on the simulated U1, upload to completion.

Covers: file intake, shared-room printer choice, color and copies questions, slice with the
real slicer, start, the started and complete posts, the completion ping, and the spool charge.
Needs: spool 1 loaded on U1 toolhead 1 (`/spool change 1 1`), simulator idle.
"""
import pathlib
import re
import sys

import rig

PRINTER = "sim-u1"
MODEL = pathlib.Path(__file__).with_name("cube.3mf")


def main():
    state, _ = rig.print_state(PRINTER)
    rig.check(state in ("standby", "complete", "cancelled"), f"{PRINTER} is idle before the journey ({state})")
    before = rig.spools()
    chat = rig.Chat("u1 single color")

    chat.upload(MODEL)
    chat.answer("Which printer should I print this on?", "Sim U1")
    # A file the bot has sliced before gets a reuse offer first. This journey always takes the
    # full path, so the questions below are exercised on every run.
    asked, _row = chat.first_of(("sliced this exact file before", "Choose the color for"), 180)
    if asked.startswith("sliced"):
        chat.answer("sliced this exact file before", "Start over")
    chat.answer("Choose the color for", "White PLA", timeout=180)
    chat.answer("How many copies?", "One copy", ack=False)
    ready = chat.wait_for("Ready to slice", 180, fresh=True)
    rig.check("toolhead 1" in ready["body"].lower(), "ready card names toolhead 1")
    chat.answer("Ready to slice", "Slice and print now")

    started = chat.wait_for("Print started:", 420)
    rig.check("Printer: Sim U1" in started["body"], "start post names Sim U1")
    grams = float(re.search(r"Filament:\s*([\d.]+)\s*g", started["body"])[1])
    rig.check(rig.print_state(PRINTER)[0] in ("printing", "complete"), "simulator accepted the start")

    rig.wait_state(PRINTER, ("complete",), 300)
    done = chat.wait_for("Print complete:", 120)
    rig.check(rig.STATE["users"]["driver"] in done["body"], "completion pings whoever started it")
    rig.check("spool #1" in done["body"], "completion names spool #1")

    after = rig.spools()
    used = round(before[1] - after[1], 2)
    rig.check(abs(used - grams) < 0.05, f"spool 1 charged {used} g, start post said {grams} g")
    rig.check(all(abs(before[k] - after[k]) < 0.001 for k in before if k != 1), "no other spool was charged")
    for phrase in ("intake failed", "could not be prepared", "Nothing was sliced", "Print failed"):  # not the roast
        chat.expect_absent(phrase)
    errors = rig.staging_errors(chat.started)
    rig.check(not errors, f"no errors in the staging log ({len(errors)}: {errors[:2]})")


if __name__ == "__main__":
    try:
        main()
    except rig.JourneyError as exc:
        print(f"JOURNEY FAILED: {exc}")
        sys.exit(1)
    print("JOURNEY PASSED")
