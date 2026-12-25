# Test rig: Matrix, staging and journeys

End-to-end checks of the chat flow without a real print. A scripted Matrix user drives a staging
Print Handy, which slices with the real slicer and starts prints on simulated printers. Everything
runs on one LAN machine with Docker. Nothing here is part of the product or its release image.

| Folder | What it is |
|---|---|
| `matrix/` | A Tuwunel homeserver (federation and encryption off) and `bootstrap.py`, which creates the accounts and the unencrypted test room |
| `staging/` | Settings and a compose override for a staging Print Handy on the Matrix platform, with two simulated printers sharing one room |
| `journeys/` | `rig.py` (the driver), one script per journey, `run.sh` and `nightly.sh` |
| `sim/` | The Moonraker printer simulator (separate change) |
| `vklipper/` | Real Klipper on a simulated board, and the CI G-code check (separate change) |

## Setting it up

All paths below are under `~/ph-rig` on the rig machine.

1. `matrix/`: create `.env` with `REG_TOKEN` and `CATDUCK_PASSWORD`, `BOT_PASSWORD`, `DRIVER_PASSWORD`
   (random values, mode 600), run `docker compose up -d`, then `python3 bootstrap.py`. It writes
   `rig-state.json` (room id, bot and driver tokens, mode 600) and is safe to run again.
2. Start the simulators from `sim/` on ports 7125 (AD5X) and 7126 (U1).
3. `staging/`: copy the repo's `docker-compose.yml` here beside the override, copy
   `settings.example.yaml` to `settings.yaml` and fill in the two placeholders, and create `.env`
   with `PRINT_HANDY_IMAGE`, `MATRIX_ACCESS_TOKEN` (the bot token), `WEBUI_ACCESS_TOKEN` and
   `SPOOLMAN_HOST=0.0.0.0`. Then `docker compose up -d`.
4. Give each printer a hardware record and spools once (see "Seeding" below).
5. `journeys/`: copy `tests/corpus/cases/single-part/model.3mf` here as `cube.3mf`.

None of the `.env` files or `rig-state.json` belong in git.

## Running

```
~/ph-rig/journeys/run.sh                 # every journey
~/ph-rig/journeys/run.sh u1_cancel       # one journey
```

Exit code 0 means every journey passed. A run takes a lock, so a second run started at the same
time exits with 3: two testers in one room answer each other's questions. After a failed journey
the simulators are reset.

`nightly.sh` pulls the image staging is configured for, recreates staging if it changed, resets the
simulators, runs every journey, writes a log under `~/ph-rig/logs/` and posts one line with the
result in the test room. If the pull fails, staging cannot be started, does not become healthy, or is not
running the pulled image, it stops, runs no journey and posts a failure, so a pass always means the
pulled image was tested. Run it from a
systemd user timer.

You can log in to the homeserver from the LAN with a desktop Matrix client and use the same room by
hand. The bot treats you exactly like the scripted tester.

## Journeys

| Journey | Covers |
|---|---|
| `u1_single_color` | Upload, printer choice in a shared room, color, copies, real slice, start, completion, the ping, and the spool charge matching the start post |
| `u1_pause_resume` | `/print-pause`, the pause alert, `/print-resume` with its confirmation, finish, full charge |
| `u1_cancel` | `/print-stop` with its confirmation, no completion post, no charge for a print stopped at the start |
| `u1_runout` | A filament runout from the simulator, a pause alert, reload, resume, finish. Whether the alert names the runout is reported as a gap and enforced only with `RIG_REQUIRE_RUNOUT_REASON=1`, because what a real U1 reports on a runout pause is still an assumption in the simulator |
| `ad5x_single_color` | The single-color flow on the AD5X, including the screen color question, with the printer's own Moonraker charging Spoolman |

A journey answers every question by its number, found from the choice text, never by typing the
choice text.

## Writing a journey

Copy an existing one. `rig.Chat` only sees messages sent after it was created.
`chat.answer(question, choice)` waits for an unanswered question containing `question` and replies
with the number of the choice starting with `choice`. `chat.first_of((a, b))` handles a flow that can
ask either of two things next. Check results with `rig.check`, against the chat, the simulator
(`rig.print_state`, `rig.sim_state`, `rig.sim_post` for faults), Spoolman (`rig.spools`) and the
staging log (`rig.staging_errors`). A journey that acts mid-print slows the simulator first and
restores its speed in `finally`.

## Seeding

A fresh roster printer has no hardware record. For each printer run, in the staging container,
`python3 -m print_handy.core.printer_state repair --printer <id> --from-printer --nozzle-type <type> --apply`,
then load spools in chat with `/spool change <slot> <spool#>`.

The AD5X needs two things written into its record by hand, because the simulator replays a real
AD5X and that printer does not report a nozzle size where the repair reads it:
`axis_limits_mm`, and the confirmed Z offset fields (`z_offset_mm`, `z_offset_verified`,
`calibration_baseline`, `calibration_authority`), with the same shape as `hardware_record()` in
`tests/replay/helpers.py`. This is a rig workaround, not a supported setup path.

## What it does not cover

Buttons, slash commands and message layout on Discord (a bot cannot press another bot's buttons),
anything physical, and any printer behavior the simulator only assumes. The simulator's README
lists those assumptions.
