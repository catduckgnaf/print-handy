# OpenCreator printers

Flashforge Creator 5 and Creator 5 Pro printers running
[OpenCreator](https://opencreator.readthedocs.io/en/latest/), the custom
firmware from the FlashForge-C5-Modding-Group. OpenCreator replaces the
stock host software with Kalico (a Klipper fork) and upstream Moonraker,
with Fluidd or Mainsail as the web UI, an AFC standalone toolchanger for
the four toolheads, and Moonraker Timelapse. It is a second, mutually
incompatible custom firmware for hardware Print Handy already supports
on [ZMod](ZMOD.md): a printer runs one or the other, never both, and
each firmware has its own Print Handy model.

| Model | `[printer] model` | Build volume | Filament system | Status |
| --- | --- | --- | --- | --- |
| Flashforge Creator 5 | `flashforge_opencreator.creator5` | 256 x 256 x 256 mm | 4 independent toolheads | Supported (see the verification note below) |
| Flashforge Creator 5 Pro | `flashforge_opencreator.creator5_pro` | 256 x 256 x 256 mm | 4 independent toolheads | Supported (see the verification note below) |

The research behind these profiles is
[#1490](https://github.com/catduckgnaf/print-handy/issues/1490).

## Verification status: source-verified contracts, not hardware verified

Every OpenCreator contract in this page and in the profiles was checked
against the OpenCreator documentation site and the shipped config tree
in the upstream `opencreator-fs` repository on 2026-11-14. A second
research pass the same day read the firmware's own source (the
OpenCreator fork of Kalico, default branch at the commit the 0.0.7.4
release ships, and upstream Kalico) and source-verified the contracts
tranche 1 had to leave open: the dispatcher's synthesized print start,
the `creator5_toolchanger` status shape, and the AFC lane objects and
their map. Those contracts are graded source-verified below. No
OpenCreator printer has printed through Print Handy. Read-only captures
shared on #1490 establish selected Moonraker component and record shapes,
not successful print or calibration execution. Nothing here is hardware
verified as a complete workflow yet. Treat these profiles as source-backed,
offline-tested contracts; a hardware pass remains tracked by #1490.

## Public beta: upstream's own warning

OpenCreator calls itself development software on its home page, its
firmware page and its install page: public alpha until 0.1.0, public
beta since. Its own words: do
not treat any full custom firmware from the project as complete, and
outside reviews or videos may be out of date or not working. The first
public release (0.0.1) was 2026-10-16 and releases have landed near
daily since. Release 0.1.0 (2026-12-01) moved the project to public
beta, with numbered `0.1.x` releases from then on; beta is still
development software, and nothing below relaxes because of the new
label. Several features are still marked Testing, Untested or
Planned upstream, including filament runout switchover (Untested) and
ACE Pro multiplexing (Planned). Print Handy support is therefore an
opt-in firmware variant you select on purpose with the model keys
above, never a silent extension of the ZMod Creator profiles.

## Editions

| Edition | What it is | Print Handy position |
| --- | --- | --- |
| OpenCreator CFW | Kalico, Moonraker and a web UI on the printer's own computer; the installer replaces the stock host software end to end and flashes all four MCU boards | The edition these profiles target |
| OpenCreator for SBC | The same stack on a Raspberry Pi or other SBC, with the printer's boards tunneled over one USB gadget cable; Moonraker's address is the SBC's address | Same profiles; point `services.moonraker_url` at the SBC |
| OpenCreator Legacy | The stock FlashForge stack plus comfort mods; upstream says it no longer gets meaningful updates or Discord support | Not an OpenCreator target here: a Legacy printer is a stock printer for Print Handy's purposes, and there is no stock Creator profile yet |

## Guided setup, camera and SBC edition

Select the Creator base or Pro model for the installed firmware. Once the
Moonraker address is entered, setup reads `/printer/objects/list`. An exclusive
`creator5_toolchanger` or `zmod_color` match offers the corresponding firmware
model while preserving base versus Pro. It changes nothing without confirmation
(answer key `use_detected_firmware`, with `p2_` etc. for additional printers).
Missing or conflicting evidence never selects a firmware. Readiness remains the
final mismatch guard. Print Handy does the slicing; an upstream slicer plugin
is not needed.

When a camera is requested, setup reads `/server/webcams/list` and offers the
first enabled camera with a snapshot URL. Relative paths resolve against the
web host, not the conventional Moonraker API port 7125. An explicit custom
web port is retained. A missing snapshot is not replaced with a guessed stream.
The offered URL can be edited; discovery is not a hardware camera test.

On SBC installs, set `services.moonraker_url` to the SBC, not the printer.
The update component may be `opencreator-updater`. Reboot and service control
use the SBC's normal Moonraker provider; do not infer printer-board control
from that. When the printer is airgapped its built-in camera is unavailable:
use a camera exposed by the SBC. Rendered timelapse files live on the SBC.
Print Handy uses Moonraker's `timelapse` file root rather than assuming a local
output folder. A real rendered-video retrieval on both editions remains
unverified; no timelapse path change or successful capture is claimed.

Calibration menus name OpenCreator's own macros and remain guide only until
hardware validation. PID, MPC, mesh, input shaper and screws never fall back
to generic Klipper execution. See [CALIBRATION.md](CALIBRATION.md).

## Install boundaries

- One touchscreen installer from a USB drive. It accepts only a
  Creator 5 (product ID 0028) or a Creator 5 Pro (product ID 0029) on a
  supported kernel package, and stops without changing anything
  otherwise.
- The claimed FlashForge firmware range is 1.7.8 to 2.0.2 (as of
  OpenCreator 0.2.0) with no update or downgrade needed first. The real
  gate is the kernel package (2.0.1 to 2.0.8): a future FlashForge
  release with a new kernel package needs an installer update before
  OpenCreator can be installed on it.
- The installer backs everything up before changing anything, and
  offers a full rollback to stock. Keep the backup: this is alpha
  software, and rollback is the recovery path.
- Install takes about 15 to 30 minutes, mostly backup, and the printer
  needs internet during install.

### Default SSH credential warning

The installer adds a root SSH login named `opencreator` with a
published, shared default password that the OpenCreator documentation
prints and tells users to change with `passwd`. Until the owner changes
it, anyone on the network who has read the same public documentation
can log in as root. Change it as part of the install, before the
printer is used. Print Handy never needs the SSH login; it talks to
Moonraker only.

## How Print Handy talks to it

Standard upstream Moonraker on port 7125, with the shipped
authorization trusting clients by address, not per client (the slicer
guidance says to remove serial numbers and API keys). Up to 0.1.7 the
shipped `trusted_clients` was `0.0.0.0/0`, every address. From 0.1.8
(`opencreator-fs` 019099810, upstream #31) it lists only private and link-local ranges (the three RFC 1918
private ranges, IPv4 link-local, loopback and IPv6 link-local; 0.1.10 adds the printer's own /24 when that is not a
private range). Tailscale and other CGNAT VPN addresses
(`100.64.0.0/10`) are deliberately left out upstream. A Print Handy
host that reaches the printer from such an address is refused with
401 (Print Handy names `MOONRAKER_API_KEY` in that failure). The fix is
on the printer: add the host's range to `trusted_clients`, or turn on
`enable_api_key` (shipped `false`) and give Print Handy the key as
`MOONRAKER_API_KEY`. Print Handy does not log in with a Moonraker user,
so upstream's other suggestion (`force_logins` with a user) does not
serve it. Set `services.moonraker_url` to the
printer (CFW) or to the SBC (SBC edition). Print start is a normal
Moonraker `/printer/print/start`. Two upstream differences to know:

- The machine provider is disabled and replaced by an OpenCreator
  Moonraker component for host reboot, shutdown and service restarts,
  so host power features that expect Moonraker's own machine API may
  not answer the usual way.
- The job queue defaults to not loading on startup and not advancing
  automatically; a queued job is started from Fluidd or Mainsail.

## Slicer differences from the ZMod Creator profiles

Print Handy's OpenCreator templates are the Creator pair's templates
with these deltas, each from the OpenCreator slicer documentation:

| Setting | ZMod Creator profiles | OpenCreator profiles | Why |
| --- | --- | --- | --- |
| Machine start G-code | `START_PRINT ... MESH=auto` form | The documented minimal form (next section) | OpenCreator has no `START_PRINT`; its start macro is synthesized by the firmware from the file |
| Label objects | Off | On (`gcode_label_objects`) | The firmware's adaptive mesh (KAMP) and per-tool purge lines use object labels |
| Exclude objects | Off | On (`exclude_object`) | Object exclusion from the web UI and screen needs it |
| Arc fitting | Off | Off (unchanged) | Arcs are not supported under Klipper |
| Retraction and deretraction speed | 30 | 45 on all extruders | Documented optional nicety (faster, little stringing in upstream testing) |
| Z-hop height | 0.4 | 0.3 on all extruders | Documented optional nicety (less Z stress, slightly faster) |
| Use 3MF instead of G-code | On in the template | Off (`use_3mf`) | Delivery is plain G-code (next section) |
| Host type and printer agent | OctoPrint-shaped values inherited from upstream profiles | Moonraker | The documented connection form |
| Machine end G-code | `END_PRINT` | Empty | Print end is firmware-owned; see below |

### The documented start form

The machine start G-code Print Handy writes for these models is, in
full:

```gcode
SET_PRINT_STATS_INFO TOTAL_LAYER=[total_layer_count]
M140 S[bed_temperature_initial_layer_single]
M191 S[overall_chamber_temperature]
M106
M106 P2 S0 ; center fresh air input fan off
M106 S0 ; model fan off
M106 P3 S0 ; filter unit fan off
G90
M83
```

What is absent is the point. There is no print-start macro line and no
nozzle heating line: a patched virtual_sdcard in Kalico synthesizes
`C5_PRINT_START` from the file's first and last 64 KB (first tool
command, first bed and nozzle heating lines, and Orca's config block)
when the file has no explicit line. Writing an explicit `C5_PRINT_START`
into the start G-code would replace the synthesized one and lose the
firmware's per-tool material, used-tools and idle-temperature filling,
so Print Handy never writes one. The form above is the Pro's: the base
Creator 5 has no chamber heater, so its start form omits the `M191`
line entirely and Print Handy never writes a chamber command for it.
OpenCreator's own slicer page shortened its example during 0.2.0 to the
first three lines and `M106 S0`. The longer form stays valid: the lines
it dropped set the Pro's `P2` and `P3` fans to off (ignored on a base
Creator 5) and select the absolute moves and relative extrusion the file
uses anyway.
The file header G-code is empty, because the FlashForge profile's
header time estimate otherwise hides the real estimate in Fluidd and
Mainsail.

