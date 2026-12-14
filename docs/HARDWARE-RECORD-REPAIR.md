# Repair a printer's hardware record without losing its slots

Each printer keeps one hardware record, `printer_hardware.json`, under its own folder in the state directory. A record that holds only `filament_slots` is valid filament inventory, but it is not proof that the printer can slice. Print Handy refuses to slice from it and names the missing facts.

The `repair` command supplies those facts without you editing JSON. It never writes until you add `--apply`.

## What it will and will not fill in

| Fact | Where it comes from |
| --- | --- |
| Nozzle diameter | What you give with `--nozzle`, or with `--from-printer` what this printer's own Moonraker reports for every tool (`extruder`, `extruder1`, ...), recorded as source `printer`. Tools that report different sizes are refused. Never a model default, another printer, or the configured size. If you give both and they disagree, nothing is written. |
| Nozzle type | Only what you give with `--nozzle-type`. `stock` is refused because it does not say which nozzle is fitted. |
| Bed size and print height | What you give with `--bed` and `--height`, otherwise this printer's own settings, recorded as source `settings`. |
| Z offset and mesh calibration | Never copied. A printer with a native screen reports calibration as unknown until you measure and record it. |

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

Readiness shows six levels apart, so a slots-only record is never mistaken for a printer that can slice: registered, connection, hardware record, slice ready, live start ready, confirmed execution. Slice ready lists the four mandatory facts (nozzle diameter, nozzle type, bed size, print height), where each came from, and for each one that is missing the exact repair command that supplies it. Live start ready and confirmed execution are shown as not checked: this view never contacts a printer and never claims a print. Connection says only whether an address is configured. Nothing here writes.

| Where | How |
| --- | --- |
| Terminal | `python3 -m print_handy.core.printer_state readiness [--printer PRINTER_ID]` (exit 0 when every printer shown can slice, 2 otherwise) |
| Discord and other chat | `/print-handy readiness [printer id]` |
| Web UI | The Printers page: a Readiness block on each printer card, open while the printer cannot slice |
| Setup | The setup wizard, chat setup and chat add-printer end by naming this check and the nozzle repair |

All four print the same commands. Each is a preview; add `--apply` to write it.

Undo the last repair:

```
python3 -m print_handy.core.printer_state repair --printer PRINTER_ID --rollback
```

Leave out `--printer` for the default printer. The exit code is 0 when the record is slice ready and 2 when something is still missing or in conflict.

## Safety properties

- The candidate record is built and checked in memory first. A refusal writes nothing.
- The original bytes are saved as `printer_hardware.json.pre-repair`, the facts written are listed in `printer_hardware.json.pre-repair.meta`, and a journal is written before the one atomic replace. The whole repair runs under the same lock spool sync and the listener use.
- Repeating the same repair changes nothing.
- If a repair is interrupted, the journal remains. The next preview says so. Repeat the repair to finish it, or run `--rollback` to restore the saved record.
- `--rollback` restores the saved original bytes when the record is still exactly what the repair wrote. If a slot assignment changed after the repair, it instead reverts only the facts the repair wrote (back to their earlier value and provenance) and keeps the later changes. A fact you changed again after the repair is left alone and listed as not reverted. A repair that created the record removes it.
- A record that is not readable JSON is refused. `--accept-unreadable` builds a new record from the facts you supply; the unreadable original is kept for `--rollback`.
- Slot assignments, history and other printers' records are never changed. The old `ifs_slots` key is renamed to `filament_slots` with its contents intact.

## Evidence

These behaviors are covered by `tests/core/test_hardware_repair_2117.py`, `tests/core/test_printer_readback_2117.py` and `tests/core/test_readiness_levels_2117.py`, and the legacy single-printer migration paths (adding a printer to an install that still uses the single-printer settings, clean AD5X and U1 installs, adding a U1 to an existing AD5X, fresh versus repaired records across adapters) by `tests/core/test_legacy_migration_2117.py`. They run on temporary files with no network (the Moonraker readback is simulated). Results are simulated, not physical observations. Calibration (Z offset) is reported for native-screen printers but never blocks slicing. Per-tool nozzle sizes are phase 2 ([#2118](https://github.com/catduckgnaf/print-handy/issues/2118)).
