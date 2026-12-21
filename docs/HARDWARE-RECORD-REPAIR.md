# Repair a printer's hardware record without losing its slots

Each printer keeps one hardware record, `printer_hardware.json`, under its own folder in the state directory. A record that holds only `filament_slots` is valid filament inventory, but it is not proof that the printer can slice. Print Handy refuses to slice from it and names the missing facts.

The `repair` command supplies those facts without you editing JSON. It never writes until you add `--apply`.

## What it will and will not fill in

| Fact | Where it comes from |
| --- | --- |
| Nozzle diameter | What you give with `--nozzle`, or with `--from-printer` what this printer's own Moonraker reports for every tool (`extruder`, `extruder1`, ...), recorded as source `printer`. Tools that report different sizes are refused. Never a model default, another printer, or the configured size. If you give both and they disagree, nothing is written. |
| Nozzle type | Only what you give with `--nozzle-type`. `stock` is refused because it does not say which nozzle is fitted. |
| Bed size and print height | What you give with `--bed` and `--height`, otherwise this printer's own settings, recorded as source `settings`. |
| Moonraker URL | This printer's own settings view, recorded as source `settings`; never another printer's URL. |
| Klipper axis limits | `--from-printer` reads this printer's own Klipper `stepper_x`, `stepper_y` and `stepper_z` position bounds through Moonraker, recorded as source `printer`. |
| Z offset, mesh calibration and pressure advance | Never copied from another printer or inferred. |

Every fact written by a repair is listed in `fact_provenance` with its source and time. A value you supply that disagrees with one already recorded is reported as a conflict and not applied. Add `--replace` to overwrite it on purpose.

## Steps

Preview (writes nothing):

```
python3 -m print_handy.core.printer_state repair --printer PRINTER_ID --nozzle 0.4 --nozzle-type brass
```

The preview lists what would change, which slot assignments are kept, any conflict, and anything still missing with the option that supplies it. Apply it:

```
python3 -m print_handy.core.printer_state repair --printer PRINTER_ID --nozzle 0.4 --nozzle-type brass --apply
```

On a Moonraker printer, read the diameter from the printer instead of typing it. Every tool must report the same size; the nozzle type (material) still comes from you:

```
python3 -m print_handy.core.printer_state repair --printer PRINTER_ID --from-printer --nozzle-type hardened_steel --apply
```

When slicing stops because the record has no nozzle diameter, Discord and the Web UI offer the same readback as one button, **Yes, read it from the printer: slice**. It records the diameter through this repair (backup, provenance `printer`, slots kept) and slices again. A recorded diameter that disagrees with the printer is not overwritten; the reply names the `--replace` command.

## See what is missing

Readiness shows six levels apart, so a slots-only record is never mistaken for a printer that can slice: registered, connection, hardware record, slice ready, live start ready, confirmed execution. Slice ready lists the mandatory facts (nozzle diameter, nozzle type, bed size, print height, plus the hardware-record connection fields required by that adapter, including Moonraker URL and Klipper axis limits where applicable), where each came from, and for each one that is missing the exact repair command that supplies it. Live start ready and confirmed execution are shown as not checked: this view never contacts a printer and never claims a print. The one thing live start ready does report is a start that was sent and never confirmed, read from this install's own launch record: while the printer listener can still settle it, the level says it is waiting; once it has outlived `listener.start_claim_ttl_s` (at least 10 minutes), the level needs attention, names the file and when it was sent, and gives the two `model_job reconcile-launch --printer PRINTER_ID` commands (`--started` or `--not-started`) that settle it after you have checked the printer. Until it is settled, every new start on that printer is refused. Connection says only whether an address is configured. Nothing here writes.

| Where | How |
| --- | --- |
| Terminal | `python3 -m print_handy.core.printer_state readiness [--printer PRINTER_ID]` (exit 0 when every printer shown can slice, 2 otherwise) |
| Discord and other chat | `/print-handy readiness [printer id]` |
| Web UI | The Printers page: a Readiness block on each printer card, open while the printer cannot slice or a held start is blocking new prints |
| Setup | The setup wizard, chat setup and chat add-printer end by naming this check and the nozzle repair |