Print Handy's verification models the same synthesis (source-verified
against the fork): the bed from the first `M140` or `M190`, the chamber
from the first `M141` or `M191`, the tool from the first `T0` to `T3`
line or the first used slot in Orca's `filament used [mm]` list, and
the hotend from the first `M109`, else the first `M104`, else the
selected tool's `nozzle_temperature_initial_layer` in the config block.
The synthesized command names the used tools as `USED_TOOLS=`, passes
Orca's first `first_layer_height` as `FIRST_LAYER_HEIGHT=`, and fills
`MATERIAL0` through `MATERIAL3` from the last `filament_type` line in
the footer (falling back to the header). Material entries are
upper-cased only when they match the firmware's allowed character set;
quoted names are unquoted first, and invalid or missing slots become
`UNKNOWN`. Verification's synthesized-start model includes these values
alongside the temperature and tool fields. A file
with no discoverable hotend temperature fails verification with the
firmware's own failure mode named, because that is what the printer
would do with it: fail before any motion. An explicit `C5_PRINT_START`
line in the file opts out of synthesis, and verification then checks
that line's own values instead.

Upstream's own reference for print-start configuration is the
OpenCreator Send plugin (see the scoped-out list below for why Print
Handy does not adopt it): it mirrors this same synthesis, and when an
operator changes a per-print option it writes the explicit
`C5_PRINT_START` line at the top of the file with the option switches
(`FLOW_CALIBRATION`, `PURGE`, `PURGE_LINE`, `PURGE_LINE_ALL_TOOLS`,
`BED_LEVELING`, `HOST_PRESSURE_ADVANCE`, and the build plate check)
set on it, which is exactly the opt-out above. Where the plugin's
mirror and the fork's dispatcher differ, the fork's current default
branch is the authority this page and Print Handy's model follow.

