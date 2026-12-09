## Audit boundary and version evidence

OpenCreator 0.0.7.5 and 0.0.7.6 were reviewed against 0.0.7.4. Their release notes report no MCU change: all three carry Kalico `7ce49713`. Version 0.0.7.5 changes the tunneled host runtime (hard-float Python, network time at boot, and Python 3.8 fallbacks); 0.0.7.6 changes the HelixScreen MIPS package and moves an existing stable updater entry to beta. Neither release note claims changes to Moonraker objects, AFC/ACE, tool routing, print-start synthesis, or nozzle temperature behavior.

The firmware baseline can therefore advance to 0.0.7.6 for those release notes, but not beyond it based on this audit. Upstream 0.0.7.7 was published 2026-11-25 and is outside this audit. It claims a Full Rollback fix; the audit does not claim rollback behavior or the latest release is verified. Re-audit before the baseline advances again.

ACE/AFC and edition distinctions: the existing contracts are unchanged. ACE Pro is not in these 0.0.7.x release notes (the existing page lists ACE Pro multiplexing as Planned upstream); AFC lanes remain the relevant released tool map. CFW uses the printer host as the Moonraker endpoint, while SBC edition uses the SBC endpoint and distinct updater component. The 0.0.7.5 release notes list no network-target change. HelixScreen is an add-on package, not a separate printer firmware contract.

## Upstream OpenCreator #19

The report describes an OpenCreator AFC runout, followed by the operator manually selecting a replacement tool. Its log names `C5_TOOL_SELECT T=2`; the author reports dock heating at 250 C and expected a lower-temperature staged handoff. It does not show a Print Handy-issued command or establish that Orca's 235 C profile target was passed through the manual UI action. Print Handy does not infer or command replacement-tool selection or target temperature from Spoolman metadata. Its OpenCreator runout buttons are intentionally non-dispatching until hardware validation. No Print Handy defect is established by this report. Avoid turning the anecdote into a universal claim about firmware behavior.

## Hardware-unverified

No physical OpenCreator printer was actuated or tested. The following remain unverified: actual CFW and SBC installs/updates, HelixScreen MIPS beta install/update, AFC/ACE runout failover and dock temperatures, and Print Handy runout alert presentation during an actual print. The upstream #19 behavior was read from its public issue report and logs, not independently reproduced.


## OpenCreator 0.1.0 public beta addendum