All four print the same commands. Each is a preview; add `--apply` to write it.

Undo the last repair:

```
python3 -m print_handy.core.printer_state repair --printer PRINTER_ID --rollback
```

Leave out `--printer` for the default printer. The exit code is 0 when the record is slice ready and 2 when something is still missing or in conflict.

## Calibration requirements per adapter

Calibration never blocks slicing and is never copied between printers. Each adapter declares what it needs known about a printer's calibration as a fact with a source (`print_handy/printers/calibration_requirements.py`). A requirement holds no value: no Z offset, tool offset, mesh or nozzle size. It is checked only against that printer's own hardware record, and when the record cannot evidence it the status is `unknown`. The repair preview prints one `calibration:` line per requirement.

| Adapter | Requirement | Who enforces it | Source |
| --- | --- | --- | --- |
| Flashforge AD5X (ZMod, native screen) | Verified Z offset authority: an operator-confirmed native baseline, or a verified screenless offset | Print Handy, against the record, before launch | `printer_state.offset_authority_problems`, [CALIBRATION.md](CALIBRATION.md) |
| Snapmaker U1 | Unknown. No U1 calibration requirement is sourced in this repository, so none is stated and none is borrowed from the AD5X | Not stated | `printers/snapmaker/facts.py` holds no calibration fact |
| Flashforge Creator 5 and Pro on Reforge | Every used tool calibrated and the station Z set | The printer's firmware; Print Handy reads `calibrated_tools` and `station_z` at print start | `printers/flashforge_reforge/adapter.py`, [REFORGE.md](REFORGE.md) |
| Bambu Lab and Elegoo SDCP printers | Printer-owned: Print Handy sends every calibration flag off and neither runs, requires nor records one | The printer | `printers/bambulab/client.py`, `printers/elegoo_sdcp/client.py` |
| Every other adapter | Undeclared, reported `unknown` | Not stated | none |

Statuses: `ok` (the record evidences it), `unknown` (it does not), `not_tracked` (Print Handy leaves it to the printer). None of them is a slicing refusal. The statements come from the code and documents named above and are not verified on hardware. An adapter's requirement changes only when a source is added for it: nothing is inferred from another model, a default or a similar printer, so a model gains a requirement through its own adapter, with its own source and test.

## Safety properties

- The candidate record is built and checked in memory first. A refusal writes nothing.
- The original bytes are saved as `printer_hardware.json.pre-repair`, the facts written are listed in `printer_hardware.json.pre-repair.meta`, and a journal is written before the one atomic replace. The whole repair runs under the same lock spool sync and the listener use.
- Repeating the same repair changes nothing.
- If a repair is interrupted, the journal remains. The next preview says so. Repeat the repair to finish it, or run `--rollback` to restore the saved record.
- `--rollback` restores the saved original bytes when the record is still exactly what the repair wrote. If a slot assignment changed after the repair, it instead reverts only the facts the repair wrote (back to their earlier value and provenance) and keeps the later changes. A fact you changed again after the repair is left alone and listed as not reverted. A repair that created the record removes it.
- A record that is not readable JSON is refused. `--accept-unreadable` builds a new record from the facts you supply; the unreadable original is kept for `--rollback`.
- Slot assignments, history and other printers' records are never changed. The old `ifs_slots` key is renamed to `filament_slots` with its contents intact.

## Evidence

These behaviors are covered by `tests/core/test_hardware_repair_2117.py`, `tests/core/test_printer_readback_2117.py`, `tests/core/test_calibration_requirements_2117.py` and `tests/core/test_readiness_levels_2117.py`, and the legacy single-printer migration paths (adding a printer to an install that still uses the single-printer settings, clean AD5X and U1 installs, adding a U1 to an existing AD5X, fresh versus repaired records across adapters) by `tests/core/test_legacy_migration_2117.py`. They run on temporary files with no network (the Moonraker readback is simulated). Results are simulated, not physical observations. Per-adapter calibration requirements and calibration (Z offset) for native-screen printers are reported but never block slicing. Per-tool nozzle sizes are phase 2 ([#2118](https://github.com/catduckgnaf/print-handy/issues/2118)).