Machine end G-code is empty. Print end is firmware-owned
(`C5_PRINT_STOP`), there is no `END_PRINT` on this firmware, and the
one line the slicer documentation says to remove from the stock
profile's end G-code (`G1 X150 Y150 E-1.2 F12000`) is not present.

## Delivery: plain G-code, and what happens to 3MF uploads

These models deliver plain `.gcode`, always. The ZMod delivery setting
(`[printer] zmod_delivery_format`) belongs to the ZMod vendor only and
does not exist on this vendor, so the ZMod version floor can never
package an OpenCreator job as `.gcode.3mf`.

That matters because of what the firmware does with 3MF uploads: a
Moonraker component intercepts them and repacks the upload as a UFP
package carrying only the lowest-numbered plate's G-code and its
thumbnail. A ZMod-shaped `.gcode.3mf` package would survive as a print,
but its `slice_info.config` color and metadata work would be silently
discarded. Plain `.gcode` loses nothing on this firmware.

## Firmware mismatch warning

The two Creator firmwares publish different Moonraker objects, so
Print Handy can name the likely cause when a Creator model points at
the other firmware:

- An OpenCreator model pointed at a ZMod printer: the printer reports
  `zmod_color`, which OpenCreator never publishes, and readiness fails
  with a warning naming ZMod and the ZMod model keys.
