# Print Handy 2.3.9 (Draft / Unreleased)

Status: Draft / Unreleased. These notes describe changes merged to `main`; this is not a published release and has no release date or version tag.

One Docker image for amd64 + arm64: `ghcr.io/catduckgnaf/print-handy:2.3.9`, also tagged `latest`.

Print Handy 2.3.9 adds per-printer hardware settings and nozzle-aware slice checks, makes it easier to add and check multiple printers, improves Snapmaker U1 starts, and adds a Web UI Convert page and print API. It also moves the bundled OrcaSlicer to 2.5.4.

## Upgrade and compatibility

- The image no longer forces `PRINT_HANDY__SERVICES__SPOOLMAN_URL`. Compose, the Unraid template, and bundled supervisor still default to bundled Spoolman. Custom `docker run` users relying on the old image default must set the URL. (#2025)
- Parallel previews are enabled by default on non-Flatpak hosts with at least 4 CPUs and 4 GiB memory. Set `slicer.parallel_preview` (`PRINT_HANDY__SLICER__PARALLEL_PREVIEW`) to `false` to slice one preview at a time. (#2177)
- Slices use the printer's recorded nozzle; settings or Web UI nozzle values apply only when the hardware record names none. Missing nozzle size refuses slicing unless `toolheads` names one for each head. (#2233)
- New per-printer settings cover `plate_temps`, `toolheads`, `nozzle_diameter_mm`, `bed_mm`, `max_print_height_mm`, and `material_temps`; new spool settings include `spool.low_days` and `spool.days_on_hand`. (#2233, #2025)
- OctoPrint printers can name their own API-key variable; stock Flashforge printers can name serial and check-code variables. (#2077)
- Printables downloads require login. Connect through Web UI Sources or set `PRINTABLES_TOKEN`; the token is not refreshed automatically. (#2093)
- OrcaSlicer is 2.5.4 (was 2.5.3); Bambu Studio source pin is 02.09.02.65; PrintGuard Standard is pinned at 3.1.1 under AGPL-3.0-only. (#2139, #2113, #1991, #2138)

## What you can do

### Printers and setup

- Add a second printer from Web UI setup or `/print-handy add-printer`, with shared or dedicated channel routing; setup checks Discord channel access before saving. (#1988, #1990, #2133)
- Use `/print-handy readiness`, the Printers page, or `printer_state readiness` to see registration, connection, hardware-record, and slice-readiness gaps with the next command. Repair slots-only hardware records with preview, apply, and rollback. (#2126, #2129, #2132, #2133, #2135, #2143, #2216)
- Manage each printer's build plate, material bed temperatures, nozzle, toolheads, bed size, and height in Hardware settings. Slice logs and preparation messages identify the nozzle source. (#2233)
- Printers use their own camera, maintenance record, geometry, axis limits, exports, next-plate offers, watchdog mutes, and start-slot maps. Status and Printers pages read printers side by side. (#2074, #2098, #2099, #2109, #2110, #2144, #2210, #2211)

### Splitting projects across printers

- `distribution-plan` proposes compatible printers for remaining plates of a full-size split, prepares plates, and supports start, reassignment, and uncertain-start settlement. Proposals do not upload, start, or approve prints. (#2075, #2085, #2091, #2110, #2111, #2115, #2141, #2146)
- Full-size split questions are shorter; diagonal thin parts are laid straight when that saves a plate; approved single-color splits slice on the selected U1 toolhead. (#2028, #2031, #2033, #2034)

### Snapmaker U1

- U1 starts use Snapmaker's start sequence and native macros. Launch handles a missing Moonraker URL or a Moonraker without Spoolman. (#2127, #2142, #2184, #2190, #2203)
- PLA and TPU on a cool plate use 35 °C and 30 °C bed targets. During U1 slicing, approve **Bed is clear: heat it while slicing**; heat turns off if the print does not start. This is U1-only. (#2197, #2231)

### Starting, converting, and repair

- Web UI Convert accepts an STL or single-plate 3MF, selects a printer, and downloads the checked slice. Starting requires separate exact-file and clear-bed confirmations. (#1989)
- With Web UI controls enabled, `POST /api/printers/<id>/print` slices an inbox model for one slot and starts it, with optional per-job bed target and required bed-clear confirmation. Single-color, single-plate only. (#2131, #2140, #2146)
- AI repair (`/fix`) adds `straight_base`, `gusset_45`, `fill_under_lip`, and `reorient`; repairs use a copy, keep the original, are checked and resliced, and report whether the check passed. (#1998, #2019, #2107)

### Web UI, chat, and spools

- Data includes filtered restock lists with prices, expected date, and CSV; read-only `/api/v1` routes and an event stream are available. Phone layouts use single-row tabs and stacked table cards. (#2005, #2014, #2015, #2017, #2025, #2053)
- Prints show readable names instead of file hashes; filament colors appear across Discord, Telegram, Matrix, and Web UI. Spool answers show color and material, with a dropdown for long Discord choices. (#2080, #2101, #2215, #2225, #2228)
- Spool swaps no longer preselect a loaded slot; occupied-slot replacement names the spool it replaces. `/spool sync` no longer overwrites a printer lane without asking. (#2052, #2187)

### Faster intake and reliability

Large and painted models reach their first question and Ready card sooner through earlier speculative color slices, parallel previews, reused geometry, native 3MF reads, support and coverage scans, cached Spoolman reads, parallel downloads, and overlapped multi-plate slicing. No live-install timing claim is made.

Stale pause or print-status buttons no longer act on a later print. Unconfirmed and abandoned starts no longer claim a print started; printer errors before cancellation are reported as errors. Missing-nozzle refusals on non-Moonraker printers now name the selected printer and give a usable manual command. Fit checks use the job's printer, and 3MF fixes cover deep XML tags, repeated assembly parts, one-plate MakerWorld models, and large plain meshes. (#1995, #1996, #2013, #2021, #2024, #2064, #2079, #2087, #2095, #2100, #2173, #2192, #2198, #2238)

## Technical details and verification

Per-CPU slicing baselines are refreshed; OctoPrint per-printer temperature checks and adapter-matrix coverage are included. The range also includes firmware contract and documentation audits for ZMod, OctoPrint, Marlin, Prusa Buddy, QIDI, OpenCreator, and Forge-X. Forge-X support is documented and config-verified, not hardware-verified. (#1984, #2086, #2113, #2235, #2236, #2237)

The release-range CI run on main is not live printer evidence. Live U1 start, post-fix U1 Discord, Printables download, Discord mobile screenshot, and live printer checks remain deferred or unverified on the release checklist. Do not claim a production deployment or physical-printer validation in these notes.

Additional non-squash merged PR in this range: #1984.

Merged PRs covered by this release range: #1988, #1989, #1990, #1991, #1992, #1994, #1995, #1996, #1997, #1998, #1999, #2000, #2001, #2002, #2003, #2004, #2005, #2006, #2007, #2008, #2009, #2010, #2011, #2012, #2013, #2014, #2015, #2016, #2017, #2018, #2019, #2020, #2021, #2022, #2024, #2025, #2026, #2027, #2028, #2029, #2030, #2031, #2032, #2033, #2034, #2040, #2042, #2043, #2044, #2045, #2046, #2047, #2048, #2049, #2050, #2051, #2052, #2053, #2054, #2055, #2056, #2057, #2058, #2059, #2060, #2061, #2062, #2064, #2066, #2072, #2073, #2074, #2075, #2076, #2077, #2078, #2079, #2080, #2081, #2083, #2084, #2085, #2086, #2087, #2088, #2091, #2092, #2093, #2094, #2095, #2098, #2099, #2100, #2101, #2102, #2103, #2104, #2105, #2106, #2107, #2108, #2109, #2110, #2111, #2113, #2115, #2123, #2124, #2125, #2126, #2127, #2128, #2129, #2131, #2132, #2133, #2134, #2135, #2138, #2139, #2140, #2141, #2142, #2143, #2144, #2146, #2148, #2149, #2150, #2151, #2153, #2155, #2156, #2157, #2158, #2159, #2160, #2172, #2173, #2174, #2175, #2176, #2177, #2178, #2179, #2180, #2182, #2184, #2187, #2190, #2192, #2194, #2197, #2198, #2203, #2210, #2211, #2212, #2213, #2215, #2216, #2218, #2219, #2220, #2221, #2222, #2223, #2224, #2225, #2226, #2227, #2228, #2229, #2231, #2233, #2235, #2236, #2237, #2238, #2239.
