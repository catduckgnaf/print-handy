# Printer simulator

A Moonraker that belongs to no printer. It serves the HTTP and websocket API Print Handy uses, takes
an upload, and plays the uploaded G-code on a sped-up clock: heating, homing, layers, tool changes,
filament per tool, completion, history. A control API under `/_sim` does what a person at the printer
or a broken printer would do. It needs Python 3.12 or newer and `websockets`, both of which the Print
Handy release image has, and it imports nothing from Print Handy.

It never contacts a real printer. It has no authentication, so keep it on a test network.

## Run it

```sh
docker compose -f rig/sim/compose.yaml up -d --build
```

That starts the AD5X on port 7125 and the U1 on 7126. `--profile extra` adds a generic Klipper printer
on 7127. Without Docker, from `rig/sim`:

```sh
python -m moonraker_sim --printer ad5x_zmod:7125 --printer snapmaker_u1:7126
```

| Setting | Option | Default |
|---|---|---|
| `SIM_SPEED` | `--speed` | 30 printer seconds per real second |
| `SIM_SPOOLMAN_URL` | `--spoolman-url` | none (compose: port 7912 on the host) |
| `SIM_DATA` | `--data` | `./data`: uploads, history, database. They survive a restart |

The AD5X charges its active spool itself, so a Spoolman must answer at `SIM_SPOOLMAN_URL`, and it must be
the one Print Handy uses. When none does, usage waits in `pending_reports` of `GET /server/spoolman/status`,
the reason is in `spoolman_error` of `/_sim/state`, and the print looks free. Print Handy's bundled Spoolman
is reachable from here only with `SPOOLMAN_HOST=0.0.0.0` and its port published.

A whole print by hand:

```sh
P=http://localhost:7125
curl -s "$P/_sim/demo.gcode?layers=40" -o demo.gcode
curl -s -F file=@demo.gcode -F root=gcodes $P/server/files/upload
curl -s -H 'Content-Type: application/json' -d '{"script":"SET_ZCOLOR FILENAME=demo.gcode T0=2"}' $P/printer/gcode/script
curl -s $P/_sim/state
```

The AD5X holds that third request open for about 8 seconds at speed 30, as the real one holds it through
its preparation. On the U1 and generic Klipper, start with
`curl -s -X POST "$P/printer/print/start?filename=demo.gcode"`.

## Control API

`GET /_sim` lists every control with its arguments. Arguments go in the query or a JSON body.

| Request | What happens |
|---|---|
| `GET /_sim/state` | The simulator's own view, with the layer, filament per tool and slot, heaters |
| `GET /_sim/log` | Every request received, with body, status and upload hash. `since`, `method`, `path` and `unhandled` filter it; `DELETE` clears it |
| `POST /_sim/pause`, `resume`, `cancel` | Someone at the printer's screen |
| `POST /_sim/external_start` | A print Print Handy did not start (`filename`, or a new demo file) |
| `POST /_sim/runout` | Filament runs out and the print pauses. It pauses again after a resume until `POST /_sim/filament {"slot": 2}` loads it. `slot_empty: false` leaves the feeder reading loaded |
| `POST /_sim/jam` | The feeder reports a jam and pauses |
| `POST /_sim/error {"message": ...}` | The print fails with that Klipper error |
| `POST /_sim/shutdown`, `firmware_restart` | Klipper shuts down; Klipper restarts |
| `POST /_sim/disconnect {"seconds": 20}` | Moonraker loses Klipper. Without `seconds`, until `POST /_sim/reconnect` |
| `POST /_sim/hold {"path": ...}` | The next request to that path is answered late (`seconds`, or until `DELETE /_sim/hold`), with an error (`status`), or not at all (`drop`). The printer still acts unless `before` is true. `contains` picks one script, `count` more requests |
| `POST /_sim/speed {"factor": 200}` | Change the clock |
| `POST /_sim/objects {...}` | Merge fields into the status objects, for a state nothing else reaches |
| `POST /_sim/reset` | Idle, cold, loaded. `everything: true` also forgets files, history, database and log |

What `/_sim` did is not in the log, so the log holds only what the bot sent.

## What it does on purpose

- A file fails the way Klipper fails it: moving before homing, leaving the axis limits (AD5X and
  generic), extruding cold, changing U1 heads before Z is homed.
- An unknown command prints `// Unknown command:"X"` and the print goes on.
- A printer with the Spoolman component charges its active spool while it prints, as Moonraker does. The
  U1 has no such component and answers 404.
- A path nothing here answers returns 404 and is marked `unhandled` in the log.

## Known behaviour that is not a simulator fault

Both show a gap in Print Handy, so they are kept rather than smoothed over.

- **U1: `print_stats.info.current_layer` stays 0 for the whole print.** Klipper learns the layer only from
  `SET_PRINT_STATS_INFO`; it does not read `;LAYER_CHANGE` comments. A U1 file sliced by Print Handy on
  2026-12-24 had 83 layer comments and one such command, `TOTAL_LAYER=83 CURRENT_LAYER=0`, because the
  U1 profile has no layer change G-code ([docs/SNAPMAKER.md](../../docs/SNAPMAKER.md)). The AD5X and generic
  profiles send it, and their layer advances. For a test that needs the real layer, `layer` in
  `/_sim/state` counts the comments on every printer. That a real U1 does not fill the field in some other
  way is assumed (`u1-layer` below).
- **AD5X: `repair --from-printer` refuses.** It reads `nozzle_diameter` from the `extruder` status object.
  The recording of the real printer has none there, only under `configfile.settings`. Do not add it to
  the personality.

