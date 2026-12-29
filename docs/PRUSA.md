# Prusa printers (PrusaLink LAN; MK4S, CORE One, XL, MINI+)

[Documentation home](README.md) · [Printer profiles](PRINTER-PROFILES.md)

Prusa's current Buddy-firmware printers work through **PrusaLink**, the HTTP API on the printer itself: no PrusaConnect account, no OctoPrint in between. The LAN client and slicing pass offline tests against fake transports. No real Prusa has printed through it yet, so treat your first print as the test and stay near the stop button.

| Model | Key | Bed (mm) | Height | Notes |
|---|---|---|---|---|
| MK4S | `prusa.mk4s` | 250 × 210 | 220 | Single tool |
| CORE One | `prusa.coreone` | 250 × 220 | 270 | Enclosed CoreXY; chamber not driven |
| XL (5-tool) | `prusa.xl` | 360 × 360 | 360 | Five toolheads, driven as a multi-tool model (T0–T4; see below) |
| MINI+ | `prusa.miniplus` | 180 × 180 | 180 | Runs Orca's MINI profiles (`printer_model` is `Prusa MINI`) |

Select one with `printer.model: prusa.mk4s` (etc.). The MK3.9S/MK3.5S upgrade paths and the CORE One L are follow-up profiles: same vendor and client, added once their Orca identities are pinned.

## Set up the profiles