- A ZMod Creator model pointed at an OpenCreator printer: a status
  sample carrying OpenCreator evidence (the `creator5_toolchanger`
  object, AFC objects, or the `opencreator` update component) and no
  `zmod_color` produces the mirror warning naming OpenCreator and the
  OpenCreator model keys.

The check reads object names only, never unverified inner fields, and
absence of evidence is treated as absence: a plain missing-object
failure keeps its usual wording.

`print-handy doctor` shows the same check on a `creator firmware` row
for every Creator model: which firmware the printer runs, and the
mismatch message when it is not the configured one. An unreachable
printer shows as unknown.

## Persistent feature switches (the Misc switches)

OpenCreator keeps virtual Misc switches that persist across restarts,
settable from Fluidd, Mainsail or `SET_PIN`; most are listed by
`C5_MISC`. Per-print `C5_PRINT_START` parameters win over the switches
for that print only. Defaults, from the shipped config:

| Switch | Default | What it controls |
| --- | --- | --- |
| `flow_calibration` | Ignored since 0.1.11 | Flow (pressure advance) calibration at print start. From 0.1.11 print start never runs it, whatever the switch or the file says; before that it was on by default |
| `purge` | On | Purge each prepared tool into the bucket at print start |
| `purge_line` | On | The purge line in front of the print, separate from the bucket purge |
| `purge_line_all_tools` | Off | Every used tool draws its own purge line |
| `bed_leveling` | On | A fresh adaptive mesh before each print; off loads the saved default mesh |
| `bed_soak` | Off | Wait at bed temperature during print start (2 minutes when on; skipped below 45 C); since 0.1.18 also when no fresh mesh is made |
| `clog_detection` | Off | Pause when a tool's filament motion sensor stops while filament is loaded |
| `lower_bed_on_end` | Off | Lower the bed to the bottom after the print |
| `park_carriage_on_end` | Off | Park the empty carriage after docking at print end (0.1.0 and later) |
| `purge_wipe` | Off | Wipe the nozzle on a pad after a purge (0.1.0 and later) |
| `dock_on_cancel` | On | Dock the attached tool when a print is cancelled; off leaves it on the carriage (0.1.18 and later) |
| `runout_delay` | Off | On a runout, print on the filament past the tool's sensor and wait for the refill with the tool docked (0.1.16 and later) |
| `gentle_toolchange` | Off | Softer tool changes, about a second longer each (0.2.0 and later) |
| `chamber_wait` | Off | On: `M191` blocks until the chamber reaches target, and since 0.1.18 print start also waits for the chamber before homing. Off: it sets the target and printing continues |
| `door_notify` | Off | Pop-up and beep when a door opens during a print, or a print starts with one open |
| `quiet_mode` | Off | Silences the buzzer |
| `chamber_heat_fan_full` | Off (Pro only) | Chamber heater fan at 90 percent while heating instead of slowing near target |
| `host_pressure_advance` | Off | The experimental host pressure advance test at print start |

Print Handy does not change these switches. They are recorded here
because they change what a print start does on the printer, in ways a
Print Handy operator will otherwise meet unexplained.

## Per-print start overrides

Print Handy never changes the switches themselves. Instead, six
`[printer]` settings override them for the prints Print Handy slices:
`opencreator_flow_calibration`, `opencreator_purge`,
`opencreator_purge_line`, `opencreator_purge_line_all_tools`,
`opencreator_bed_leveling` and `opencreator_host_pressure_advance`. Each
is `printer` (the default: send nothing, the switch decides), `on` or
`off`. A seventh, `opencreator_buildplate_check`, is `printer` (the
default) or `off`, which skips the firmware's build plate check.

`opencreator_flow_calibration` has no effect on OpenCreator 0.1.11 and
later: print start ignores `FLOW_CALIBRATION` there. Print Handy still
sends it when the setting is `on` or `off`, for printers on an older
version, and a newer one accepts the line without calibrating.

With every setting at its default, the sliced file is left exactly as
before and the firmware synthesizes its own start. As soon as one
override is set, Print Handy writes one explicit `C5_PRINT_START` line
as the file's first line. An explicit line opts the file out of
synthesis, and the firmware then fills in nothing for it, so the line
carries everything the dispatcher would have synthesized from that same
file, in the dispatcher's order (`TOOL`, `HOTEND`, `BED`,
`FIRST_LAYER_HEIGHT`, `MATERIAL0` to `MATERIAL3`, `USED_TOOLS`, the other
used tools' `HOTENDn`, every used tool's `PRINT_TEMPn`, `IDLEn`, and
`CHAMBER` when there is one),
followed by the overrides, for example `PURGE_LINE=0 BED_LEVELING=0`.
The line then passes the same start verification as any explicit line:
its `HOTEND`, `BED` and `TOOL` must match the job, and a Pro's chamber
target stays under the recorded ceiling. A file that already carries
its own `C5_PRINT_START` line, or has no hotend temperature the
dispatcher could find, is refused rather than given a second line.

