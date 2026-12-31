# Snapmaker printers (U1)

[Documentation home](README.md) · [Printer profiles](PRINTER-PROFILES.md)

The Snapmaker U1 works through **Moonraker**. It runs Klipper-based firmware and it is a tool changer: four toolheads, not a filament feeder. Support rests on the manufacturer's published specification, and no U1 has printed through Print Handy yet. The templates are generic files this project wrote, except the start, end and head-change G-code, which follow OrcaSlicer's U1 profile ([source and differences](#start-end-and-head-change-g-code)).

| Model | Key | Bed (mm) | Height | Tools |
|---|---|---|---|---|
| U1 | `snapmaker.u1` | 270 × 270 | 270 | 4 independent toolheads |

Select it with `printer.model: snapmaker.u1`.

`filament_slots` stays 1. `tool_count` is 4. Slicer tool 0 prints with toolhead 1, tool 1 with toolhead 2, and so on. A file that remaps a tool onto a different head is refused. In a selected-tool split, the bound toolhead's filament record supplies the spool; the global active-spool pointer is not required.

A job prints with the toolhead picked for it, STL files included: an STL is wrapped as a one-object 3MF so the pick reaches the slicer, and a sliced file that selects any other toolhead is refused. Each picked toolhead needs its own filament record; a missing one is refused before slicing, with the toolhead named. No active spool is needed. When nobody picked a toolhead (a CLI slice, or the convert page with the material left blank), the toolhead whose record holds the active spool is used, or the only loaded one when there is no active spool. If neither names exactly one toolhead, the slice is refused instead of starting on toolhead 1.

Layer heights, line widths and the support clearance check use the picked toolhead's nozzle: the size in the hardware record, or, without one, the size `toolheads` gives that head. Toolheads of different sizes cannot share a job.

## Moonraker

Set `services.moonraker_url` to the printer's Moonraker endpoint (for example `http://192.168.1.70:7125`). Upload, start and watch use the same Moonraker path as any other Klipper printer. The web UI lists `snapmaker.u1` with the other registered models.

Published limits, used by the guard and not confirmed on a machine: 300 °C nozzle, 100 °C bed, stock 0.4 mm stainless steel nozzle. The guard also refuses start markers that belong to other ecosystems (`START_PRINT`, ZMod color commands). It does not claim the rest of a file is a valid U1 start.

A file that uses the U1's native start (a bare `PRINT_START` or any `SM_PRINT_*` line) gets extra offline checks, read from the macros of a live U1 (firmware 2.1.2): `PRINT_START` and `PRINT_END` take no arguments, so an argument that would carry a temperature is refused; the purge macros default to 250 C, so a purge that is not at the first-layer temperature is refused; an `SM_PRINT_EXTRUDER_PREHEAT` `TEMP` is held to its head's profile and the hotend ceiling like an `M104`; every heater command (an `S` or `R` target) is held to the selected head's profile temperature, and every head the file selects must have an `M109` wait at its first-layer or printing temperature as its latest target before it first extrudes (an `M104` alone only sets the target); tool indexes stay on T0 to T3; and `BED_MESH_CALIBRATE` is accepted in that file because the U1 firmware defines it. The homing order is checked too, because `PRINT_START` homes nothing on a U1: a move of X, Y or Z before a `G28` has homed Z is refused, as is a `T<n>` before a `G28` has homed X and Y, and a change to a different toolhead before a `G28` has homed Z. That is the order of Snapmaker's own start (`G28 X Y`, the printing head, `G28 Z`, the plate check, the bed mesh, then the first move across the bed); a file in the older shape, with no homing before its first toolchange, stopped on a U1 with "Must home Z axis first". A file with `START_PRINT` is refused as before. `SM_PRINT_AUTO_FEED`, `_EXTRUDER_PREHEAT` and `_CHECK_SWITCH_EXTRUDER` act only on heads flagged in the printer's `print_task_config.extruders_used`; a file cannot prove that flag, so the verifier reports it as unverified unless a live read is supplied. This is offline file checking, not a claim that a U1 has printed through Print Handy.

A multi-color slice changes toolheads in the order of OrcaSlicer's own Snapmaker U1 (0.4 nozzle) profile (its change G-code dated 20260607): the head lifts up to 1.5 mm clear of the print (less near the 270 mm height limit), the next head is waited to its temperature, selected, sent `SM_PRINT_PREEXTRUDE_FILAMENT`, and waited for again before it prints. A change back to the head the print started with is not sent that macro again, as in that profile. In Snapmaker's published firmware that macro primes only heads the printer's print task has flagged, so Print Handy flags the heads a file uses before it starts it ([details](#what-the-u1-firmware-does-with-it)). Two differences from Snapmaker's own files remain: a head that is waiting its turn stays at printing temperature instead of cooling to an idle one, and the next head is not preheated ahead of the change. This was checked on real OrcaSlicer output in CI, not on a printer.

The launch check before an upload runs the same native checks and ties them to the job's approved temperatures: every positive bed target must be the approved bed temperature and an `M190` must wait for it before the first extrusion, and every head the file selects must be sliced at the approved hotend temperature and have an `M109` wait for it before it first extrudes. When a job's slice recorded a temperature for each toolhead it uses, each head is held to its own; a head the job recorded none for is refused, as is a record that cannot be read. A job sliced before those were recorded is held to its one approved temperature. Orca writes one `nozzle_diameter` per head for the U1 (`0.4,0.4,0.4,0.4`); every head the file selects must have the installed nozzle.

Before slicing, every installed nozzle is checked, not only the ones a job uses. Only a 0.4 mm profile is tuned for the U1, so any other size is refused with the toolhead, its size and the supported size named. Each toolhead a job uses is sliced with its own spool's material, temperatures, vendor profile (with its flow) and density. All of them share one bed, so spools of different material families, or with bed temperatures more than 10 °C apart, are refused before slicing.

The adapter has an unwired helper (`spool_remain_g`) that reads `filament_remaining_g` or `spool_remain_g` from a toolhead object in a status sample when one carries it. Nothing in the status, intake or low-filament paths calls it yet, so Print Handy does not currently report or act on U1 spool remain. A missing field would not be treated as an empty spool. Those field names are guesses and the U1's real object names have not been confirmed.

## Temperatures and warming the bed

The start confirmation and the **Preparing to start** message show the temperatures the first layer prints at, for example `Target temperatures: nozzle 220 °C, bed 55 °C`. The printer's screen shows other nozzle temperatures first: the start G-code warms the nozzle to 140 °C, then cools and reheats it in steps while it homes and cleans, before the target.

While the first slice runs, Print Handy offers to warm the bed: "While I slice, I can warm the bed to 55 °C so the print starts sooner. Is the bed clear?" **Bed is clear, warm it up** heats the bed only, and only on an idle printer. Nothing heats without that press, the heat turns off again if the print does not start, and an offer nobody pressed is removed when the slice is done. The start confirmation still asks about the bed. This offer is for Moonraker printers without their own screen control, like the U1; the AD5X does not get it.

## Start, end and head-change G-code

The U1's start, end and head change follow OrcaSlicer's own profile, `Snapmaker U1 (0.4 nozzle)`:

| | OrcaSlicer (followed) | Snapmaker's own slicer (compared only) |
|---|---|---|
| Repository | `OrcaSlicer/OrcaSlicer` | `Snapmaker/snapmaker-profiles`, used by `Snapmaker/OrcaSlicer` |
| Release | v2.5.4 | v2.4.3 |
| Commit | `74449c731fb5`, 2026-12-14 | `655b5b7f1711`, 2026-11-19 |
| Path | `resources/profiles/Snapmaker/machine` | `Snapmaker/machine` |
| G-code dates | start 20260128, end 20260605, head change 20260607 | start 20260128, end and head change 20261003 |
| Nozzles with this G-code | 0.2, 0.4, 0.6, 0.8 mm, identical text | 0.2, 0.4, 0.6, 0.8 mm, identical text |

Print Handy supports only the 0.4 mm nozzle on the U1. OrcaSlicer also lists a mixed `0.4+0.6` machine, which carries no start of its own and inherits a different one from its base profile. A verbatim copy of OrcaSlicer's text is kept with the tests, and CI fails if Print Handy's text, or the text the pinned OrcaSlicer ships, stops matching this list.

### Differences from OrcaSlicer's profile

| Part | OrcaSlicer | Print Handy | Status |
|---|---|---|---|
| Start | `SM_PRINT_CHECK_SWITCH_EXTRUDER`; `SM_PRINT_EXTRUDER_PREHEAT`, `SM_PRINT_AUTO_FEED` and `SM_PRINT_FLOW_CALIBRATE` for the heads; then `M104 S0` for all four | left out | Deliberate (#2203): with the heads flagged they would also feed filament, preheat and calibrate flow, and the resets only undo their 140 °C preheat |
| Start | everything else | the same commands in the same order | Same |
| End | a lift before `PRINT_END` when printing by object | left out | Print Handy does not ask for by-object printing |
| End | `PRINT_END`, `TIMELAPSE_STOP` | the same | Same |
| Head change | lifts 1.5 mm | lifts 1.5 mm, or less near the height limit | Deliberate (#2268) |
| Head change | one `M109` before `T<n>` | the same, and a second one after the pre-extrusion | Deliberate (#2268): the launch check relies on it |
| Head change | an absolute lift when printing by object | left out | As for the end |
| Head change | `SET_VELOCITY_LIMIT ACCEL=3000` when changing to PVA | left out | Not decided |
| Between layers | `G92 E0`, `TIMELAPSE_TAKE_FRAME`, `DEFECT_DETECTION_DETECT`, and the layer number in `SET_PRINT_STATS_INFO` | not set | Not decided: the U1 is not told the layer number, takes no timelapse frames and gets no per-layer defect check from the file |
| Pause | `M600` | not set | Not decided |

Snapmaker's own start differs from OrcaSlicer's, and so from Print Handy's: it retracts 2 mm after the pre-extrusion, cleans the nozzle a second time 60 °C below printing temperature, cools by 100 °C instead of 90 °C for filament printed at 265 °C or more, probes an 11 × 11 mesh of the whole bed instead of the print's area, adds the Graphic Effect Plate, takes the purifier mode from a setting only its slicer has, and does not have the two `SET_*` lines at the top.

### What the U1 firmware does with it

This was read from Snapmaker's published source, `Snapmaker/u1-klipper` at `ec74215dee20` (firmware 2.2.0) and `7ac453b50fe6` (2.1.0), and `Snapmaker/u1-moonraker` at `5c6acec79100` (2.2.0). It was not tried on a printer, and a modified firmware can differ.

- Print Handy starts a job with Moonraker's `/printer/print/start`, which runs `SDCARD_PRINT_FILE`. That start sets nothing in the printer's print task, so Print Handy sets it first, after the upload: `SET_PRINT_USED_EXTRUDERS` flags exactly the heads the file selects in `print_task_config.extruders_used`, and `SET_PRINT_PREFERENCES BED_LEVEL=1` turns bed leveling on. It reads both back. If the printer reports something else, the print does not start and the chat says why. A file that selects no toolhead cannot replace the flags, so it does not start while flags from an earlier, unsent start remain. The firmware has no command that clears the head flags alone, so a start that is refused after they were written can leave them set: Print Handy sends the earlier flags again when there were any. This also covers a start that is refused after the setup, by a later check or by the printer itself. The refusal says so when flags may remain, and the next print started through Print Handy sets them again. When it is not certain that the start failed, such as a lost reply, nothing more is sent, because the printer may be printing. Bed leveling stays on after a refused start. A firmware without these commands still starts, and the chat says that priming and the bed mesh could not be confirmed. The firmware clears both settings when a print ends.
- `SM_PRINT_CHECK_SWITCH_EXTRUDER` picks each flagged head once, `SM_PRINT_EXTRUDER_PREHEAT` sets a flagged head's temperature, `SM_PRINT_AUTO_FEED` loads a flagged head's filament, and `SM_PRINT_FLOW_CALIBRATE` calibrates a flagged head if flow calibration is also on. Print Handy leaves them out, so none of this happens. Load the filament yourself before a print.
- `SM_PRINT_PREEXTRUDE_FILAMENT` returns without extruding when the head is not flagged. With the flags above it primes each head the print uses, once per print.
- `SET_PRINT_AUTO_BED_LEVELING` and `SET_TIME_LAPSE_CAMERA`, the first two lines of OrcaSlicer's start, are not commands in either of those firmware versions (1.2.0 still had them), and Klipper only reports an unknown command. `BED_MESH_CALIBRATE` returns without probing during a print unless bed leveling is on in the print task, which is why Print Handy turns it on before each start. This makes the start of a print longer. If the printer's console says "configuration does not do auto-leveling", the mesh was skipped.

## What is not supported

- Snapmaker 2.0, Artisan, J1, and any machine that is not the U1.
- Copying or generating complete Snapmaker Orca profiles. Only the G-code named under [Start, end and head-change G-code](#start-end-and-head-change-g-code) follows one.
- Applying firmware updates. The U1 is a vendor fork; Print Handy does not drive its updater.
- Any claim of a successful print on real hardware.

## Multicolor feasibility report

For a project that uses more logical filaments than the U1's four
toolheads, Print Handy has a read-only feasibility report builder
(`print_handy/core/u1_feasibility.py`). The Web UI shows it for an
archived job at `/u1-feasibility/<job id>`, linked from the Sliced files
page; it is read-only, and no chat command shows it. Per plate it lists the logical
filaments, any support-only filaments, and whether painting or height
changes interleave several filaments within a plate's layers. The
report collapses no colors and plans no swaps, and it changes nothing
about the status above: the U1 remains unverified on real hardware.
