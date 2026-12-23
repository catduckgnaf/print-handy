# Firmware updates

Print Handy can check a printer's firmware state and, for the one family
where a safe programmatic path exists, apply one component update at a
time behind a confirmation. Everything else is reporting or guided manual
steps. This page is the per-family matrix: what `/print-firmware` does for
each supported printer family, and why. It matches the code in
`print_handy/firmware_update.py`; if the two ever disagree, the code's
tests are wrong or this page is stale; both are bugs.

Nothing here is live-hardware verified unless a row says so. The ZMod /
AD5X behavior rests on ZMod's and Moonraker's documentation and on
mocked Moonraker responses in `tests/test_firmware_update.py`.

## The commands

- `/print-firmware`: the report. On a Moonraker printer it reads
  Moonraker's Update Manager state (a user-invoked check refreshes first;
  Print Handy never refreshes in the background) and lists each
  component's current version and the available update, if any. On any
  other printer it answers with that family's guidance below.
- `/print-firmware update <component>`: apply exactly one component
  update, ZMod and vanilla Klipper printers, plus Forge-X when `[firmware]
  forgex_apply` is on (see the eligibility rule). The component name is resolved against the live status just
  read, a typed name is never sent on trust, and the confirmation
  shows `component: current -> available`. There is nothing to confirm
  when no update is available. The name can be typed in words, and the
  common names resolve to whatever the printer calls the component (see
  [Component names](#component-names)).
- `/print-firmware channel <component> <stable|beta|dev>`: switch one
  component's Moonraker update channel, the `channel:` line of its
  `[update_manager]` section in the printer's own Moonraker config.
  Owner-confirmed, backup first, verified after a Moonraker restart;
  see [Switching a component's update channel](#switching-a-components-update-channel).
- `/print-firmware guide zmod` / `/print-firmware guide stock`; the
  guided manual flows for the ZMod base and the stock Flashforge
  firmware under it (AD5X family). Print Handy performs none of those
  steps; the guide ends by asking you to run `/print-firmware` so the
  resulting versions are verified. `guide zmod` follows ZMod's
  "Updating the Mod": check for updates in Fluidd or Mainsail first.
  A routine update needs no USB drive and runs from the Software
  Update section (errors on the first check are normal; check again,
  then restore and update each module one at a time). A component
  with a real available version can also go through
  `/print-firmware update`; a component reported as `?` only through
  Software Update. Only when ZMod shows "Update Z-Mod via USB" does
  the guide send you to USB: the `ZFLASH` macro (it downloads the
  release to the USB drive, so the drive must be in, and in before
  power on without the native screen) or a manual install. It then
  checks the OS and ZMod version pairing (System, Distribution) and
  closes with `UPDATE_MCU FORCE=new` (`FORCE=13` on ZMod 1.7.6 or
  older) only if the report shows the MCU out of step on an AD5X, AD5M
  or AD5M Pro. It names no `ZFLASH2` / `ZFLASH3`
  macros: ZMod's sources at 1.7.6 name only `ZFLASH`.

There is no automatic applying and no background updater. Availability
may be reported (see the update alerts below); only a person confirms an
update.

When Moonraker reports `?` for a component's latest version (a live
AD5X on ZMod 1.7.5-2 does this for every git component), that row says
"latest version not reported" and the report says Print Handy cannot
tell whether an update exists. It never says "up to date" for such a
component, and `/print-firmware update` refuses it rather than guess.

Moonraker's GitHub checks are unauthenticated, 60 requests an hour across
every repo on the printer. When that budget is spent, latest versions read
`?` until it resets, and the report says so with the reset time. Empty
placeholder entries (ZMod's Moonraker lists `moonraker` and `klipper` as
empty beside its real `moon` and `klippy`) are not components and are not
listed. A component Moonraker marks invalid (`is_valid: false`, for
example a modified repo) is reported with Moonraker's reason and is never
offered or requested, because Moonraker refuses to update it. On ZMod the
usual cause is an edited `moonraker.conf`: an installer such as
HelixScreen's appends its own section to ZMod's file, which ZMod says
must not be edited. Moonraker write-protects every file inside a repo its
update manager manages, so this cannot be fixed from Fluidd's editor or from
Print Handy; it takes a shell on the printer (SSH). Copy the added section
into `mod_data/user.moonraker.conf`, run `git checkout -- moonraker.conf` in
the Z-Mod repo (the `path` of Moonraker's `[update_manager Z-Mod]`,
`/usr/data/zmod/zmod` on the AD5X), and restart Moonraker
([#1295](https://github.com/catduckgnaf/print-handy/issues/1295)).

## Component names

`/print-firmware update` takes one component, and these names all mean
the same one. Case, spaces and hyphens do not matter, so `helix screen`,
`Helix-Screen` and `helixscreen` are one name.

| You type | It updates | Notes |
|---|---|---|
| `zmod`, `z-mod` | ZMod's `Z-Mod` component | |
| `helix`, `helix screen`, `helixscreen` | `helixscreen` | |
| `guppy`, `guppy screen`, `guppyscreen` | `guppyscreen` where the printer lists one | On ZMod, see below |
| `klipper`, `klippy` | `klipper`, or `klippy` on ZMod | Refused on ZMod: bundled, updates with ZMod |
| `moonraker`, `moon` | `moonraker`, or `moon` on ZMod | Refused on ZMod: bundled, updates with ZMod |

The table lives in one place (`COMPONENT_ALIASES` in
`print_handy/firmware_update.py`). A name is only ever matched against the
components the printer just reported: an alias never makes up a component,
and the upgrade request names the printer's own component.

**GuppyScreen on ZMod.** ZMod bundles GuppyScreen (its own start script and
binary, configured from ZMod's data folder); it is not a Moonraker Update
Manager component. On a ZMod printer, `/print-firmware update guppy` says in
one line that GuppyScreen ships inside ZMod and updates with ZMod, and points
at `/print-firmware update zmod`. A printer whose Moonraker does list a
`guppyscreen` component updates it like any other.

**In plain words.** Chat suggests the command when you write it out (only a
suggestion: nothing runs until you accept it, and then the command asks its
own confirmation). "update helix", "update helix screen", "update guppy",
"update zmod" or "upgrade moonraker" suggest `/print-firmware update
<component>`; "check for guppy updates", "is there a helix update" or "helix
update" suggest the read-only `/print-firmware` report. "switch helixscreen
to beta", "change the helixscreen channel to beta" or "put helixscreen on
stable" suggest `/print-firmware channel <component> <channel>`.

## Switching a component's update channel

Moonraker decides which releases a component is offered from the
`channel:` line of its own `[update_manager <name>]` section: `stable`
takes tagged stable releases, `beta` also takes prereleases (beta and RC
tags), and a `git_repo` component may also take `dev` (the latest
commits). The other component types Moonraker documents (`web`, `zip`,
`executable`, `python`) take `stable` or `beta`. Subscribing to
prereleases in Print Handy only governs what Print Handy reports and
alerts on; when a component's own channel still says `stable`,
Moonraker never offers the prerelease, so there is no update to apply.
`/print-firmware channel <component> <stable|beta|dev>` closes that
gap, on the same printers the update path runs on (ZMod and vanilla
Klipper, plus Forge-X when `[firmware] forgex_apply` is on):

- The component is resolved against the live update status, the
  channel value is checked against what Moonraker accepts for that
  component's type, and the switch refuses while a print is running,
  at the confirmation and again just before the write.
- The section is read from the config file Moonraker itself reports
  for it (the file list in `/server/config`). When the section sits in
  the `moonraker.conf` that ZMod owns, the switch refuses and points
  at `mod_data/user.moonraker.conf`, the file ZMod reserves for your
  own sections.
- The confirmation shows the exact one-line change. Only the
  `channel:` line of the named section changes. A section with no
  `channel:` line is refused rather than edited: adding a line is a
  bigger change than the one that was confirmed.
- Before the write, a backup copy of the file is saved beside it as
  `<file>.print-handy.bak`, through Moonraker's file API. The write, a
  Moonraker restart, and a verification read of
  `/machine/update/status` follow. If the write fails or the new
  channel does not show after the restart, the backup is restored,
  Moonraker is restarted again, and the outcome says so.
- The Web UI Firmware page offers the same switch (the Switch channel
  action under a checked printer's installed versions), behind Web UI
  printer controls and the same confirmation text.
- Switching back to `stable` follows the same path. Moving a component
  to `stable` does not downgrade it: it keeps the version it has until
  a stable release passes it. A channel switch installs nothing by
  itself; it only changes what Moonraker offers from then on.

This flow is not verified on hardware yet. It is covered by offline
tests against recorded Moonraker shapes, and it stays described that
way until it has been run on a real printer (an AD5X on ZMod).

## ZMod update alerts in chat

On by default (`[firmware] update_alerts`, see [Settings](SETTINGS.md)).
For eligible printers, Print Handy checks on the configured interval
(`[firmware] update_check_hours`) and posts one digest per printer when
updates are available, on whichever platform the bot runs (Discord,
Telegram or Matrix).

> **Updates for Garage AD5X (ZMod):** 1 firmware update
> • ZMod: 1.7.5-2 → 1.7.6-17

- One digest per printer gives counts for plugins, firmware and software
  and identifies ZMod when detected. Every applicable update has its own
  **Update <component>** choice, each opening its confirmation. If a digest
  exceeds the platform's button limit, the remaining components are available
  through `/print-firmware update <component>`. On platforms with buttons,
  **Defer updates** snoozes reminders on that surface for seven days. Still
  available updates can then reappear. Deferring does not skip a version or
  install anything. Each update uses the same confirmation, idle checks and
  verification; there is no batch installation.
- **In the Web UI** the same alert appears on the chat page (`/chat`),
  with the same controls
  and the same confirmation, answered from the page. The alert belongs to no one
  browser session, so every session sees it and either can answer it, like
  the restart notice. The Web UI starts its chat service with the server
  when it has alerts to deliver (web chat on, alerts on, a ZMod printer on
  the roster), so an alert does not wait for someone to open the page. It
  runs in the Web UI process, so it announces each release once on its own
  (`firmware_update_alerts.webui.json`) and does not suppress, or get
  suppressed by, the bot's alert; **Defer updates** on either one snoozes
  that surface's reminders for seven days, and the other surface keeps its
  own schedule. With `[webui] chat_enabled = false` the
  Web UI posts no alerts.
- One alert per ZMod release, remembered in the printer's state folder
  (`firmware_update_alerts.json`), so a restart does not repeat it. Builds
  inside a release (the `-N` in `1.7.6-17`) do not alert on their own; the
  button applies whatever Moonraker offers when you press it, and the
  confirmation names it exactly. A release first announced without a
  button is announced once more if it later becomes installable from chat.
- Never while printing: a printing, paused or unreadable printer is asked
  again 30 minutes later. Checks are jittered, read-only (GET requests,
  never a Moonraker refresh), and fail soft: a failed check is logged once
  and sends no alert.
- Prereleases follow your subscription (`[firmware] update_channel`,
  default `stable`): a Moonraker component whose remote version is a
  prerelease on a track you subscribe to (`rc`, `beta` or `alpha`) is
  alerted like a final release, labeled with its track (for example
  `1.1.0-rc.2 (rc prerelease)`), and its Update button runs the same
  confirmed path. A prerelease on a track you do not subscribe to is not
  alerted. Feed lines you get notices for surface their newest
  prerelease the same way; see
  [the firmware feed](FIRMWARE-FEED.md#prerelease-subscriptions) for the
  tracks and for which firmware actually publishes prereleases.

Where the versions come from: Moonraker first. ZMod's Moonraker lists a
`Z-Mod` component (git repo `ghzserg/z_ad5x`, on the branch of your ZMod
base, for example `1.7`) with its installed and remote version; that is the
update Fluidd's Software Update installs and the one the button applies.
The newest final ZMod release, read from the
[firmware feed](FIRMWARE-FEED.md) first and from ZMod's GitHub releases
(`ghzserg/zmod`, read without a token, 10 second timeout, at most once an
hour for the whole install) only when the feed cannot be read, fills two
gaps: Moonraker showing `?` as the latest version (usually the printer's
own unauthenticated GitHub limit of 60 requests an hour), and a release on a
new ZMod base, which Moonraker's branch-pinned remote never shows.

When the alert has no button, it says why in one line and how instead:

| Case | How it is detected | The alert says |
|---|---|---|
| Moonraker marks the Z-Mod install not valid | `is_valid: false` (or `corrupt`) on the component, for example a checkout another installer changed; Moonraker refuses to update it | `/print-firmware` shows what changed and how to fix it (above) |
| The printer does not report the update | Moonraker's remote is `?`, the GitHub release is newer | Update from Fluidd or Mainsail: Settings, Software Update |
| The release needs USB | Its first two numbers differ from the ZMod base you installed from USB | Insert a USB drive and run `ZFLASH` (`/print-firmware guide zmod`) |
| The base and component do not pair | The OS and `zmod` versions differ in their first two numbers | The base updates from USB first: `ZFLASH` |

The USB rule is also an apply gate, not only alert text: `/print-firmware update zmod`, typed or pressed from any alert, refuses a target on a new base and sends nothing.

The USB rule is ZMod's own: its `zversion.sh` prints "Update Z-Mod from
USB" when the first two numbers of the network-updated version
(`/usr/data/zmod/zmod/version.txt`) differ from the USB-installed one
(`/root/printer_data/version.txt`). Print Handy cannot read those files, but
it reads the same two facts through Moonraker: ZMod's `start.sh` writes the
OS name as `zmod <USB version> -> <current version>`, which
`/machine/system_info` reports, and the release names the target.

The ZMod alert above is for ZMod printers: the AD5X, AD5M, AD5M Pro,
Creator 5 and Creator 5 Pro under ZMod (`flashforge.*`). It covers the
ZMod component and also the HelixScreen component when the printer's
Moonraker lists it; HelixScreen updates use the same Update button and
confirmed path. Every other component an eligible printer's Moonraker
reports, and every other eligible printer, is covered by the component
alerts in the next section. Every other firmware Print Handy follows
gets a plain release notice instead (the section after that): vendor
Klipper forks (Elegoo Neptune 4, Creality, QIDI, Anycubic, Snapmaker)
are never apply-eligible, and Bambu Lab, PrusaLink, OctoPrint, SDCP and
stock Flashforge have no update-availability state Print Handy can
read (the matrix below).

## Component update alerts on eligible printers

The same alert, for the rest of what Moonraker's Update Manager
reports (#1280 section I). The printers covered are the ones Print
Handy may apply updates on: ZMod (above), generic Klipper
(`klipper.generic`), the Sovol Klipper family (`sovol.*` over
Moonraker), and Forge-X when `[firmware] forgex_apply` is on. Print
Handy checks them on the same schedule and posts one grouped alert per
printer for eligible components with a real available version, rather than
a separate alert for each component. These can include Klipper, Moonraker,
Fluidd, Mainsail, GuppyScreen where the printer lists one, and any other
component the printer's own `moonraker.conf` names. On ZMod, Klipper,
Moonraker, Fluidd and Mainsail are bundled and are not offered or
installable separately through Print Handy. HelixScreen and separately
installed plugins remain eligible. Stock Flashforge firmware is not
applied by Print Handy. On ZMod, Forge-X, OpenCreator, or Reforge, do not
apply it manually without confirming that the installed custom firmware
supports the exact printer model and target stock version. The same
principle applies to bundled components: Forge-X only offers its own
component. OpenCreator and Reforge remain manual, not installable from
Print Handy. A stock firmware release listing by itself is not evidence
of compatibility. `[firmware] hide_bundled_updates` defaults to `true`
for all printer families. Set it to `false` to show bundled versions in
reports without enabling separate installs. Standalone components are
not assumed to be bundled just because another family bundles them.

> **Klipper update available for Shop Klipper:** v0.12.0 -> v0.13.0.
> Press **Update** to install it. Print Handy asks once more, checks
> the printer is idle and verifies the result.

- **Update** runs exactly `/print-firmware update <component>` for
  that one component: the same confirmation, both idle checks, one
  upgrade request, verified by re-reading. Deferral snoozes the printer's
  digest for seven days and then resurfaces pending updates. Nothing is
  applied without both presses, and nothing ever applies on its own.
- **One alert per version**, remembered in the same state file as the
  ZMod alerts, so a restart does not repeat it. A component's builds
  inside one release do not alert on their own; the button applies
  whatever Moonraker offers when pressed, named exactly in the
  confirmation.
- **Only a real available version alerts.** A component whose latest
  version Moonraker reports as `?`, whose remote is not a version, or
  whose remote is not newer than the installed one (a prerelease of
  the installed release included) gets no alert. The `system`
  component never alerts: it reports a count of system packages, not
  a version, so there is no version to alert once per version (the
  `/print-firmware` report still shows its packages).
- **No button when Moonraker will not apply it.** A component
  Moonraker marks invalid is announced without a button, with the
  reason and the Fluidd/Mainsail route; so is a component on a ZMod
  printer whose base and component versions do not pair.
- **Forge-X is narrower:** only the `forge-x` component itself, only
  when `[firmware] forgex_apply` is on, and only within the installed
  version line: a new line is a USB re-flash and gets no alert
  button. OpenCreator components never alert with a button (report
  only, #1490); an OpenCreator printer is not apply-eligible.
- **Same switch, same rules** as the ZMod alerts: `[firmware]
  update_alerts` turns every alert off, checks are read-only and fail
  soft, and a printing, paused or unreadable printer is asked again
  later.

## Release notices for every other firmware

Print Handy follows the releases of the firmware its printers run through
the [firmware feed](FIRMWARE-FEED.md): one public file, rebuilt by GitHub
Actions once a day, with the newest release of each firmware and the
printer models it belongs to. For each printer on the roster whose model
the feed covers, and whose firmware line is listed in `[firmware]
notice_firmwares` (default `zmod`, `opencreator`, `forge-x`, `paxx12`), Print Handy
posts one notice in that printer's chat when a newer release appears.
Other lines appear on the Web UI Firmware page only:

> **New OpenCreator release for Shop Creator:** 0.0.7.4.
> OpenCreator updates itself from its own updater, or from Fluidd or
> Mainsail; an update can flash the printer's boards, so never start one
> during a print. Print Handy reports OpenCreator updates and does not
> apply them.
> Release notes: the release's page on GitHub

- **No button, and no claim about your printer.** The notice says a release
  was published and how that firmware is updated. It does not say the
  printer is out of date: for these firmware lines Print Handy has no
  trustworthy installed version to compare. `/print-firmware` shows what
  the printer itself reports. The Snapmaker U1's Extended Firmware
  (`paxx12`) is the exception: Print Handy reads the version the U1
  reports and posts a notice only for a newer release, with the
  project's own install steps and no button (see
  [the firmware feed](FIRMWARE-FEED.md)).
- **Which firmware the feed follows.** Forge-X (AD5M, AD5M Pro), OpenCreator (Creator 5,
  Creator 5 Pro), Klipper and Moonraker (generic Klipper, Sovol SV06),
  OctoPrint and Marlin, Prusa Buddy per printer line, QIDI per model, the
  Snapmaker U1's Extended Firmware (paxx12), and stock Flashforge per model (AD5X, AD5M, AD5M Pro, Creator 5 and
  Creator 5 Pro, read from a GitHub mirror of Flashforge's update server).
  The list is `docs/firmware-feed.toml`. Firmware published only through
  a vendor's cloud or download page (Bambu Lab, Creality
  and Anycubic stock firmware, Elegoo) has no release feed to follow and
  gets no notice. Only lines in `notice_firmwares` are announced in chat.
- **One notice per release**, remembered in the printer's state folder so a
  restart does not repeat it. The first time a firmware line is seen its
  current release is recorded without a notice. A ZMod printer gets the
  ZMod alert above, not a second notice for ZMod.
- **Same switch, same interval** as the ZMod alerts (`[firmware]
  update_alerts`, `update_check_hours`). The check reads the feed and
  nothing from the printer (a U1 with a `paxx12` notice line answers one
  read of its reported version), and fails soft: an unreachable feed sends
  nothing and is read again later.
- **In the Web UI**, the Firmware page (`/firmware`) shows the same
  releases per printer at any time, with the audited version beside each.

## What "update ZMod from Print Handy" covers and does not cover

For a ZMod printer, in one place (verified end to end in
[#1270](https://github.com/catduckgnaf/print-handy/issues/1270)
against ZMod's own update instructions and the 1.7.6 release):

- **Covered, in Print Handy:** reporting the state the printer
  exposes (every Update Manager component, the OS ↔ `zmod` pairing,
  host and MCU Klipper versions in step), and applying one Moonraker component
  update at a time behind a confirmation, guarded as below.
- **Not covered: a ZMod update itself.** ZMod updates from the
  Software Update section in Fluidd or Mainsail, with no USB drive,
  unless ZMod shows "Update Z-Mod via USB". That message marks a
  firmware-level update, which must go through USB (the `ZFLASH`
  macro or a manual USB install) even if you updated recently.
  Print Handy guides both routes (`/print-firmware guide zmod`) and
  performs none of either.
  The component apply path moves components **within** the installed
  base; it does not take a printer across a release step, and the
  pairing refusal exists because ZMod component updates fail when
  the base and the `zmod` component do not pair.
- **Not covered: the stock firmware underneath.** 1.7.6's "AD5X:
  support for firmware 3.1.8" is compatibility (ZMod 1.7.6 runs on
  stock 3.1.8), not a requirement: the pairing rule pairs the ZMod
  OS with the `zmod` component, not with the stock firmware.
  Updating the stock firmware stays a guided manual step
  (`/print-firmware guide stock`).
- **The `?` catch, in practice.** On the one live install shape
  documented here (an AD5X on ZMod 1.7.5-2), Moonraker reports `?`
  as the latest version for every **git** component (`zmod`,
  `klipper`, `moonraker`) because it cannot read those checkouts.
  For those components the apply path is unreachable in practice:
  Print Handy refuses them with the "latest version not reported"
  reason rather than guess. The path does work for a non-bundled
  component that reports a real available version (HelixScreen or a
  separately installed plugin; Fluidd, Mainsail, Klipper and Moonraker
  are bundled on ZMod and refused) and on any install
  whose Moonraker can read its checkouts. Whether a given install
  reports real versions is something only that install can show;
  the report states what it read either way.

## Safety rules (stage 2 apply)

- **Eligibility is a property of the printer profile**, from
  the printer registry (`print_handy/data/printers-registry/<vendor>.toml`): `firmware_family` is `zmod` or vanilla
  `klipper`, the connection is Moonraker, and the vendor is not a fork
  vendor. Fork vendors (Elegoo, Creality, QIDI, Anycubic, Snapmaker) are refused
  by vendor, even though their printers speak Moonraker. A future model
  from a fork vendor is refused by the same rule until per-vendor
  evidence clears that vendor.
- **Idle only.** The printer's `print_stats` state is checked before
  the confirmation and again immediately before the upgrade POST.
  Printing, paused, an unrecognised state, or an unreadable state at
  either check refuses the update (fail closed). Moonraker itself also
  refuses update calls while printing; Print Handy refuses earlier and
  in plain language.
- **One component at a time**: ZMod's own guidance, and the only shape
  the confirmation offers.
- **Verified, never assumed.** After the POST, Print Handy re-reads the
  update status (with a short bounded wait for a printer that may be
  restarting) and reports exactly one of: updated to the new version;
  still showing the update as available (treat as failed); or the
  printer did not come back (unverified). A successful POST alone never
  counts as success. When an update does fail, ZMod's own recovery
  for a damaged mod is reinstalling it from USB (the printer's boot
  check says so and points at `ZFLASH`), which is the base guide's
  flow; Print Handy reports the failure and does not attempt a
  repair itself.
- **ZMod pairing blocks apply.** When the printer's OS version and its
  `zmod` component version disagree in their first two components
  (OS 1.8.x with ZMod 1.9.x, say), ZMod component updates fail, so
  Print Handy refuses and points at the base-update guide instead.

## The ZMod extras in the report

On ZMod printers the report adds two best-effort checks. Absent or
unreadable data is simply not reported, never presented as a mismatch.

- **OS ↔ `zmod` pairing**, from `GET /machine/system_info` (the OS
  distribution version) against the `zmod` component in the update
  status, per the pairing rule above.
- **Klipper MCU currency (AD5X, AD5M, AD5M Pro)**, comparing Klipper's
  `mcu` object (`mcu_version`, the firmware build running on the MCU)
  against the klipper host component's version. Only a Klipper that ZMod
  ships itself is judged (0.13.x up to ZMod 1.7.6, 0.14.x since 1.7.7,
  and anything later), and only when both versions parse: differing
  release triples are reported with ZMod's `UPDATE_MCU` step named. The
  native Klipper 11 and 12 hosts are not judged. This judgement is
  Print Handy's conservative reading of the documented fields, not a
  Klipper protocol guarantee. Print Handy never runs `UPDATE_MCU`
  itself. It is a printer-side step (ZMod's script also stops the
  native firmware service while it works), so after a `klipper`
  component update the sequence is: apply the component, re-run
  `/print-firmware`, and if the MCU reads out of step, run
  `UPDATE_MCU FORCE=new` at the printer, in that order. ZMod 1.7.6 and
  older ship Klipper 13 and know only `UPDATE_MCU FORCE=13`; the report
  names the form that fits the host version it read. Always name the
  version: ZMod's `UPDATE_MCU` without `FORCE` switches the MCU to
  the *other* firmware (on ZMod's own Klipper, back to the native
  Klipper build), which is the step ZMod's wiki gives before removing
  the mod or updating the stock firmware, not after a Klipper
  update.

  **Creator 5 and Creator 5 Pro are never judged.** ZMod's `KLIPPER_C5`
  changes only the host Klipper there. The MCU keeps its own firmware by
  design and `UPDATE_MCU` refuses to run, so differing versions are
  normal on those models. Printers without ZMod are not judged either.

Not covered by any check: the ZMod base itself and the stock firmware
underneath it. The report on a ZMod printer says so and names the two
guides.

## Per-family matrix

| Family (registry keys) | What Print Handy can report | Apply? | How the update is actually done |
|---|---|---|---|
| **ZMod, AD5X, AD5M, AD5M Pro, Creator 5, Creator 5 Pro** (`flashforge.*`, Moonraker) | Every non-bundled Update Manager component (`zmod`, HelixScreen, plugins incl. Print Handy's own); Klipper, Moonraker, Fluidd and Mainsail are bundled with ZMod and hidden unless `[firmware] hide_bundled_updates` is `false`, plus the OS↔`zmod` pairing check and, on the AD5 models, whether the host and MCU Klipper versions are in step | **Yes, non-bundled components only**, guarded as above | Components: `/print-firmware update <component>`. Update channels: `/print-firmware channel <component> <channel>`. ZMod itself: Software Update in Fluidd/Mainsail, no USB, unless ZMod shows "Update Z-Mod via USB"; then the `ZFLASH` macro (downloads the release to the USB drive, verifies MD5, installs on reboot) or a manual USB install, `guide zmod`. Stock firmware underneath: touchscreen / USB, `guide stock` |
| **Generic Klipper + Sovol Klipper family** (`klipper.generic`, `sovol.*` over Moonraker) | Every Update Manager component, as the operator configured it in `moonraker.conf` | **Yes**, same guarded path, minus the ZMod layers | `/print-firmware update <component>`; what it updates is the operator's own Update Manager configuration. Update channels: `/print-firmware channel <component> <channel>`. Component updates also alert in chat (see Component update alerts above) |
| **Elegoo Neptune 4 family** (`elegoo.neptune4*`, Moonraker, vendor fork) | The fork's component versions, information only | **No, hard excluded** | Elegoo's `ELEGOO_UPDATE_DIR` USB package via the touchscreen; touchscreen firmware separately via TF card. Elegoo warns that updating to official Klipper/Moonraker/Fluidd "will make the machine not work properly" |
| **Creality Klipper, K1 family, Ender-3 V3 family** (`creality.*`, vendor fork) | The fork's component versions, information only | **No, hard excluded** | Creality touchscreen OTA / Creality Cloud, or Creality's USB package |
| **QIDI, Q1 Pro, X-Plus 3/4, X-Max 3, X-Smart 3** (`qidi.*`, vendor fork) | The fork's component versions, information only | **No, hard excluded** | QIDI's official update file on a USB drive at the printer. Online-updating Klipper/Moonraker through the web UI is documented to break QIDI's board/display connections |
| **Anycubic Kobra 2 family** (`anycubic.kobra2*`) | Update state only where a Moonraker endpoint exists (community-firmware installs); stock KobraOS exposes none | **No, excluded** | Stock: Anycubic's USB `update/update.swu` package. Community installs: that firmware's own process |
| **Flashforge stock AD5X** (`flashforge_stock.ad5x`) | Nothing programmatic, the stock LAN API carries device info, not update state | No | Touchscreen Device Info → Firmware Update (OTA), IFS Update separately, or a firmware file on USB inserted while powered off, `guide stock` |
| **Bambu Lab, all models** (`bambulab.*`, LAN) | The installed firmware version from the LAN status; newer-version availability is a cloud/wiki fact | No | Cloud OTA (printer screen / Bambu Studio / Handy) with cloud mode on, or the manual offline SD-card upgrade. LAN-only mode, Print Handy's mode, receives no OTA |
| **Prusa, MK4S, CORE One, XL, MINI+** (`prusa.*`, PrusaLink) | The printer/firmware identity PrusaLink exposes; no update-availability state | No | Buddy firmware `.bbf` on a FAT32 USB drive, flashed at reboot from the printer's prompt |
| **Elegoo Centauri Carbon** (`elegoo_sdcp.centauricarbon`, SDCP) | No firmware-update state in the SDCP protocol | No | Touchscreen OTA when online, or the USB `update.bin` / `update/update.swu` package (also the rollback path) |
| **Marlin via OctoPrint** (`octoprint.*`) | The board's firmware name/version where the printer reports it (`M115` lineage) | No | Board flashing over serial by board-specific tooling, in OctoPrint, the Firmware Updater plugin. OctoPrint's own Software Update covers OctoPrint and its plugins, not the board |

## Out of scope, deliberately

- Updating Print Handy itself, its container, Spoolman or OrcaSlicer, 
  this feature is printer firmware only.
- Flashing Klipper MCU boards (no `make flash`, Katapult, DFU or serial
  flashing). The report surfaces an out-of-step MCU and names ZMod's own
  `UPDATE_MCU` step; that is all.
- Custom or community firmware installation (OpenNept4une, X1Plus,
  Klipper conversions), vendor-supported update paths only.
