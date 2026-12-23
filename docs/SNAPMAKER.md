# Snapmaker printers (U1)

[Documentation home](README.md) · [Printer profiles](PRINTER-PROFILES.md)

The Snapmaker U1 works through **Moonraker**. It runs Klipper-based firmware and it is a tool changer: four toolheads, not a filament feeder. Support rests on the manufacturer's published specification, and no U1 has printed through Print Handy yet. The templates are generic files this project wrote; Snapmaker's own profiles and OrcaSlicer's profiles are not shipped.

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

The launch check before an upload runs the same native checks and ties them to the job's approved temperatures: every positive bed target must be the approved bed temperature and an `M190` must wait for it before the first extrusion, and every head the file selects must be sliced at the approved hotend temperature and have an `M109` wait for it before it first extrudes. When a job's slice recorded a temperature for each toolhead it uses, each head is held to its own; a head the job recorded none for is refused, as is a record that cannot be read. A job sliced before those were recorded is held to its one approved temperature. Orca writes one `nozzle_diameter` per head for the U1 (`0.4,0.4,0.4,0.4`); every head the file selects must have the installed nozzle.

Before slicing, every installed nozzle is checked, not only the ones a job uses. Only a 0.4 mm profile is tuned for the U1, so any other size is refused with the toolhead, its size and the supported size named. Each toolhead a job uses is sliced with its own spool's material, temperatures, vendor profile (with its flow) and density. All of them share one bed, so spools of different material families, or with bed temperatures more than 10 °C apart, are refused before slicing.

The adapter has an unwired helper (`spool_remain_g`) that reads `filament_remaining_g` or `spool_remain_g` from a toolhead object in a status sample when one carries it. Nothing in the status, intake or low-filament paths calls it yet, so Print Handy does not currently report or act on U1 spool remain. A missing field would not be treated as an empty spool. Those field names are guesses and the U1's real object names have not been confirmed.

## What is not supported

- Snapmaker 2.0, Artisan, J1, and any machine that is not the U1.
- Copying or generating Snapmaker Orca or Snapmaker Orca profiles. The shipped templates are generic.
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
