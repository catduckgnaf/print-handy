# Virtual Klipper printers

Real Klipper, real Moonraker and the printers' own configs and macros, on simulated boards. They answer the
question a scripted Moonraker cannot: would this printer's Klipper accept this G-code? Three printers: a plain
Klipper one (`stock`), one like the Snapmaker U1 (`u1`) and one like the Flashforge AD5X on ZMod (`ad5x`).

There are two ways to use them:

- **Batch check**: Klipper reads a file as fast as it can and stops at the first error. Seconds per file.
- **Live printer**: Moonraker on a port, prints in real time, for whole journeys through Print Handy.

## Results (2026-12-24, 4 vCPU, Print Handy at `40735836`)

| | stock | U1-like | AD5X-like |
| --- | --- | --- | --- |
| Klipper | mainline | Snapmaker's fork | ZMod's fork (0.14) |
| Config and macros | written for the rig | Snapmaker's | Flashforge's factory config plus ZMod's |
| Live print completed | yes, 166 s (slicer said 111 s) | yes: four toolheads, 1091 s (581 s); a trimmed Snapmaker recording, 301 s | yes: one color, 488 s (111 s); two colors with two swaps, 691 s (a file cut short, MD5 check off) |
| Batch mode, good files | 1 of 1 accepted | 5 of 5 accepted, with two unknown commands allowed | 3 of 3 accepted |
| Batch time per file | 1 to 3 s | 4 to 9 s | 8 to 10 s |
| Faster than real time | 5x completes a print, about 3 times faster overall; 10x and 25x do not | no | no |
| Memory, CPU while printing | 90 MB, 20% of a core | 110 MB, 70% | 110 MB, 10% |

The live times are longer than the estimate because the slicer does not count heating, homing, probing and nozzle
cleaning. The heaters here are quicker than real ones.

### What batch mode catches

Klipper exits with an error, or the checker finds `Unknown command` in the log. Klipper only logs an unknown command
and carries on, in batch mode and on a printer alike, so the exit code alone is not enough.

| Error | stock | U1 | AD5X |
| --- | --- | --- | --- |
| Move off the bed, or too high (U1 and AD5X) | caught | caught | caught |
| Move before homing | caught | caught | caught |
| Tool change on a U1 with Z never homed (the 2026-12-17 regression) | - | caught, with the printer's own message | - |
| Unknown macro | caught | caught | caught |
| Another printer's macro (ZMod's in a U1 file and the reverse) | - | caught | caught |
| Tool that does not exist | caught | T9 is **accepted**: the U1 has 32 logical tools | caught |
| Extruding with a nozzle that was never heated | caught | caught, per toolhead | **accepted**: its config sets `min_extrude_temp: 0` |
| Extrusion too long or too thick, nozzle target too high, broken number | caught | not tried | not tried |

It does not catch: a target that is merely wrong, extruding after a nozzle cooled down again, anything about time, or
a letter Klipper ignores (`G1 Xabc` is a legal line).

Two commands Print Handy sends to the U1, `SET_PRINT_AUTO_BED_LEVELING` and `SET_TIME_LAPSE_CAMERA`, exist neither in
Snapmaker's published source nor in the paxx12 firmware. They come from OrcaSlicer's U1 profile. The image allows them
by name (`ALLOW_UNKNOWN`).

### What is simulated, stubbed or unproven