## Limits

- Durations are printer seconds while start and end times are real, so at speed 30 a print's
  `total_duration` is about 30 times `end_time - start_time`, and the bot's remaining time runs fast.
- A file is read when it starts, about 10 seconds per million moves on a small machine. The printer says
  `printing` at 0% until then (`reading_file` in `/_sim/state`).
- Acceleration is ignored, so prints are shorter than the slicer's estimate. An excluded object is
  listed but still printed.
- The AD5X is screenless (`display_off=1`), as recorded. The stock screen's port 8898 is not simulated.
- Printing from an empty slot is a runout pause. Webcams, timelapse and firmware updates are not
  simulated.

## Adding a personality

Copy `personalities/klipper_generic.toml` and pass its name, or a path to it, to `--printer`. A second
AD5X needs no file at all: run `ad5x_zmod` again on another port with another `--data`.

| Table | Meaning |
|---|---|
| `recordings`, `[recorded]` | Folder under `tests/fixtures/printers` and its files: `objects` (a list, merged in order), `printer_info`, `server_info` |
| `[objects.NAME]` | Status fields laid over the recording. Job, heater, position and idle fields are the simulator's |
| `[machine]` | `tools` is `single`, `slots` (one hotend, a feeder) or `toolheads`; also heaters, rates, limits, `spoolman`, `unpack_3mf` |
| `[macros.NAME]` | `gcode` with `{PARAM}`, `{PARAM\|default}`, `{file.first_layer_bed_temp}` (metadata of `FILENAME`) and `{mesh.PARAM}` (blank when that mesh is not saved); `[[macros.NAME.set]]` writes status fields |
| `[commands]` | Vendor commands that exist and change nothing reported |
| `[filament]`, `[faults]` | Sensor and slot objects; console lines and message of a runout or jam |
| `[responses."/path"]` | A fixed answer to a GET |
| `[config]` | Files in the config folder |
| `[demo]` | Start and end of the demo file |

Mark a value nobody has seen on the printer with `# ASSUMED(some-id)` and add the id below. A test
compares the two lists.

## Assumed, not recorded

Each line says what would settle it. All of it can be read from the printer with GET requests, except
where a print or a pause has to be watched.

### Flashforge AD5X

| Id | Assumed | How to settle it |
|---|---|---|
| `ad5x-start` | The order inside a `SET_ZCOLOR` start: heat, home, wait. Its length, about 239 s, is from the recording | `PRINT_HANDY_RECORD_STARTS=1` during one start ([docs/ZMOD.md](../../docs/ZMOD.md#recording-a-live-start)) |
| `ad5x-mesh-line` | The console line is `info Printing with bed mesh: auto`; only the text after `info` is certain | `/server/gcode_store` after a start |
| `ad5x-cancel` | A cancel goes straight to `standby` with no file name | `print_stats` polled during a cancel |
| `ad5x-runout` | A runout prints nothing on the console | `/server/gcode_store` after a runout |
| `ad5x-ifs` | `zmod_ifs.Chan`, `zmod_ifs.next_cmd_delay` and `FFMInfo.channel` exist and follow the slot in use | `/printer/objects/query?zmod_ifs&FFMInfo` |
| `ad5x-config` | `configfile.config` stepper bounds equal the recorded toolhead limits; the text of `printer.cfg` | `/printer/objects/query?configfile` |
| `ad5x-version` | The installed ZMod is 1.7.6 | `/machine/update/status` and `/machine/system_info` |
| `ad5x-timing` | Heating, cooling and slot change speeds | Any recorded print |

### Snapmaker U1

Only its macros, the `print_task_config` flags, its version string, the missing Spoolman component and the
"Must home Z axis first" stop come from a real U1.

| Id | Assumed | How to settle it |
|---|---|---|
| `u1-info` | Host name, paths, component and folder lists | `/printer/info`, `/server/info` |
| `u1-sensors` | Four `filament_motion_sensor eN_filament` objects with `enabled` and `filament_detected` | `/printer/objects/list`, then query them |
| `u1-nozzle` | Each `extruder` status object reports `nozzle_diameter`. Not recorded from a U1: it is there because Print Handy's own test fakes have it, and the AD5X lacks it. A repair that passes here proves nothing about a real U1 | `/printer/objects/query?extruder&extruder1` |
| `u1-layer` | The firmware does not advance `current_layer` by itself | `print_stats` polled during a print |
| `u1-limits` | Axis bounds of 0 to 270 mm, so they are not enforced; the text of `printer.cfg` | `/printer/objects/query?configfile&toolhead` |
| `u1-homing` | The X and Y texts of "Must home Z axis first" | Snapmaker's Klipper source |
| `u1-mesh-line` | The `//` before "configuration does not do auto-leveling" | `/server/gcode_store` after a start |
| `u1-pause` | A runout or jam pause gives no reason on the console or in `print_stats.message` | `/server/gcode_store` and `print_stats` during a pause |
| `u1-cancel` | A cancel ends in `cancelled` and keeps the file name | `print_stats` after a cancel |
| `u1-timing` | Heating, cooling and head change speeds | Any recorded print |

Simulating stock Klipper and Moonraker answers (error texts, `{}` for an object that does not exist, 422
for a wrong checksum) follows their source, not a recording of these printers.

## Tests

```sh
python -m pytest rig/sim/tests
```

They need `pytest` and `websockets` and start their own simulator on a free port.