The full-line rule follows upstream's own OpenCreator Send plugin, which
writes the same full line when an operator changes a per-print option,
and the fork's dispatcher (`creator5_start_command` in
`klippy/extras/virtual_sdcard.py`), read for behavior only; no code is
copied. Guidance from Cartrigger (OpenCreator) on #1490.

## Creator 5 vs Creator 5 Pro on OpenCreator

Same toolheads, same 256 mm cube. The base printer has no chamber
heater, no chamber fans and no aux fan; all of that is Pro-only, and
the slicer start form's P2/P3 fan lines are no-ops or graceful
messages on a base printer (its start form carries no chamber line at
all; see the start form section).

### Temperature ceilings (manufacturer ratings)

FlashForge's own specifications table for the Creator 5 Pro
(flashforge.com, read 2026-11-14) rates the heaters at:

| Heater | Ceiling | Models |
| --- | --- | --- |
| Extruder | 320 C | Both |
| Bed | 120 C | Both |
| Chamber | 65 C | Pro only |

Those ratings are the ceilings Print Handy records and enforces for
these models. One upstream warning travels with them: OpenCreator's
shipped Pro config sets the chamber heater `max_temp` to 80 C, 15 C
above the manufacturer rating, and the firmware clamps a job's chamber
target to that config value at print start. Print Handy's 65 C ceiling
is therefore the only thing holding a chamber target to the rated
maximum on this firmware; do not read the config's 80 C as headroom.
It is held in two places: the controls, macros and preheat refuse a
chamber target above it, and verification refuses a Pro file whose
start would run the chamber above it (the file's first `M141` or
`M191`, or the chamber value the firmware would take from the file's
settings block). The base Creator 5 has no chamber heater, so no
chamber ceiling applies to its files.

The 0.0.7.4 release loosened the chamber heater's heating check
(`max_error: 600`, `hysteresis: 15`). Releases 0.0.7.5 and 0.0.7.6
explicitly retain the same Kalico MCU firmware, so this audit found no
later release-note change to the chamber control contract. This is a
source/release-note comparison, not a hardware heating test. See
[the 0.0.7.6 audit](OPENCREATOR-0.0.7.6-AUDIT.md).

### Readiness, the active tool and the AFC lane map

Readiness and status ride on the `creator5_toolchanger` object
(source-verified against the fork): its status is exactly
`active_tool` (an integer 0 to 3 from the physical dock and grab pins,
or None), `sensor_error` (a string or None), `busy`,
`build_plate_detected`, `dock_positions` and `tool_measurements`. A
non-null `sensor_error` is a readiness problem naming the sensor
disagreement. `active_tool` None with no sensor error means every tool
is docked, the normal idle state, and is not a problem: print start
picks up the tool it needs. A `busy` toolchanger refuses the start
until it finishes. `build_plate_detected` is not read for readiness:
it is the result of the last plate check, so a stale value proves
nothing, and print start runs its own check after homing. Print
Handy's status reports the active tool from this object.

AFC is part of readiness as well: the `AFC` object must be reporting
with no error state, and no toolhead's `AFC_extruder` object may
report a mount sensor error.

Readiness also refuses the start, naming the cause, when:

- **A used tool has no filament.** Each tool the job uses is checked at
  the toolhead the printer's map sends it to, from that toolhead's
  `AFC_extruder` `tool_start_status`. The printer's own start checks
  only the first tool, so a second tool with no filament would
  otherwise stop the print on runout. Unknown presence is a refusal.
- **An interrupted print is held for power-loss recovery.** While
  `power_loss_recovery` reports `recovery_available`, the printer holds
  the bed hot for that print. Resume or discard it at the printer
  first. A sample with no `power_loss_recovery` object fails closed.
- **The Pro's chamber heater is not reporting.** The Pro's start line
  can carry a chamber target, so `heater_generic chamber_heater` must
  answer. The base model has no chamber heater and is never asked.

When a print is cancelled during print start, the cancel report names
the printer's reason from its console: a tool with no filament, no
build plate, or a cancel while preparing. The exact console text is
source-verified, not checked on a printer.

During a pause, the resume guard reads the filament sensor of the
toolhead that is printing (`extruderN_tool_start`, with
`extruder_tool_start` for tool 0), so an idle tool's empty sensor does
not block a resume.

