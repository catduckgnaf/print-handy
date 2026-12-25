# Print Handy 2.3.9 (Draft / Unreleased)

Status: Draft / Unreleased. These notes describe changes merged to `main`; this is not a published release and has no release date or version tag.

One Docker image for amd64 + arm64: `ghcr.io/catduckgnaf/print-handy:2.3.9`, also tagged `latest`.

Print Handy 2.3.9 adds per-printer hardware settings and nozzle-aware slice checks, makes it easier to add and check multiple printers, improves Snapmaker U1 starts, and adds a Web UI Convert page and a print API. It also moves the bundled OrcaSlicer to 2.5.4, and it carries the fixes from the first live prints on the release range: a lost start confirmation no longer locks a printer, and "print 161" repeats exactly print #161. (#2233, #1990, #2133, #2142, #1989, #2131, #2139, #2241, #2245)

## Upgrade and compatibility

- **The image no longer forces `PRINT_HANDY__SERVICES__SPOOLMAN_URL`.** Compose, the Unraid template and the bundled supervisor still default to the bundled Spoolman. A custom `docker run` that relied on the old image default must now set the URL. (#2025)
- **Parallel previews are on by default.** `slicer.parallel_preview` (`PRINT_HANDY__SLICER__PARALLEL_PREVIEW`) takes effect only on non-Flatpak hosts with at least 4 CPUs and 4 GiB of memory. Set it to `false` to slice one preview at a time. (#2177)
- **Hardware record wins for the nozzle.** A slice uses the printer's recorded nozzle. `nozzle_type` in settings or the Web UI applies only when the record names none. If a nozzle size is missing, slicing refuses unless `toolheads` names one for every head. (#2233)
- **New per-printer settings:** `plate_temps`, `toolheads`, `nozzle_diameter_mm`, `bed_mm`, `max_print_height_mm`, and `material_temps`. (#2233)
- **New spool settings:** `spool.low_days` and `spool.days_on_hand` (`PRINT_HANDY__SPOOL__LOW_DAYS`, `PRINT_HANDY__SPOOL__DAYS_ON_HAND`). (#2025)
- **New web chat setting:** `webui.chat_retention_days` (`PRINT_HANDY__WEBUI__CHAT_RETENTION_DAYS`) deletes web chat conversations that have had no message for that many days. The default, `0`, keeps them, as before. (#2230)
- **Per-printer secrets:** OctoPrint printers can name their own API key variable; stock Flashforge printers can name their own serial and check-code variables. (#2077)
- **Printables downloads need a login.** Save the `auth.access_token` cookie through Web UI **Sources** > **Connect a site**, or set `PRINTABLES_TOKEN`. The token lasts about two hours and is not refreshed, so Print Handy asks you to renew it. (#2093)
- **Adding a second printer** is supported in guided setup, including when the first connection comes from the user's settings file. Environment-only connection values cannot be moved; unset them and rerun setup. Restart the app, not printer firmware. (#1988, #1990)
- **Reprinting by number is exact.** "print 161" or `/print-again 161` repeats print #161's own G-code on the printer it ran on. When that is no longer possible (the G-code changed or is gone, the job was re-sliced since, or its printer was removed), Print Handy says why and offers a re-slice instead of starting a different slice. (#2245)
- **Silk PLA slices differently.** Silk PLA now retracts at every layer change, wipes after walls and lifts 0.2 mm on travel moves. Other materials are unchanged. (#2248)
- **Snapmaker U1 Extended Firmware notices are on by default.** If you set `[firmware] notice_firmwares` yourself, add `paxx12` to it to get them. (#2247)
- OrcaSlicer is 2.5.4 (was 2.5.3). The Bambu Studio source pin moves to 02.09.02.65. PrintGuard Standard is pinned at 3.1.1 under AGPL-3.0-only; its model file is unchanged. (#2139, #2113, #1991, #2138)

## What you can do

### Printers and setup

- Add a second printer from Web UI setup or `/print-handy add-printer`, with shared or dedicated channel routing. Discord setup checks bot channel access before saving.
- Use `/print-handy readiness`, the Printers page, or `printer_state readiness` to see registration, connection, hardware-record, and slice-readiness gaps, with the exact next command for each. (#2133, #2143, #2216)
- Readiness also names a print start that was sent and never confirmed and is still holding its printer, with the command that settles it. Until now such a start refused every new print on that printer without saying why. (#2251)
- Repair slots-only hardware records with `printer_state repair`; preview, apply, and rollback are supported. Calibration requirements are reported per printer as sourced facts, or unknown when there is no evidence. (#2126, #2129, #2132, #2135)
- Manage each printer's build plate, per-material bed temperature, nozzle, toolheads, bed size, and height in its **Hardware** settings section. Slice logs and preparation messages identify the nozzle source. (#2233)
- Select a BIQU CryoGrip Pro Glacier plate. PLA uses 50 °C and PETG 67 °C, per printer. (#2219)
- Printers use their own camera, maintenance record, geometry, axis limits, exports, next-plate offers, watchdog mutes, and start-slot maps. (#2211, #2098, #2099, #2144, #2210, #2109)
- Status and Printers pages read printers side by side, so one hung connection costs one timeout. (#2074)

- Changing a printer's address in settings now moves its uploads and starts too. They kept going to the address in the printer's hardware record, while status, pause and cancel used the new one.
- A printer you add never takes over the saved state of one you removed: it gets a new id. Adding or editing a printer refuses an address another printer already uses.
- Restart, emergency stop, purge and object exclusion now say they are not supported on Bambu Lab, PrusaLink, OctoPrint, Elegoo SDCP and stock Flashforge printers, and send nothing.
- A [capability matrix](https://github.com/catduckgnaf/print-handy/blob/main/docs/CAPABILITY-MATRIX.md) lists what is CI-verified, physically verified or untested, by backend, slicing architecture and roster.

### Splitting projects across printers

- The command-line `distribution-plan` proposes compatible printers for the remaining plates of a full-size split. It can record the plan, prepare each plate, start a plate with its own bed-clear confirmation, reassign a plate, or settle an uncertain start. Proposals do not upload, start, or approve prints. (#2075, #2085, #2091, #2110, #2111, #2115, #2141, #2146)
- Full-size split questions are shorter; diagonal thin parts are laid straight when that saves a plate; approved single-color splits slice on the selected U1 toolhead. (#2028, #2031, #2033, #2034)
- A saved split that cannot slice on the selected printer now says why instead of offering a retry that will fail. (#2030)

### Snapmaker U1

- U1 starts use Snapmaker's start sequence and understand its native start and end macros. Launch no longer fails on a missing Moonraker URL or a Moonraker without Spoolman. (#2127, #2142, #2184, #2190, #2203)
- PLA and TPU on a cool plate use 35 °C and 30 °C bed targets. Other materials get a warning. (#2231)
- During U1 slicing, approve **Bed is clear: heat it while slicing**. Heat turns off if the print does not start. This is U1-only; AD5X preheat is not supported. (#2197)
- A U1 running paxx12's Extended Firmware gets a notice in its chat when a newer build is published, with the version the printer runs and a link to the project's own install steps. Nothing is installed from chat. A U1 on a develop build also hears about each new rolling develop build; testing builds are announced only with `[firmware] update_channel: alpha`. (#2247)
- The U1 status page shows the nozzle temperature of the toolhead that is active, the start summary shows the job's real nozzle and bed targets instead of "unknown C", and U1 prints are recorded when they start again, so their history, cost and per-slot usage are kept. (#2246, #2244, #2249)
- A long one-plate U1 job is no longer refused as if it could not merge onto one bed. A U1 with no recorded nozzle now gets a clear refusal instead of a `KeyError`. (#2182, #2124)

### Starting, converting, and repair

- **Web UI Convert:** upload an STL or single-plate 3MF, pick a printer, and download the checked slice. Starting requires separate exact-file and clear-bed confirmations. (#1989)
- **Start from the API:** with Web UI controls enabled, `POST /api/printers/<id>/print` slices an inbox model for one slot and starts it, with an optional per-job bed target and the required bed-clear confirmation. Single-color, single-plate only. (#2131, #2140, #2146)
- **Reprint exactly, or re-slice:** "print 161" repeats exactly what print #161 ran, and the bed-clear confirmation names the printer when you have more than one. A new **Re-slice · pick printer and colors** button beside it prepares the saved model again for another printer or in other colors. In a printer's own channel, asking for another printer's print offers a re-slice for this printer instead of only refusing. (#2245)
- **AI repair (`/fix`):** adds `straight_base`, `gusset_45`, `fill_under_lip`, and `reorient`. Repairs work on a copy, keep the original, are checked and resliced, and report whether the check passed. (#1998, #2019, #2107)

### Web UI, chat, and spool handling

- Settings no longer saves each field as you change it. Edits wait in the page, and a bar shows how many there are, with **Review**, **Discard**, and **Save**. One save writes them all or, if a value is refused, none. The printer settings page has the same bar. On a phone the sections are one picker; on a wide screen they are a list beside the form. (#2230)
- Status, Data, Print cost, Printers, Firmware, and Spools pages drop leftover noise. Data includes filtered restock lists with prices, expected date, and CSV; read-only `/api/v1` routes and an event stream are available. (#2025, #2053)
- **Clear chat history** on the chat page deletes this browser's saved chats after a confirmation. When design is not set up, the Design view says which Settings section to open instead of naming configuration keys. (#2230)
- Multi-printer web chat asks which printer before accepting a model link and starts nothing if none is selected.
- Phone layouts use single-row tabs, stacked table cards, and shared controls. Notifications open a page; spool weights show whole grams; chat opens at the newest message. (#2005, #2014, #2015, #2017, #1999, #2000, #2050)
- Prints show readable names instead of file hashes in pages, posts, alerts, and `/cost`. Filament colors appear across Discord, Telegram, Matrix, and Web UI. Spool answer buttons show color and material; Discord uses a drop-down for long choices. (#2080, #2101, #2215, #2225, #2228)
- Spool swaps no longer preselect a loaded slot; adding into an occupied slot names the spool it replaces. If the printer screen and Print Handy disagree about a spool, Print Handy asks in the printer channel; `/spool sync` no longer overwrites the printer lane without asking. (#2052, #2187)

### Faster intake

Large and painted models reach their first question and Ready card sooner through earlier speculative color slices, parallel previews, reused geometry, native 3MF reads, support and coverage scans, cached Spoolman reads, parallel downloads, and overlapped multi-plate slicing. Planning the plate of a large model no longer reads every vertex through the slow XML reader. (#2285) Rebuilding a large painted model with your chosen colors takes about half as long and far less memory. (#2230) The early first slice now prepares its files while the bed fit check still uses the slicer. (#2329) No live-install timing claim is made in this draft.

## Fixes

- With more than one printer, each print record now names the printer that ran it. A second printer's prints were priced at the default printer's rates, counted under one shared name in Data and Wrapped, and never shown as that printer's last job. (#2230)
- A finished print's cost is now saved on its record; it was worked out and then dropped, so Data, Print cost and `/cost` could only show estimates. Older prints keep the estimate. (#2230)
- After a restart with a start still unconfirmed, the notice names the printer it concerns and says the other printers are not held up. A print started at one printer's own screen is no longer announced as another printer's model with the same file name. (#2230)
- A print start whose confirmation was lost could block every later start on that printer until someone ran a server command; one AD5X was locked for 11 days. Print Handy now releases it once the printer has sat idle and cold past the start's own watch window, and readiness names any start that is still held. (#2241, #2251)
- A single-color print on a Snapmaker U1 of a model whose pieces touch on the plate no longer fails with "merged G-code prints 1 objects but the source has 2". (#2241)
- Slicing for a second printer no longer trips over the first one: a command-line slice checks colors against the job's own printer's filament slots, and a multi-plate slice no longer fails with `KeyError: 'max_merged_hours'`. `layout.max_merged_hours` now applies to every printer with your configured value. (#2242, #2243)
- Cancelling a print that the printer had paused (a filament jam, for example) posts "Print cancelled" and names the fault that paused it, instead of "Stopped by a printer error". Starting a re-sliced intake job updates its record from "slice failed" to started. (#2244)
- Silk PLA strung between small features and left seam blobs; see the upgrade note for the new travel settings. (#2248)
- On the Status page, a printer with no address shows an **Add the printer address** link at the top instead of only "Attention needed". In the Designs list, each design opens that design instead of whichever design was open. (#2261)
- The start post's maintenance line shows real print hours since the last full clean instead of "print hours unknown", and logging a cold pull or a maintenance run no longer fails. (#2249)
- The "print complete" post, and the cancelled, error and alert posts, tag whoever started that print. A reprint started by someone else tags them, and a print started from the server command line or the Web UI tags nobody. (#2250)
- Stale pause or print-status buttons no longer act on a later print of the same file. Removed-printer alerts name the printer and send nothing. (#1995, #1996, #2064)
- Unconfirmed and abandoned starts no longer claim a print started; printer errors before cancellation are reported as errors, and aborted starts no longer count in print totals. (#2079, #2087, #2095, #2198)
- Missing nozzle refusals on non-Moonraker printers now name the selected printer and give a usable manual nozzle-record command instead of the placeholder and an unavailable Moonraker readback. (#2238)
- Retry appears after a start refused before upload; other platforms no longer mention a missing button. (#2192)
- Fit checks use the job's printer. Large 3MF fixes cover deep XML tags, repeated assembly parts, one-plate MakerWorld models, and the fast path for large plain meshes. (#2021, #2013, #2024, #2100, #2173)
- A newly added printer no longer gets an immediate maintenance-due post; Discord errors no longer show an unrelated preview; jokes no longer repeat across retries or reprints; next-plate prompts work after the first split plate; spool sync refuses to create slots-only hardware records.

## Technical details and verification

- Per-CPU slicing baselines are refreshed; OctoPrint per-printer temperature checks and adapter-matrix coverage are included. (#2235, #2236, #2237)
- The range includes firmware contract and documentation audits for ZMod, OctoPrint, Marlin, Prusa Buddy, QIDI, OpenCreator, and Forge-X (#1984, #2086, #2113). Forge-X support is documented and config-verified, not hardware-verified.
- PRs #2241 to #2250 fix faults found during the first live prints on the release range on 2026-12-20. Their evidence is offline CI plus the read-only and hot-patch checks recorded in each PR. Whether the new Silk PLA settings fully cure the stringing was not yet inspected when #2248 merged.
- The release-range CI run on main is not live printer evidence. Live U1 start, post-fix U1 Discord, Printables download, Discord mobile screenshot, and live printer checks remain deferred or unverified on the release checklist. No production deployment or physical-printer validation is claimed in these notes.

Additional non-squash merged PR in this range: #1984.

Merged PRs covered by this release range: #1988, #1989, #1990, #1991, #1992, #1994, #1995, #1996, #1997, #1998, #1999, #2000, #2001, #2002, #2003, #2004, #2005, #2006, #2007, #2008, #2009, #2010, #2011, #2012, #2013, #2014, #2015, #2016, #2017, #2018, #2019, #2020, #2021, #2022, #2024, #2025, #2026, #2027, #2028, #2029, #2030, #2031, #2032, #2033, #2034, #2040, #2042, #2043, #2044, #2045, #2046, #2047, #2048, #2049, #2050, #2051, #2052, #2053, #2054, #2055, #2056, #2057, #2058, #2059, #2060, #2061, #2062, #2064, #2066, #2072, #2073, #2074, #2075, #2076, #2077, #2078, #2079, #2080, #2081, #2083, #2084, #2085, #2086, #2087, #2088, #2091, #2092, #2093, #2094, #2095, #2098, #2099, #2100, #2101, #2102, #2103, #2104, #2105, #2106, #2107, #2108, #2109, #2110, #2111, #2113, #2115, #2123, #2124, #2125, #2126, #2127, #2128, #2129, #2131, #2132, #2133, #2134, #2135, #2138, #2139, #2140, #2141, #2142, #2143, #2144, #2146, #2148, #2149, #2150, #2151, #2153, #2155, #2156, #2157, #2158, #2159, #2160, #2172, #2173, #2174, #2175, #2176, #2177, #2178, #2179, #2180, #2182, #2184, #2187, #2190, #2192, #2194, #2197, #2198, #2203, #2210, #2211, #2212, #2213, #2215, #2216, #2218, #2219, #2220, #2221, #2222, #2223, #2224, #2225, #2226, #2227, #2228, #2229, #2231, #2233, #2235, #2236, #2237, #2238, #2239, #2241, #2242, #2243, #2244, #2245, #2246, #2247, #2248, #2249, #2250, #2251.