Print Handy ships no Prusa slicer profiles (OrcaSlicer's Prusa profiles are AGPL-3.0). Generate them from your own OrcaSlicer v2.5.5 installation (the shipped slicer; the 2.5 line; v2.5.5 records vendor profiles 02.04.00.26 and adds identities for the supported models):

```bash
python3 scripts/prusa-templates.py --printer mk4s --resources <OrcaSlicer resources folder>
```

The resources folder holds `profiles/Prusa.json` and `profiles/Prusa/`, or, OrcaSlicer 2.5 and later, the packed preset cache `profiles/Prusa.opc` on its own; the command reads either. It resolves the profiles' `inherits`/`include` chains and refuses unless they hash to a checked identity recorded in `print_handy/printers/prusa/facts.py` (OrcaSlicer 2.4.2, Prusa vendor profiles `02.04.00.03`; OrcaSlicer v2.5.0-alpha, `02.04.00.17`, and OrcaSlicer v2.5.0-beta, `02.04.00.17`, and OrcaSlicer v2.5.0, `02.04.00.18`, and OrcaSlicer v2.5.1, `02.04.00.19`, and OrcaSlicer v2.5.2, `02.04.00.20`, and OrcaSlicer v2.5.3, `02.04.00.21`, and OrcaSlicer v2.5.4, `02.04.00.24`, and OrcaSlicer v2.5.5, `02.04.00.26`, each from its tree or its packed cache, each packaging has its own identity), then writes them into `<state>/orca-profiles/prusa_<model>/`, never into the checkout. One 2.5 change to know: upstream renamed the whole `Prusa Generic …` filament family to `Generic … @Prusa …`, and the checked default filaments follow the new names, so generate Prusa templates from a 2.5 install (2.5.0-alpha, 2.5.0-beta, 2.5.0, 2.5.1, 2.5.2, 2.5.3, 2.5.4 or 2.5.5), a folder generated from 2.4.2 keeps verifying, but its profile names no longer resolve in a 2.4.2 tree. Prusa's machine profiles store start/end G-code as a list of lines; the generated templates join them into the string form every other vendor uses (the stored upstream copies keep the vendor's form, so the identity check is unaffected). Missing, edited or unrecognised profiles fail closed, exactly as for Bambu Lab.

## PrusaLink (opt-in)

Off by default. To enable status, and, separately, printing, set the printer's address:

```yaml
prusa:
  link_host: 192.168.1.70        # the printer's LAN address (plain host, no scheme or port)
  api_key_env: PRUSA_LINK_API_KEY  # the default; names an environment variable
```

Put the PrusaLink API key (shown on the printer under Settings → Network → PrusaLink) in the environment variable that `api_key_env` names. The key is never a config value and never logged; the log redactor covers `*_KEY` names. The client sends it as the `X-Api-Key` header and answers a Digest challenge as user `maker` with the same key, the two forms PrusaLink accepts.

With the host set, the health check reads one status snapshot (state, job, progress, temperatures). Printing additionally requires opting in, like Bambu Lab:

```yaml
delivery:
  methods: [printer, discord]
```

The print path then runs the usual sequence: readiness from a live snapshot → offline G-code verification (right model, tools within the model's toolheads, temperatures within the model's published limits, no foreign start code) → launch lease → bed-clear approval inside the lease → a second snapshot → upload (`PUT /api/v1/files/<storage>/<file>`, USB storage preferred, with the size read back and required to match before anything starts) → start (`POST` on the uploaded file) → confirmation from a fresh snapshot. An unconfirmed start is recorded as uncertain and is never resubmitted. Pause/resume/stop map to `PUT /api/v1/job/<id>/pause`, `PUT .../resume` and `DELETE /api/v1/job/<id>`.

Both `.gcode` and the binary `.bgcode` form are accepted file types; what OrcaSlicer produces here is `.gcode`. `services.moonraker_url` and `services.octoprint_url` must stay empty for a Prusa model; settings refuse to load otherwise.

A PrusaLink polling listener (`family_event_listener`) posts start, pause and completion for prints started outside Print Handy; a print Print Handy launches is followed by its launched-print monitor (the same pattern as the Bambu, stock Flashforge and OctoPrint families). When the print ends, the monitor makes the completion post. If `[timelapse] capture_enabled` is on and the printer registers a camera with PrusaLink (`GET /api/v1/cameras`, a camera attached to the printer, such as a USB camera or the CORE One's built-in camera), the monitor captures stills from that camera during the print (`GET /api/v1/cameras/<id>/snap`, PNG stills transcoded to JPEG frames) and attaches the assembled timelapse, encoded and sized to the chat platform's upload limit exactly like every other family's, to the completion post. A printer or firmware with no camera registered gets the completion post without a video, and the log says why; capture trouble never delays or loses the completion post. The monitor runs inside the process that launched the print and is not restarted if that process restarts mid-print. The camera endpoints are from Prusa's published PrusaLink specification and, like everything else in this document, are **not verified on a live Prusa printer**.

In the combined Docker container the supervisor honors that: for a Prusa model it starts the PrusaLink polling listener instead of the Moonraker listener, and the healthcheck requires that listener's heartbeat, see [Which processes run](DOCKER.md#which-processes-run).

## The XL's toolheads

The XL is a **multi-tool** model, like the Flashforge Creator pair: a job's colors are answered per toolhead, each toolhead binds its own Spoolman spool, and the file is sliced with one filament profile per toolhead through the XL's own 5-extruder profiles. Slicer tool *i* always prints with toolhead *i* (T0–T4); the mapping is identity-only, and a remap or a sixth tool is refused with the reason named. PrusaLink starts a file and takes no tool parameter, so tool changes are the sliced file's own `T` lines, executed by the firmware; the offline guard accepts T0–T4 for the XL and still refuses a tool beyond its toolheads (and still refuses any `T1`+ for the other, single-tool Prusa models). Split (non-merged) plates stay refused, as on the Creator pair: they are IFS-shaped.

One limit is Prusa's, not Print Handy's: the published PrusaLink API reports a single nozzle temperature and no per-toolhead state (evidence on #670), so readiness and status for the XL are printer-level; there are no per-toolhead temperature or loaded-filament checks, and none are invented. The file itself is fully verified offline before upload, and the firmware cross-checks each used tool's nozzle at print start via the file's own `M862.1` lines.

## Audited Buddy firmware

Print Handy's PrusaLink contracts were last audited against **Buddy firmware 9.2.0** (released 2026-12-17, [#2264](https://github.com/catduckgnaf/print-handy/issues/2264)), the first release for all four supported lines since 8.0.3. The audit read the release notes for 9.0.0 and 9.1.0 (INDX printers only, folded into 9.2.0 for the rest) and 9.2.0, and compared the PrusaLink sources in Prusa's firmware repository between the `v8.0.3` and `v9.2.0` tags. The recorded baselines are in [firmware-baselines.toml](firmware-baselines.toml). Nothing here was checked on a printer.

| Buddy 9.2.0 change | Print Handy surface | Verdict |
| --- | --- | --- |
| PrusaLink sources: the v1 request routing, the status answer and the job answer are identical between the tags, and the printer state mapping gains the XL chamber heater test and new warnings without a new state name | `GET /api/v1/info`, `/status`, `/job`, the job pause, resume and stop calls, the printer states Print Handy maps | No action. |
| Upload and file download resolve the storage from the path instead of assuming USB; `GET /api/v1/storage` lists a second writable storage, `internal`, on builds with internal flash (the iX only) | Storage choice and `PUT /api/v1/files/<storage>/<file>` | No action. MK4S, CORE One, XL and MINI+ still list the single `usb` storage. A test now pins that USB stays the upload target when a second writable storage is listed, in the path form the firmware reports (`/usb/`). |
| Faster PrusaLink uploads over an unreliable network | Upload, and the size read-back that verifies it | No action. Transport-level; the request and response are the same. |
| Security fixes for Wi-Fi, Prusa Connect, PrusaLink and USB drives | The PrusaLink client | No action. Print Handy sends well-formed requests; no request or response shape changed. |
| Malformed `M862.3`, `M331`, `M332` and `M334` lines are ignored instead of stopping the printer | Sliced G-code | No action. OrcaSlicer's Prusa start code does carry `M862.3`, in the quoted form (`M862.3 P "XL"`), which both releases read the same way; only a `P` without a model name is newly skipped. It carries no `M331`, `M332` or `M334`. |
| G-code sliced for another printer is reported as made for a different printer (new CORE One L+ INDX model) | The offline `printer_model` check before upload | No action. Print Handy already refuses a file sliced for another model before it is uploaded. The INDX and CORE One L models are not supported lines. |
| XL+ Active Heater: chamber heating to 60 °C, a `M862.6` chamber heater feature check, and a Chamber Heater Test that must pass before the selftest counts as complete | XL profile, readiness | No action. OrcaSlicer's XL start code has no `M141` or `M191` and asks for `M862.6` "Input shaper" only, so the new check never applies. Needs a live printer: what PrusaLink reports for a start on an XL+ whose Chamber Heater Test has not passed. |
| `M141 S0` clears the chamber target before any other check, and `M191` stops waiting when a fault holds the chamber heater | CORE One start code from OrcaSlicer (`M141`, and `M191` when the filament sets a chamber temperature) | No action. The fault case needs the XL chamber heater; on the CORE One the wait rules are the same as in 8.0.3. |
| `M106 P3` sets a minimum enclosure fan speed on the XL; `M92` survives homing; `M997` without a file name restarts into the updater | Sliced G-code | No action. OrcaSlicer's start code for the four supported lines carries none of these. |
| A print paused or changing filament near the top of the Z axis no longer resumes lower; a power outage during a runout no longer resumes without filament; the door opening during a pause no longer crashes (CORE One) | Pause and resume through `PUT /api/v1/job/<id>/pause` and `/resume` | No action. Printer-side fixes behind the same calls. |
| CORE One homing calibration fix (#5520), phase stepping and Wi-Fi fixes on the XL, OpenPrintTag fixes, chamber filtration kept on mid-print | None | No action. |
| Printer Functions menu, display brightness and dimming, renamed lights settings, new log file names | None | No action. On-printer settings; PrusaLink does not expose them and Print Handy does not read them. |
| Prusa Connect: faster transfers, plain G-code starts before the download finishes | None | No action. Print Handy is LAN only. |

## What is not supported

- PrusaConnect cloud (any model), LAN only, the same decision as Bambu Lab in #187.
- MMU slicing, and multi-tool slicing on the single-tool models (MK4S, CORE One, MINI+): jobs there are single-tool; a `T1`+ tool change in a file is refused by the guard. The XL is the exception, see above.
- Input Shaper tuning, chamber control, live camera streaming, firmware updates. (Timelapse stills from a PrusaLink-registered camera are supported, see above.)
- Any claim of a successful print on real hardware.