The printer's AFC tool map is part of readiness too. Inside
`C5_PRINT_START`, the firmware sends each tool in the file to the lane
mapped to it, so the map, not the tool number, decides which toolhead
prints a tool. Print Handy follows the printer's map (decided on #1490,
2026-11-15). A printer whose map has been changed from the shipped one
is accepted, and Print Handy works out which toolhead each tool in the
file will really print on.

The map is read from the lanes the `AFC` object lists in `lanes`. Lane
names belong to the printer: a standalone install names them
`extruder0` to `extruder3`, and a printer with an ACE unit names them
`lane1` to `lane4` and has no `AFC_lane extruderN` object at all (live
capture, shared on #1490). Each listed lane is read under `AFC_lane
<name>` or `AFC_stepper <name>`, whichever answers. Its `map` is the
tool it prints and its `extruder` is the toolhead it feeds. The
`AFC_extruder` status carries no map and is not used for this.

A map is refused only when it cannot be resolved, and the message names
the cause:

- AFC does not list its lanes, or a listed lane is not reporting.
- A lane does not report its map, or which toolhead it feeds.
- A tool is mapped to more than one lane, or to none.
- Two tools land on the same toolhead.
- AFC's multiple tool mapping is on.

Print Handy never sends `SET_MAP` itself: on this firmware that command
swaps two lanes' maps instead of assigning one, and changing the map is
the operator's decision at the printer.

An ACE unit is not supported yet. When AFC reports one, readiness
refuses the start and says so by name, even if the lanes behind it
resolve.

Not hardware verified: the swapped-map and ACE cases are checked
against the firmware source and one live capture, not against a print.
The capture did not include the per-lane objects of an ACE printer.

### Runout and power-loss alerts (not hardware verified)

The listener reads Moonraker action-prompt responses, not echoed commands.
A complete runout prompt is mirrored with exactly its offered Load and continue
(`_OC_RUNOUT_LOAD_CONTINUE`) and loaded-tool switch choices
(`_OC_RUNOUT_SWITCH TO=n`). Missing, incomplete or unrecognized choices do not
create a guessed action. Discord, Telegram, Matrix and web chat use the same
alert action path.

Upstream [OpenCreator #19](https://github.com/FlashForge-C5-Modding-Group/OpenCreator/issues/19)
reports a different concern: during an AFC runout, the operator chose a
replacement tool manually, and the report says the docked tool remained at
250 C while the replacement was selected and heated to 250 C, although the
operator expected a lower-temperature handoff. The report's own log shows a
manual `C5_TOOL_SELECT T=2`; it does not establish an automatic Print Handy
selection or a temperature supplied by Print Handy. The report does not establish whether the Orca profile
temperature reached that manual selection. Print Handy does not
infer a replacement tool or its temperature from spool metadata, and the
OpenCreator alert buttons below refuse to send commands even after a click.
This report therefore exposes no matching Print Handy command-path defect.
Do not select a replacement tool or resume based on the alert alone; check the
printer's own control and temperature state. Any physical runout/dock-heating
behavior remains unverified by Print Handy.

On connection and when Klipper becomes ready, `power_loss_recovery` is queried.
When `recovery_available` is true, one alert per observed interruption names the
file, file-byte progress if valid, and the reported `holding_bed` state. Resume
corresponds to `RECOVER_PRINT`; Discard corresponds to
`CLEAR_POWER_LOSS_RECOVERY`. Neither command is sent automatically.

**All of these buttons currently refuse to send commands, even after a press.**
Runout switching and power-loss recovery are not hardware verified. Use the
printer's own controls after checking the printer. There is no enable setting
or bypass. This tranche adds the alert foundation, not authorization for live
recovery. Consequently, resumed-print record correlation is not claimed here:
no recovery action or new print number is created by these alerts. A hardware
pass and original-record correlation remain tracked by #1490 before enabling
commands. Dedupe lasts for this listener's lifetime; restarting it may repeat
an available recovery notice.

### Backup lanes (display only; not hardware verified)

Before start, Print Handy displays each selected tool's AFC lane (all four
when the selection does not name tools) and
`runout_lane`, and includes that summary in Job Details. Lane names come from
AFC's resolved tool map, never from an assumed `extruderN` name. Missing or
unreadable targets, a self-target, unconfirmed filament (`load` is false or
unknown), unknown material, and differing material families produce advisory
warnings. These warnings never become readiness blockers. Material metadata
alone is not evidence of filament presence. Print Handy never sends
`SET_RUNOUT` or `SET_MAP` from this surface.

### Firmware updates

The 0.0.7.6 release uses HelixScreen's MIPS build and moves an existing
stable updater entry to beta. Print Handy reads the installed
`helixscreen` component as reported by Moonraker and its offers; it does
not install or change HelixScreen's channel. This installer change is
therefore documented as a user-facing dependency/update detail, not a
change to the firmware contract. Install/update on hardware is not
verified here; the latest release 0.0.7.7 is outside this audit.

Print Handy reports OpenCreator's update state and never installs an
update (decided on #1490, 2026-11-15). `/print-firmware update` is
refused for every component on these two models, before anything is
read from the printer, with the reason and the manual path.

- **Why:** OpenCreator is alpha firmware on a Klipper fork, and one of
  its updates can flash the printer's boards.
- **How to update:** Software Update in Fluidd or Mainsail, while the
  printer is idle. Expect a Klipper restart afterwards.
- **What the report says:** `/print-firmware` lists every component the
  printer's Update Manager reports. The OpenCreator entry (`opencreator`,
  or `opencreator-updater` on the SBC edition) is shown as the git
  describe string Moonraker reports, verbatim, and how many commits
  behind it is. Since public beta 0.1.0 the `opencreator-fs` repository
  tags numbered releases (`0.1.x`, then `0.2.x`), but no capture yet shows how
  Moonraker renders a tagged checkout, so the report neither claims nor
  parses a release number. When Moonraker marks the checkout
  not valid, or does not say how far behind it is, the report says the
  state is unknown. It never says up to date on a guess.
- **The printer may update itself:** since 0.1.12 OpenCreator's own updater
  reads `updates.conf` on the printer. Its default, `mode: auto`, installs an
  update as soon as Fluidd or Mainsail has downloaded it, board firmware
  included, while the printer is idle. `manual` waits for `OC_UPDATE` at the
  printer. Print Handy neither reads nor changes that file, and never sends
  `OC_UPDATE`.
- **Release notices:** a new OpenCreator release is announced in chat
  through the firmware feed, with no Update button (see
  [FIRMWARE-UPDATE.md](FIRMWARE-UPDATE.md)).
- **Audited version:** the weekly firmware watch compares each OpenCreator
  release with the release these contracts were last checked against
  (0.2.0, in `docs/firmware-baselines.toml`; see
  [the audit record](OPENCREATOR-0.0.7.6-AUDIT.md)) and opens a maintainer issue
  when a newer one appears, so the contracts are re-checked release by
  release.

The report wording is checked against a live update status shared on
#1490. The SBC edition's entry name comes from the project's
documentation and is not checked against a capture.

### AFC lanes and filament records

Print Handy reads per-tool filament records from `lane_data` in either
publisher shape: generic AFC's `T<n>` keys, which include
`extruder_index`, and `creator5_filament_sync`'s `c5_tool<n>` keys. On
a remapped printer a `T<n>` record's `extruder_index` differs from its
key. The record is kept under its tool, with the toolhead beside it. A
`T<n>` record with no usable `extruder_index` is left out.

**Charging follows the map.** When Print Handy counts filament (the
printer's own Moonraker Spoolman link is off, see #1536), a print that
uses two or more tools is charged per toolhead. At launch Print Handy
reads the printer's AFC map and records which toolhead each file tool
prints on. When the print ends, each toolhead's spool is charged its
tool's grams from the file. If the map cannot be read at launch, no
per-toolhead charge is recorded and the launch says so. A one-tool
print keeps Moonraker's active spool. When the printer is the
accounting authority, Print Handy charges nothing.

Print Handy never sends AFC's `SET_SPOOL_ID`, `SET_MATERIAL` or
`SET_COLOR`. Spools are bound at the printer. In AFC's source
(`extras/AFC_spool.py`), `SET_SPOOL_ID` also moves Moonraker's active
spool, which is the printer's accounting under #1536; `SET_MATERIAL`
takes one word; and `SET_COLOR` takes a hex code and cannot clear a
color. Writing `lane_data` is not done either: live ownership is
unverified, and Cartrigger's capture is pending. Announcing a
mid-print remap is later work.

Guidance from Cartrigger (OpenCreator) on #1490.

### Hotend control: PID or MPC, read from the printer

Earlier OpenCreator releases enabled Kalico's MPC (model predictive
control) on all four hotends. Since 0.1.17 MPC is opt-in: the hotends stay
on PID until the owner uncomments the MPC blocks in `printer.mpc.cfg` and
runs `C5_MPC_CALIBRATE`, because Kalico refuses to heat an uncalibrated
MPC hotend. Print Handy assumes neither. It reads each heater's `control`
value from the printer's own config: an `mpc` hotend is shown as MPC with
no PID calibration offered, and a `pid` one is shown as PID. Either way
the tuning is guide only here: the firmware's `C5_PID_CALIBRATE` and
`C5_MPC_CALIBRATE` run at the printer. The bed stays on conventional
control.

## What is not supported yet

Scoped out of the first tranche (#1490 names the follow-up tranches):

- Per-print `C5_PRINT_START` choices (purge, purge line, bed leveling,
  flow calibration) as Print Handy job questions: a later tranche.
  (Tranche 2 delivered the synthesized-start modeling in verification,
  readiness and the active tool on the `creator5_toolchanger`
  contract, following the printer's AFC tool map, and the manufacturer
  ceilings recorded above.)
- Converging Print Handy's spool records with the firmware's own
  `lane_data` publishing. Tranche 3 delivered the reading half: the
  namespace can carry either of two publisher shapes (the generic AFC
  publisher's `T<n>` keys, or the `creator5_filament_sync` module's
  `c5_tool<n>` keys), and Print Handy now parses both, labels every
  record with the shape it came from, and reports a conflict instead
  of guessing when the two shapes disagree about a tool. Which
  publisher owns a given install's namespace is still unsettled (the
  upstream sources disagree three ways), so nothing converges from
  these records yet and Print Handy does not write that namespace for
  these models: a spool bind or unbind names that refusal as its
  lane_data outcome. A live capture of the namespace on a real
  install remains the gate for convergence.
- ACE Pro feeders and driving the VDS filament dryer, as Print Handy
  features. What the surfaces actually are (source-verified against
  the fork and the shipped config tree, 2026-11-15, following the
  upstream maintainer's pointers on the research issue): the VDS
  dryer's two chambers are standard Moonraker temperature sensors,
  `temperature_sensor dryer_a` and `temperature_sensor dryer_b`,
  registered by the `creator5_dryer` module itself (status:
  temperature, humidity, measured minimum and maximum) whenever the
  dryer config is included, which the installer does when a dryer
  answers during install. They read through the ordinary sensor path,
  no custom object needed; the dryer's own object and its
  `C5_DRYER_START` / `STOP` / `PAUSE` / `DEHUMIDIFY` / `STATUS`
  commands and material macros are the control surface Print Handy
  does not drive yet. The ACE Pro is not in any OpenCreator release:
  it lives only on the fork's `ace-pro` and `ace-upstream` branches.
  There its unit is an ordinary AFC unit whose lanes are ordinary AFC
  lanes (the standard spool macros register for them), and its dryer
  presents per unit as a heater object `ace_dryer_<unit>`, a humidity
  object `ace_humidity_<unit>` and a `temperature_fan <unit>`, with
  `AFC_ACE_*` commands; the `ace-upstream` branch additionally carries
  an optional `temperature_ace` sensor type. So when ACE ships, it
  rides the existing AFC and sensor paths rather than a new surface;
  Print Handy adds no ACE code until it is in a release.
- Runtime `/print-macros run` is disabled for OpenCreator models. The
  macro names in the descriptive registry are backed by source
  configuration only; no live hardware validation exists. Macro
  listing is read-only, and source presence is never permission to
  dispatch a command.
- Firmware update, calibration, first-setup, load/unload, tool-change,
  dryer, ACE, or other motion/heat commands are intentionally absent
  from the OpenCreator registry. G-code upload of 3MF and the upstream
  Send plugin are also out of scope.
- Installing OpenCreator updates. Print Handy reports them and never
  applies them (see Firmware updates below).
- The OpenCreator Send OrcaSlicer plugin: Print Handy's slice guard
  protects `slicing_pipeline_plugin` by design, so a downloaded project
  cannot inject it, and Print Handy does not adopt it. It remains
  upstream's reference implementation for print-start configuration
  (see the start form section).
- The Legacy edition (see Editions above).

## Credits

Thanks to [Cartrigger](https://github.com/Cartrigger) of the FlashForge C5 Modding Group, who develops OpenCreator. On #1490 he explained how VDS and ACE appear to Moonraker (dedicated temperature sensors with macros; ACE behaves like current AFC systems), pointed us to the [opencreator-send](https://github.com/FlashForge-C5-Modding-Group/opencreator-send) plugin as the print-start reference behind this page's start contract, and offered help with anything else Print Handy needs. Print Handy reads that plugin for behavior only and copies none of its code.

## Choosing between the Creator firmwares

Same printer, two firmwares, two model keys. If the printer runs ZMod,
use `flashforge.creator5` or `flashforge.creator5_pro` and see
[ZMod printers](ZMOD.md). If it runs OpenCreator, use the keys in the
table at the top of this page. The firmware mismatch warning above
exists for the day the wrong one is picked.
