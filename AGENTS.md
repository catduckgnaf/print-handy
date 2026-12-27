# Working on Print Handy (for coding agents)

Print Handy takes a model from chat or the Web UI, slices it, asks for approval, starts the print and watches it. It controls real printers, so a wrong change can damage hardware.

[CONTRIBUTING.md](CONTRIBUTING.md) is the full contribution policy. This page is the short version; where they differ, CONTRIBUTING.md and the workflows win.

## Where things are recorded

- User guides and settings: [docs/README.md](docs/README.md), [docs/SETTINGS.md](docs/SETTINGS.md)
- Which suite covers which subsystem: [tests/README.md](tests/README.md)
- Release procedure: [docs/history/RELEASE-CHECKLIST.md](docs/history/RELEASE-CHECKLIST.md)
- Exact CI steps: [.github/workflows](.github/workflows)
- Bugs and planned work: GitHub issues

Keep task lists, status updates and roadmaps out of this file.

## Where code goes

- `print_handy/bot/`: chat platforms, commands and plain-language routing
- `print_handy/intake/`, `jobs/`, `core/`: intake questions, job records, slicing and shared logic
- `print_handy/gcode/`: motion bounds and G-code verification
- `print_handy/launch/`: start gates and start paths
- `print_handy/runtime/`: listeners, monitors, print control and timelapse
- `print_handy/printers/<vendor>/`: printer profiles and adapters; [base.py](print_handy/printers/base.py) is the contract
- `print_handy/webui/`: Web UI pages and the HTTP API
- `native/bounds/`: optional Rust bounds parser; the Python version stays as the fallback and must agree with it
- `rig/`: simulated end-to-end rig, not part of the product

## Rules that must hold

- Never weaken bed-clear confirmation, idle and readiness checks, artifact verification, bed bounds or heater limits, and never relax one to make a test pass.
- A command acts only on the printer it names. Check a change against every printer family it touches, not only the one at hand.
- Web UI printer control routes stay off by default (`webui.controls_enabled`) and accept only requests with the `X-WebUI-Token` header.
- Keep secrets out of logs, replies and fixtures. Exports meant for public issues go through `print_handy/sanitize_logs.py`.
- Do not claim support that code and tests do not establish.
- Edit the source of generated files, then rerun the generator: `constraints.txt` (command in its header), `docs/CAPABILITY-MATRIX.md` (`scripts/capability_matrix.py`) and Bambu `hms_data.json` (`scripts/bambu-hms.py`).

## What a change must carry

- Bug fix: a regression test seen failing on the base commit.
- New command or subcommand: plain-language phrases and the fuzzy coverage entry. New commands and bot alerts also need Web UI chat parity.
- New or changed setting: defaults, environment form, Web UI catalog, consuming code, `docs/SETTINGS.md` and the Unraid template, or a stated reason for leaving one out.
- User-visible change: the matching page in `docs/`. Every page there must be linked from `docs/README.md`.
- Web UI change: screenshots at 375 px and 1440 px.

## Checks

The suite is Linux only and needs Python 3.12 or newer. In a virtual environment:

```bash
python -m pip install -c constraints.txt -e ".[test]"
python -m ruff check .
python -m pytest -q tests/<area>
python3 scripts/check_us_spelling.py --base origin/main
```

Run the tests for the area you changed and let CI run the full suite. Real slicer tests need OrcaSlicer and `PRINT_HANDY_REAL_SLICER=1`; they do not contact a printer.

Tests must stay offline: use fakes, recorded responses or the simulators, and never a real printer, Spoolman, chat account or production state. The suite fails any test that reaches a public address. The procedure in `scripts/hardware_smoke.py` is for a human operator, never for an agent.

An issue, a passing test or a merged PR does not authorize starting, stopping, heating or moving a printer.

## Pull requests and releases

- One topic per PR into `main`, using the template. `contribution-policy` checks its fields literally; run `scripts/check_contribution.py` on the description first.
- Use `Fixes #N` only when every checklist item on the issue is done. Otherwise write `Related`.
- Issues, PRs, comments and commit messages are public. Leave out local paths, host names, private addresses, account IDs and tokens. `scripts/check_public_text.py` checks this.
- End every agent-written commit with one `Co-Authored-By` trailer naming the system that wrote it.
- Merge only with green checks and an approving review on the current commit, and all conversations resolved.
- Report only the checks you ran, and separate offline, real-slicer and live-printer results.
- Do not bump the version, tag, publish an image or deploy unless the task is a release.

## Related repositories

- catduckgnaf/ha-print-handy: Home Assistant integration. It uses the Web UI API and supports older servers, so extend `/api/` routes without renaming or removing fields.
- catduckgnaf/print-handy-haos-addon: Home Assistant OS app built on the published image. Changes to the entrypoint, `/data` layout, `/healthz` or the `handy` user affect it.
- catduckgnaf/print-handy-docs: site generated from `docs/`. Edit the pages here, not there.
- catduckgnaf/print-handy-corpus: public regression models. Keep private or non-redistributable models out of both repositories.
- catduckgnaf/catduck-unraid-templates: published Unraid templates.
