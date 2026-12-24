# Virtual Klipper printers (work in progress)

Goal: run Print Handy's G-code through real Klipper, without a printer. Paused on 2026-12-24.
**No print has completed yet**, batch mode has not been tried, and the U1 and AD5X printers do not exist
yet. Nothing here belongs in the nightly rig or CI so far.

## Results so far

| Step | State |
| --- | --- |
| 1. Stock, simulavr | Does not work on Francium. `mainsail-crew/virtual-klipper-printer` starts Moonraker, but Klipper never reaches its simulated board ("No communication with MCU"). simulavr needs 53.8 s of wall time per simulated second as shipped and 10.3 s when rebuilt with `-O3`. |
| 1. Stock, `simmcu/` instead of simulavr | Klipper reaches "Printer is ready". Homing and heating work at normal speed. At an intended speed of 5x or 10x (two runs hit one container by mistake, so which is unknown) an earlier build homed, heated and extruded 4% of the file before the test was cut off. No complete print. |
| 1. Speeding up time | Not settled, see below. |
| 2. Batch mode | Not started. |
| 3. U1 | `simmcu/` compiles in `Snapmaker/u1-klipper`. No printer.cfg, never started. |
| 4. AD5X | Sources found, nothing built. |

Test file: a 20 x 20 x 2 mm box sliced by Print Handy for `klipper.generic`, slicer estimate 111 s.
Moonraker's metadata for it was right (OrcaSlicer 2.5.2, 8 layers, 60/210 C).

## simmcu

`simmcu/apply.sh` builds Klipper's own Linux-process MCU with pretend hardware behind the pins. Boards have STM32 pin
names, so real printer configs should need few edits. A world file (`stock/world.txt`, format in
`simmcu/simworld.c`) says which steppers move which axis, where endstops trip and which heater warms which
sensor. TMC2209 (UART) and TMC2240 (SPI) drivers are answered in software; those, the tool docks and the U1
command stubs have only been compiled.

`SIM_SPEED` runs the board clock faster than real time. Klipper's lateness shutdowns are removed and the
homing timeout is raised, so this can never prove step timing.

Speed runs, all on Francium (4 vCPU):

- 10x and 25x, first builds: "Communication timeout during homing". Cause not established.
- Latest build (10 MHz board clock): 5x shut down after 1.6 s with "Missed scheduling of next digital out
  event". The 10x and 25x runs are void: the print was requested before Klipper was ready. The 1x run was
  stopped while still heating.

## Sources for the next steps

- U1: `Snapmaker/u1-klipper` carries the real config in `lava/`. The paxx12 firmware has its own dummy
  toolhead board (`overlays/firmware-extended/41-feature-toolhead-mcu-simulator`).
  `[phase_stepping]` and `[fm175xx_reader]` are expected to need removing (from reading, not tested).
- AD5X: ZMod's macros and modules are public after all: `ghzserg/base`, `ghzserg/z_ad5x` (branch 1.7,
  including `.shell/zmod_color.py` and `zmod_ifs.py`) and `ghzserg/zmod_klipper`. The IFS is a text protocol
  on `/dev/ttyS4`, so a small fake serial device may be able to replace stubs. `zmod_klipper` has no MCU
  source; its board would have to come from mainline Klipper.
- Reading Klipper suggests batch mode does not check minimum extrude temperature. To be confirmed.

## Files

- `run_print.py`: upload, start, wait, report. Known gap: it waits for the timeout when the start is refused.
- `slice_samples.py`: slices the sample files inside the print-handy image.
- `entry.sh`, `moonraker.conf`, `stock/`: the container's start script and the stock printer.
- `dev/`: the scratch build and run scripts used on Francium, tied to its folder layout. A Dockerfile and compose
  file are still to be written.
