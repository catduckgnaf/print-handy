#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Put the simulated MCU into a Klipper checkout and build it as a Linux process.
# Usage: apply.sh <klipper tree> <output dir>. Leaves klipper.elf and klipper.dict there; a tree
# without board source only gets the host side changes.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
tree=$1 out=$2
if [ -d "$tree/src" ]; then # ZMod publishes only the Python side of its fork
cp "$here/gpio.c" "$here/hard_pwm.c" "$here/analog.c" "$here/spidev.c" \
   "$here/simworld.c" "$here/simworld.h" "$tree/src/linux/"
cp "$here/tmcuart.c" "$tree/src/tmcuart.c"
sed -i 's|linux/gpio.c|linux/gpio.c linux/simworld.c|; s|-lrt|-lrt -lm|' "$tree/src/linux/Makefile"
if [ -d "$tree/src/stm32/phase_stepping" ]; then # Snapmaker's fork
    cp "$here/u1_stubs.c" "$tree/src/linux/"
    sed -i 's|linux/gpio.c|linux/gpio.c linux/u1_stubs.c sensor_sc7a20.c|' "$tree/src/linux/Makefile"
    # Read the nozzle coil like any endstop pin, not through the STM32's pulse counter
    sed -i 's/e->is_pulse_gpio = args\[3\];/e->is_pulse_gpio = 0;/' "$tree/src/endstop.c"
    grep -q 'is_pulse_gpio = 0;' "$tree/src/endstop.c"
fi
# One step per rising edge, which is what simworld.c counts: do not offer stepping on both edges
sed -i '/^DECL_CONSTANT("STEPPER_STEP_BOTH_EDGE", 1);$/d' "$tree/src/stepper.c"
# The board clock runs SIM_SPEED times as fast as real time and never runs past an event
# that is still waiting. Klipper's lateness shutdowns ("Timer too close", "Stepper too far
# in past", "Rescheduled timer in the past") are off: here they would only report that this
# Linux host was busy for a millisecond, so this board can never prove step timing.
python3 - "$tree/src" <<'PY'
import re
import sys
src = sys.argv[1]
def edit(name, *swaps):
    path = f"{src}/{name}"
    text = open(path).read()
    for old, new in swaps:
        assert text.count(old) == 1, (name, old)
        text = text.replace(old, new)
    open(path, "w").write(text)
edit("linux/timer.c",
     ('#include "sched.h" // DECL_INIT\n', '#include "sched.h" // DECL_INIT\n#include "simworld.h" // sim_speed\n'),
     ("    uint32_t last_read_time;\n", "    uint32_t last_read_time, next_due;\n"),
     ("""    return ((ts.tv_sec - TimerInfo.start_sec) * CONFIG_CLOCK_FREQ
            + ts.tv_nsec / NSECS_PER_TICK);""",
      """    int64_t ns = (int64_t)(ts.tv_sec - TimerInfo.start_sec) * NSECS + ts.tv_nsec;
    return (int64_t)(ns * sim_speed() / NSECS_PER_TICK);"""),
     ("""    ts.tv_nsec = TimerInfo.next_wake.tv_nsec + counter_diff * NSECS_PER_TICK;
    if ((unsigned long)ts.tv_nsec >= NSECS) {
        if (ts.tv_nsec < 0) {
            ts.tv_sec--;
            ts.tv_nsec += NSECS;
        } else {
            ts.tv_sec++;
            ts.tv_nsec -= NSECS;
        }
    }
""", """    int64_t ns = ts.tv_sec * (int64_t)NSECS + TimerInfo.next_wake.tv_nsec
                 + (int64_t)(counter_diff * (double)NSECS_PER_TICK / sim_speed());
    ts.tv_sec = ns / NSECS;
    ts.tv_nsec = ns % NSECS;
"""),
     ("""    uint32_t t = timespec_to_time(timespec_read());
""", """    uint32_t t = timespec_to_time(timespec_read());
    if (timer_is_before(TimerInfo.next_due + 100, t))
        t = TimerInfo.next_due + 100;
    if (!timer_is_before(TimerInfo.last_read_time, t))
        t = TimerInfo.last_read_time + 1; // code that waits for the clock must see it move
"""),
     ("        next = sched_timer_dispatch();\n",
      "        next = sched_timer_dispatch();\n        TimerInfo.next_due = next;\n"),
     ("""            if (diff < (int32_t)(-timer_from_us(100000)))
                try_shutdown("Rescheduled timer in the past");
""", ""),
     ("    TimerInfo.next_wake_counter = timespec_to_time(curtime);\n",
      "    TimerInfo.next_wake_counter = timespec_to_time(curtime);\n"
      "    TimerInfo.next_due = TimerInfo.last_read_time = TimerInfo.next_wake_counter;\n"))
path = f"{src}/sched.c"
text = open(path).read()
text, n = re.subn(r"        if \(timer_is_before\(waketime, timer_read_time\(\)\)\)(?: \{\n.*?\n        \}|\n.*?;)\n", "", text, count=1, flags=re.S)
assert n == 1
open(path, "w").write(text)
edit("stepper.c", ('shutdown("Stepper too far in past");', ";"))
PY
# 10 MHz: at 25 times real speed a faster 32 bit clock wraps between two clock samples
sed -i 's/default 50000000/default 10000000/' "$tree/src/linux/Kconfig"
printf 'CONFIG_LOW_LEVEL_OPTIONS=y\nCONFIG_MACH_LINUX=y\n' > "$tree/.config"
make -C "$tree" olddefconfig >/dev/null
make -C "$tree" -j"$(nproc)" out/klipper.elf >/dev/null
mkdir -p "$out"
cp "$tree/out/klipper.elf" "$tree/out/klipper.dict" "$out/"
fi
python3 - "$tree/klippy" <<'PY'
import re
import sys
klippy = sys.argv[1]
# Homing gives up when a board is silent for 25 ms of its own clock. Boards here share one busy host.
path = f"{klippy}/mcu.py"
text = open(path).read()
text, n = re.subn(r"(?m)^(TRSYNC_(?:SINGLE_MCU_)?TIMEOUT) = .*$", r"\1 = 20.0", text)
assert n >= 1
open(path, "w").write(text)
# A board turns a heater off when the host has not refreshed it for 3 s of its own clock
path = f"{klippy}/extras/heaters.py"
text = open(path).read()
text, n = re.subn(r"(?m)^MAX_HEAT_TIME = .*$", "MAX_HEAT_TIME = 60.0", text)
assert n == 1
open(path, "w").write(text)
PY
# klippy's C helper: Snapmaker's fork ships it prebuilt for its own board and no longer compiles it
helper=$tree/klippy/chelper
gcc -Wall -g -O2 -shared -fPIC -flto -fwhole-program -fno-use-linker-plugin \
    -o "$helper/c_helper.so" "$helper"/*.c