All three: step timing (Klipper's lateness shutdowns are off, see `simmcu/apply.sh`), temperatures (a simple model),
driver faults, load cells, anything about the plastic.

U1:

- Left out: MQTT, phase stepping (needs the STM32 board). Empty macros: the three `TIMELAPSE_*` commands.
- Pretend hardware: the RFID reader sees no tags, the nozzle coil is a switch at Z 0, the bed is flat, filament is
  always present, docks follow the carriage. Flow calibration and power loss recovery were never exercised.
- Moonraker is mainline, not Snapmaker's fork.
- Batch mode also leaves out Snapmaker's precise corner finding and the dock sensors. It must keep
  `[homing_xyz_override]`: without it a tool change homes Z too, and the regression above went unnoticed.

AD5X:

- ZMod's `zmod_color`, `zmod_ifs`, start and end macros, MD5 check and SD card reader are the real code. ZMod's MD5
  check accepted Print Handy's file.
- `ad5x/fake_serial.py` plays the filament changer and the load cell. It was written from ZMod's side of the
  conversation, not from a device. With it ZMod cut, pulled back, loaded and purged filament from slot 1 to 3 and back
  during a print. The full two-color sample, with eight swaps, was not run to its end.
- A plain Moonraker start of a colored job prints it in one color here: ZMod says "IFS: Off. T1 ignore". Print Handy's
  `SET_ZCOLOR` start turns the changer on.
- Not there: Flashforge's screen software and its `/detail` API on port 8898, so this is the screenless mode only.
  ZMod's shell scripts mostly fail in the container; their errors in the console are harmless.
- In batch mode `T0` to `T3` do nothing: ZMod changes filament in its SD card reader, which batch mode bypasses.

## Use

```sh
cd rig/vklipper
docker compose up -d --build        # stock on 7130, U1 on 7131, AD5X on 7132; webcams on 8110 to 8112
python3 run_print.py http://localhost:7131 part.gcode --timeout 1800

# a colored AD5X job starts through ZMod's SET_ZCOLOR, as Print Handy does it; see run_print.py --help

# batch check, no printer running; exit code 0 only if every file was accepted
docker run --rm --entrypoint /rig/check.sh -v "$PWD:/gcode:ro" vklipper-u1 /gcode/part.gcode
# the image's own bad files; exit code 0 only if every one was rejected
docker run --rm --entrypoint /rig/check.sh vklipper-u1 --selftest
```

Without a login Moonraker answers only this machine and the containers on the same Docker network. To use the printers
from elsewhere, put `HOST_ADDR=<address>` (webcam links) and `TRUSTED_CLIENTS=<networks>` in `.env`, and keep them on a
LAN: any browser origin is allowed. A restart is a power cycle: positions, temperatures and configs start over.

`slice_samples.py` slices the sample files with Print Handy's own code. The trimmed recordings in
`tests/printers/fixtures/u1_native` pass the U1 check as they are; the recorded AD5X file passes once its `@BED@` and
`@NOZZLE@` placeholders are filled in.

## How it works

- `simmcu/` replaces the pin, ADC, SPI and TMC driver files of Klipper's Linux-process MCU. Boards have the STM32 pin
  names, so vendor configs load unchanged. A world file per printer says which stepper moves what, where endstops trip
  and which heater warms which sensor.
- `u1/make_config.py` and `ad5x/prepare.sh` build the configs from the vendors' repositories. All sources are pinned
  in the `Dockerfile`; no vendor file is copied into this repository.
- `batch_klippy.py` starts Klipper for the batch check and lists what it adds and why.

Why not `mainsail-crew/virtual-klipper-printer` as it is: its simulated AVR board needs 54 s per simulated second on
this machine, 10 s when rebuilt with full optimization, and Klipper never connects. Its image is the base here for
Moonraker, the Python environment and the webcam.

Why not faster: homing depends on the host reacting within milliseconds of board time. At 5x the U1's corner finding
spreads by up to 10 mm and the AD5X reports an endstop still pressed. At 25x even the stock printer fails to home.

## In GitHub Actions

`ci.yml` runs the job **Klipper accepts the G-code (real Orca, U1 and AD5X)** on every pull request that runs the full
suite. It slices the jobs in `slice_samples.py` with the pinned OrcaSlicer, builds the two images, proves the check on
bad files and genuine recordings (`ci.sh selftest`), then checks the slices (`ci.sh samples`). To add a case, add it to
`SAMPLES`. Verdicts are in the job summary.

- The self-test fails: the virtual printer or an outside source is broken, not Print Handy's G-code.
- Only the last step fails: that printer's Klipper would have stopped or skipped something in our file.

It only reports for now: the job turns red, the run still passes, so it cannot block a release. Make it count (drop
`continue-on-error` and the test that asks for it) once a few weeks of runs have shown no false alarm. The images are
built in the job and not published, because they contain vendor files.

## Recommendation

- **GitHub Actions: the batch check, for `u1` and `ad5x`.** Done, see below. Best value here: it is quick, gave the same
  verdict on every repeat after a rounding fix (16 of 16 runs of the file that had flipped), and catches the class of
  mistake that reached a real print on 2026-12-17.
- **Nightly rig: one live print each on `u1` and `ad5x`.** This covers what batch mode cannot: Print Handy reading real
  `print_stats`, `zmod_color` and `print_task_config`, tool changes, pause, cancel and completion (pause, resume and
  cancel were tried on `stock` only so far). Use small files:
  5 minutes for the U1 recording, 20 for a four-toolhead job, 10 to 12 for the AD5X.
- **Stock: leave it running for manual tests**, low priority for the nightly. The generic profile is the least likely
  to break.
- **Not worth it:** simulavr, clocks faster than real time, and reproducing Flashforge's screen software.
