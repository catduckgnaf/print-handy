# Print Handy documentation

[Project overview](../README.md) · [Contributing](../CONTRIBUTING.md)

Pick your problem. Print Handy runs on your hardware with no cloud of its own (your chat app still carries what you send through it), and the core flows need no AI at all.

## Start here

- [Docker](DOCKER.md): the recommended install, with a copy-paste quickstart from nothing to a first print.
- [Plain-language chat walkthroughs](../README.md#talk-to-it-in-plain-words): everyday questions and the print flow; use the command reference when you want exact syntax.
- [2.3.9 release notes](RELEASE-2.3.9.md): what changed in 2.3.9, the current release. The [2.3.8 notes](RELEASE-2.3.8.md) cover the previous release.
- [Home Assistant OS app](HOME-ASSISTANT-OS.md): install the same image as a Home Assistant app that updates itself with each release.
- [Standalone bot](STANDALONE.md): run without Docker. Choose [Discord](DISCORD-BOT-SETUP.md), [Telegram](TELEGRAM-BOT-SETUP.md) or [Matrix](MATRIX-BOT-SETUP.md).
- [Native installation](INSTALL.md): install Print Handy without Docker (Python + systemd).
- [Web UI](WEBUI.md): local status, setup and settings interface, on by default. It serves openly on your network until you set a login in its walkthrough.
- [Live demo](LIVE-DEMO.md): static, simulated Discord-style chat demo in the browser. No install, no account, nothing prints.
- [Bambu A1 Docker walkthrough](BAMBU-A1-DOCKER.md): hardware-specific steps and verification limits.

## Everyday printing

- [Project reference](PROJECT-REFERENCE.md): commands and everyday workflows.
- [Multi-part projects](PROJECTS.md): collect parts, print and resume plate projects, and see the supported archived-source workflow.
- [Settings](SETTINGS.md) · [YAML configuration](CONFIGURATION-YAML.md): settings, precedence and environment overrides.
- [Outside Spoolman](OUTSIDE-SPOOLMAN.md): run Print Handy against a Spoolman on another host, or the one a printer's Moonraker already points at, with one accounting authority per printer.
- [Slicer warnings](SLICER-WARNINGS.md): OrcaSlicer warnings after slicing.
- [Firmware updates](FIRMWARE-UPDATE.md) · [Firmware feed](FIRMWARE-FEED.md) · [Upstream issue watch](upstream-issue-watch.md) · [Calibration](CALIBRATION.md) · [Printer macros](MACROS.md) · [Print cost calculator](COST.md).
- [Design a part](DESIGN.md): optional AI-assisted OpenSCAD design. Review the result before the usual approval flow.
- [Edit a prepared model](EDITING.md): confirmed edit operations and limits. OrcaSlicer warning behavior is covered in [Slicer warnings](SLICER-WARNINGS.md).
- [Printer profiles](PRINTER-PROFILES.md): supported delivery methods and verification limits.
- [Cross-slicer 3MF](CROSS-SLICER-3MF.md): importing Orca, Bambu, Prusa and Cura projects, what settings translation honestly carries, editable export, conversion reports and per-plate statistics.
- [Roast packs](ROAST-PACKS.md): offline reviewed joke imports, title matching and tone selection.
- [Status voice](STATUS-VOICE.md): the local, no-AI sarcastic quips on intake progress, the copy-count Easter eggs, and how roasts rotate.
- [Printer accessories](ACCESSORIES.md): hardware fitted to one printer that did not ship with its model, including the Bondtech INDX tool changer for Klipper printers.
- [More than one printer](DOCKER.md#more-than-one-printer): one instance serves a whole printer roster, declare every printer in one config file; the full roster reference is the [Printers list](SETTINGS.md#printers-list). Running [separate instances](MULTI-INSTANCE.md) stays available when you want hard process isolation.

## Printer guides

Start with [Find your printer](PRINTER-PROFILES.md#find-your-printer) to find your brand, model and firmware route, then [Printer support](PRINTER-SUPPORT.md) for what support means and the hardware checklist. The [capability matrix](CAPABILITY-MATRIX.md) says, by backend, slicing architecture and roster, what is CI-verified, physically verified or untested. A registered model or passing tests do not prove your physical printer has been verified.

- [ZMod](ZMOD.md) · [Forge-X](FORGEX.md) · [OpenCreator](OPENCREATOR.md) · [OpenCreator 0.0.7.6 audit](OPENCREATOR-0.0.7.6-AUDIT.md) · [Reforge](REFORGE.md) · [Stock Flashforge](FLASHFORGE-STOCK.md) · [AD5X best practices](DEVICE-AD5X.md)
- [Bambu Lab](BAMBU-LAB.md) · [Bambu connectivity details](BAMBU-CONNECTIVITY.md) · [Prusa](PRUSA.md) · [Elegoo](ELEGOO.md)
- [Creality](CREALITY.md) · [Qidi](QIDI.md) · [Sovol](SOVOL.md)
- [Anycubic](ANYCUBIC.md) · [Snapmaker](SNAPMAKER.md) · [OctoPrint and Marlin](OCTOPRINT-MARLIN.md)
- [OctoPrint 2.0.1 REST contract audit](OCTOPRINT-2.0.1-AUDIT.md): upstream API changes checked against the OctoPrint adapter, with unverified server and connector behavior called out.
- [Device best practices](DEVICE-BEST-PRACTICES.md)

## Troubleshooting

- Stuck and want a person? Ask in the [Print Handy Discord server](https://discord.gg/mT2Ht3nqZu), in the #support channel, or file an [issue](https://github.com/catduckgnaf/print-handy/issues) when it is a bug that needs tracking.
- [Home Assistant stop button and panic recovery](home-assistant-panic.md) · [Troubleshooting by symptom](TROUBLESHOOTING.md) · [Guided setup and debugging](GUIDED-SETUP-DEBUGGING.md) · [Diagnostics](DIAGNOSTICS.md)
- [Intake limits](INTAKE-LIMITS.md) · [Mesh audit](MESH-AUDIT.md)
- The `doctor` checks configuration and configured services. It may contact Moonraker or Spoolman; run it only where authorized. A clean check does not prove physical readiness.

## Advanced setup

- [Docker details](DOCKER.md): image pinning, storage, optional camera features, timelapses, upgrades and rollback.
- [Web UI details](WEBUI.md): access, settings behavior, optional controls and limitations.
- [Web UI API route audit](WEBUI-API-AUDIT.md): baseline `/api/*` and state-polling inventory, auth policies, payloads and callers.
- [Multi-instance setup](MULTI-INSTANCE.md) · [Listeners](LISTENERS.md) · [Component provenance](COMPONENTS.md) · [Local vision detector evaluation](VISION-DETECTOR-EVALUATION.md)
- [Cloudflare examples](CLOUDFLARE.md): optional hosted endpoints and network use. Examples are not proof of a live deployment.
- [Flash Studio](FLASH-STUDIO.md): optional user-installed slicer.
- [Geometry layout](GEOMETRY-LAYOUT.md) · [CAD split plans](CAD-SPLIT-PLANS.md)

## Contributors and history

- [Contribution workflow](../CONTRIBUTING.md) · [Pull request template](../.github/PULL_REQUEST_TEMPLATE.md)
- [Branding guide](BRANDING.md) · [Release notes guide](RELEASE-NOTES-GUIDE.md) · [2.3.8 release notes](RELEASE-2.3.8.md) · [2.3.7 release notes](RELEASE-2.3.7.md) · [2.3.6 release notes](RELEASE-2.3.6.md) · [Release checklist](history/RELEASE-CHECKLIST.md) · [Release notes template](history/RELEASE-NOTES-TEMPLATE.md) · [Internal release history](history/INTERNAL_RELEASE_NOTES.md)
- Historical and internal records, not setup instructions, live in [`history/`](history/). They are kept as written, so older ones still use the project's earlier names (Print Buddy, the Hermes plugin) and describe setups that no longer exist; for anything current, follow the guides above. The records: [operator live-proof protocol](history/PHASE2-LIVE-PROOFS.md), [rename migration](history/RENAME-MIGRATION.md), [Docker acceptance](history/DOCKER-117-ACCEPTANCE.md), [Docker progress](history/DOCKER-117-PROGRESS.md), [timelapse record](history/ISSUE-126-TIMELAPSE.md), [hardcoded values inventory](history/hardcoded-inventory.md), [CAD evaluation](history/KICAD-EVALUATION.md), [reuse map](history/REUSE-MAP.md), [multi-printer design](history/MULTI-PRINTER-DESIGN.md), the [filament families and sub-types design](history/FILAMENT-TYPES-DESIGN.md), the [AD5X implementation contract](history/AD5X-CONTRACT.md) and the [recovered testing lane](history/RECOVERY-TESTING.md).
- [3MF remap inventory](history/3MF-REMAP-INVENTORY.md): which 3MF references a conversion remaps, and where each one lives.
- [Documentation audit, 15 November 2026](history/DOCUMENTATION-AUDIT-2026-11-15.md): the README and printer-guide accuracy pass behind 2.3.4.
- [3MF conversion evidence matrix](history/3MF-CONVERSION-EVIDENCE.md): the criterion-by-criterion evidence for the foreign 3MF conversion work.
- [Camera frame contribution design](history/CAMERA-FRAME-CONTRIBUTION-DESIGN.md): how Print Handy shares camera frames with PrintGuard (curated handoffs only, no inbox), the consent policy, and the first AD5X replay handoff.
- [Geometry soundness audit](history/GEOMETRY_AUDIT.md): what the sizing, rotation, mirroring, bed fit and support checks cover, and their known limits.
- [Repair a printer's hardware record](HARDWARE-RECORD-REPAIR.md): preview, apply and undo a repair that supplies missing printer-specific readiness facts and keeps slot assignments.
- [U1 printer-state phase 0 evidence](history/U1-PHASE-0-2116.md): the slots-only baseline, reconcile and writer trace, sanitized tests, and their limits.
- [Klipper 0.14 contract audit](KLIPPER-014-AUDIT.md): upstream compatibility evidence, coordinate status, host/MCU detection scope and fork limitations.

These versioned `docs/` pages are the source of truth. Document features with the code and identify wiki impact in the [contribution checklist](../CONTRIBUTING.md#automated-pr-review-support). Use documentation for the checked-out revision; draft work is not shipped capability.
