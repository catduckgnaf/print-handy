# Repair a printer's hardware record without losing its slots

Each printer keeps one hardware record, `printer_hardware.json`, under its own folder in the state directory. A record that holds only `filament_slots` is valid filament inventory, but it is not proof that the printer can slice. Print Handy refuses to slice from it and names the missing facts.

The `repair` command supplies those facts without you editing JSON. It never writes until you add `--apply`.

## What it will and will not fill in

| Fact | Where it comes from |
| --- | --- |
| Nozzle diameter | Only what you give with `--nozzle`. Never a model default, another printer, or the configured size. |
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

These behaviors are covered by `tests/core/test_hardware_repair_2117.py`, which runs on temporary files with no network. Results are simulated, not physical observations. This page covers the first slice of [#2117](https://github.com/catduckgnaf/print-handy/issues/2117); readiness levels in setup, Discord and the Web UI, per-adapter calibration requirements and restart races are tracked there and are not delivered yet.