OpenCreator 0.1.0 (published 2026-12-01, tag commit `45723831d5b2225e41a9160ad682da682c18f031`, #1983; the commit was first recorded here truncated and corrected in the 0.1.9 audit) was reviewed against Print Handy's OpenCreator contracts: the VFA rewrite removes `VFA_COMPENSATION` (Print Handy does not invoke it), adds `C5_PARK_CARRIAGE`, bucket purging / optional `C5_PURGE_WIPE`, purge-bucket pause/resume, `ace/ace-pro.cfg` / `ace/ace-2-pro.cfg` support, and power-loss recovery metadata retention. Print Handy's `C5_PRINT_START`, `C5_PRINT_STOP`, Moonraker status contracts, and fail-closed AFC/ACE behavior remain unchanged; physical 0.1.0 hardware behavior remains unverified.

## OpenCreator 0.1.1 through 0.1.9 addendum

Audited for #2071 on 2026-12-09. The OpenCreator repository published no
separate GitHub releases for 0.1.1 to 0.1.8: its release list goes 0.1.0
(titled "Public Beta 0.1.0 - 0.1.8", tag commit `45723831d5`) then 0.1.9
(titled "Public Beta 0.1.9 - 0.1.12", tag commit `67c29e7e03`, published
2026-12-05). The `OpenCreator` repository is the documentation site; its
0.1.0...0.1.9 compare (22 commits) changes only `docs/`, `mkdocs.yml` and
`overrides/`. The numbered versions are tags on `opencreator-fs` (the
shipped config, macros, updater and MCU images), and the host code is the
`something` branch of the `kalico` fork. Evidence read: both release notes,
the `opencreator-fs` 0.1.0...0.1.9 compare (29 commits, 42 files) and the
`kalico` compare from the 0.1.0 merge `69c010647` to `a55a2a146`, the MCU
firmware 0.1.9 ships (15 commits, 15 files).

| fs tag | Change | Print Handy contract |
| --- | --- | --- |
| 0.1.1 | Mainboard MCU firmware at 460800 baud (Kalico `d949eb53f`) | None: MCU serial is internal |
| 0.1.2 | `printer.base.cfg` `[mcu] baud: 460800`; oc-mcu-flash flashes the mainboard when klippy is down | None |
| 0.1.3 | VFA + Graphs back: `VFA_MOTORS GRAPH=1`, `VFA_MOTORS_GRAPH`, `VFA_GRAPH_MENU`, `oc_vfa_graph`; Fluidd macro categories; updater `--urgent` and one `SAVE_CONFIG` block; tunneled socat bridge update | None: additive macros; Print Handy invokes no VFA macro |
| 0.1.4 | Resume heats hotends two at a time (power supply limit) | None: resume is firmware-owned; Print Handy's resume guard reads only the printing tool's sensor |
| 0.1.5, 0.1.6 | Fluidd hides the removed VFA macros, lists `VFA_MOTORS`/`VFA_MOTORS_GRAPH` under Calibrations | None |
| 0.1.7 | Only the screen `install.json` names starts; eMMC clock, fixnan kernel pick, MCU flashes queued for power-on on stock kernels, mDNS service; no-tower purge uses the tool's current target (#34) | None |
| 0.1.8 | `purge_x` 276.5 to 276; offset calibration heats tool 120 C and bed 50 C first; `adc_current_value` renamed `_adc_current_value`; emmc-expand plugin; **Moonraker `trusted_clients` narrowed from `0.0.0.0/0` to private, link-local and loopback ranges (#31)** | Auth only, see below |
| 0.1.9 | MCU firmware `a55a2a146` (198 Hz X/Y tone fix, all four boards); `extruder_servo_value` and `motor_value` renamed with a leading underscore; update check daily instead of weekly; installer no longer stops on `git: not found` | None |

Checked against Print Handy's dependencies:

- **Print start synthesis (`C5_PRINT_START`).** `klippy/extras/virtual_sdcard.py`
  is not in the kalico compare, and no `C5_PRINT_START`/`C5_PRINT_STOP`
  macro or Misc switch changed in `opencreator-fs`. The synthesized line,
  explicit-line opt-out and the six override parameters are unchanged.
- **`creator5_toolchanger` status.** The `get_status` body is identical at
  `69c010647` and `a55a2a146`; `active_tool`, `sensor_error`, `busy`,
  `build_plate_detected`, `dock_positions` and `tool_measurements` keep
  their shapes. (The purge spot and purge wipe fields 0.1.0 added are
  additive and not read by Print Handy.) The changes are internal: offset
  calibration heats at most two hotends, `purge_x` default 276, and
  registered commands are unchanged.
- **`power_loss_recovery`.** `get_status` is identical
  (`recovery_available`, `holding_bed`, plus file fields when available);
  the changes are no snapshot mid-toolchange, following the bed, routing
  past the docks and heating two hotends at a time on recovery.
- **VFA.** Only `mclib_ripple` and calibration macros changed. Print Handy
  sends no VFA command.
- **Toolchanging, purging, ACE/AFC.** No AFC file, `AFC_extruder` or lane
  object change in either compare; the AFC 1.3.0 vendoring note is in
  0.1.12, past this baseline. Purge changes (`purge_x`, no-tower purge
  temperature) are firmware-owned motion.
- **Moonraker objects, components and endpoints.** No change to the
  `opencreator`/`opencreator-updater` update components or machine
  provider. Three `temperature_sensor` objects became hidden
  (`_adc_current_value`, `_extruder_servo_value`, `_motor_value`); Print
  Handy reads none of them.
- **Moonraker authorization (0.1.8).** The shipped config now trusts only
  `10.0.0.0/8`, `127.0.0.0/8`, `169.254.0.0/16`, `172.16.0.0/12`,
  `192.168.0.0/16`, `FE80::/10` and `::1/128`, with `enable_api_key: false`
  unchanged. A Print Handy host on the LAN is unaffected; one reaching the
  printer through Tailscale or another CGNAT range gets 401, which Print
  Handy already reports as an authentication failure naming
  `MOONRAKER_API_KEY`. No code change; docs/OPENCREATOR.md now states the
  ranges and the printer-side fixes. Whether the updater rewrites an
  existing install's `moonraker.conf` was not checked on a printer.
- **Firmware report wording.** Since 0.1.0 `opencreator-fs` tags numbered
  releases, so the `/print-firmware` line "OpenCreator publishes no version
  number" was no longer true. The line now states only the describe string
  Moonraker reports and the commit count, verbatim, with a test
  (`tests/test_opencreator_firmware.py`).

Past this baseline, for the next audit: 0.1.10 to 0.1.12 trust the
printer's own /24 when it is not private, add `updates.conf` with
automatic updates as the default and `OC_UPDATE`, and (0.1.11) comment out
the `C5_MISC_FLOW_CALIBRATION_ON/OFF` macros and drop flow calibration from
first setup ("Kalico keeps the switch"). Print Handy's
`opencreator_flow_calibration` override passes `FLOW_CALIBRATION=` on the
explicit start line and must be re-checked against that when the baseline
moves past 0.1.9.

Hardware-unverified: no OpenCreator printer was updated or actuated for
this audit. The 460800-baud MCU link, the `a55a2a146` firmware, resume
heating order, and 401 behavior from a non-private client were read from
source and config, not observed.
