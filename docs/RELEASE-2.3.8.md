# Print Handy 2.3.8 (2026-12-02)

Status: Released. Published on 2026-12-02 as tag `2.3.8`.

One Docker image for amd64 + arm64: ghcr.io/catduckgnaf/print-handy:2.3.8, also tagged latest.

Pasta Cam drops Obico for PrintGuard Standard, Roast Engine 2.0 brings over 1,400 new original roasts with tunable intensity, OrcaSlicer 2.5.3 and go2rtc 1.10.0 land in the container, and big or multi-variant models get to your Ready card faster with fewer false fit prompts.

## Upgrade and compatibility

- **PrintGuard Standard replaces Obico for local camera failure detection.** No configuration migration is required: the bundled local detector continues to run offline inside the container. Live GPU inference (`ORT_FLAVOR=openvino`, `ORT_FLAVOR=cuda`) and a multi-session live printer-camera failure corpus were not measured in this release; see [Vision detector evaluation](VISION-DETECTOR-EVALUATION.md). (#1950)
- **New setting: `vision.roast_intensity`** (`PRINT_HANDY__VISION__ROAST_INTENSITY`). Defaults to the existing roast behavior; use it to dial roast intensity up or down, or configure roast pack expiry. (#1955)
- **Bundled tools:** the Docker image now ships OrcaSlicer 2.5.3 (was 2.5.2), go2rtc 1.10.0, and Bambu Studio 02.09.02.62 HMS catalog counts. (#1974, #1975)

## What you can do

### Local failure detection with PrintGuard Standard

- **Pasta Cam runs on PrintGuard Standard.** Print Handy replaces the Obico detector with PrintGuard Standard for local spaghetti and failure detection, and credits PrintGuard in the camera watchdog walkthrough. (#1950, #1968)

### Roast Engine 2.0

- **Over 1,400 new original roasts.** Print Handy adds 1,473 new original roasts with better model relevance, curated telemetry and status quips, model-specific completion and failure lines, intact punchlines, roast pack expiry, and a `vision.roast_intensity` setting. (#1955, #1956, #1961)

### Faster slicing and smarter bed-fit checks

- **Less waiting before the Ready card.** Print Handy cuts per-slice Python overhead, reuses scoped inventory, writes volume plate mesh XML directly, optimizes support-setting lookups, and reuses the first slice when a model already enables supports instead of slicing both variants serially. (#1916, #1919, #1929, #1934, #1935, #1936, #1939, #1941, #1942)
- **Fewer surprising fit and support prompts.** A lone authored copy is probed centered (only a bed turn fits without asking), fit-rotation supports-off estimates no longer hide slicer cantilevers, fit-probe and slice volume checks agree, MakerWorld profile support decisions are honored, Orca conflicts are preserved when fallback is ineligible, and typed slice causes stay intact in chat. (#1912, #1914, #1927, #1933, #1946, #1948, #1949)

### Spools, slots, and filament accuracy

- **Cleaner spool sync and screen lane handling.** `/spool sync` shelves spools left at a slot's location and names them, HelixScreen lane relinks stay intact after the screen writes its old link back, `claimed_elsewhere` lane notices include a chat repair path, and stale screen lane links are reported after reconciliation. (#1894, #1895, #1900, #1964)
- **Consistent PETG flow and vendor temperatures.** Archived PETG flow ratios trace cleanly to the nozzle layer and Orca vendor temperatures are applied consistently. (#1918, #1928)

### Printer firmware audits and Web UI

- **Firmware contract audits.** Audited Klipper 0.14 geometry and contracts, OctoPrint 2.0.1 REST contracts, OpenCreator 0.0.7 series release contracts, and QIDI firmware filament write restrictions (documented in each printer's guide; hardware behavior remains unverified). (#1920, #1921, #1923, #1926)
- **Clearer confirmations and status.** Clarified confirmed print starts in the Web UI guide and made Discord stale-prompt status truthful. (#1943, #1954)

## Fixes

- **Quieter multi-slot logs and single slot warnings.** Multi-slot failover watch logs are quieter, and slot check warnings are deduplicated per job so a restart or retry does not spam the channel. (#1892, #1893)

## Technical details and verification

- **CI, corpus, and docs automation:** Externalized the regression corpus to `print-handy-corpus`, added offline MakerWorld profile/plate replay and copies-to-Ready benchmark coverage, updated diagonal-turn and painted-fit timing checks, enabled exact-SHA promotion to `develop`, and dispatched docs auto-sync on `main` changes. (#1897, #1907, #1909, #1910, #1917, #1922, #1925, #1930, #1931, #1932, #1937, #1938, #1944, #1952, #1953, #1958, #1959, #1960, #1962, #1963)
- **What was not verified live:** No live printer, real camera failure corpus, live GPU inference (`openvino`/`cuda`), live OctoPrint/QIDI/OpenCreator hardware, or real-install `TIMING.jsonl` proof run was executed for this bump PR.

Merged PRs covered by this release range: #1246, #1779, #1893, #1894, #1897, #1900, #1907, #1909, #1910, #1912, #1914, #1916, #1917, #1918, #1919, #1920, #1921, #1922, #1923, #1925, #1926, #1927, #1928, #1929, #1930, #1931, #1932, #1933, #1934, #1935, #1936, #1937, #1939, #1942, #1943, #1944, #1948, #1950, #1952, #1953, #1954, #1955, #1956, #1958, #1959, #1960, #1963, #1964, #1968, #1974, #1975.
