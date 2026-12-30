# Slicer warnings and the support question

[Documentation home](README.md)

After every successful Orca slice, Print Handy reads the slicer's `result.json` (`warnings[]` and `sliced_plates[].warning_message`) and sorts each warning.

## Support finding and intake pre-check

Print Handy performs speculative background slicing and geometry clearance analysis from intake. When OrcaSlicer detects floating regions or cantilevers, or when geometry analysis detects insufficient support clearance (under 1.0 mm gap across 500 mm2 or more, or along a narrow span) or ineffective modeled supports, the summary before bed-clear presents the choices directly:

- **Slice and print with supports (recommended)**: uses the printer profile's auto tree supports.
- **Slice and print without supports**: prints the un-supported slice as authored.
- **Extend underside to plate**: for low-gap undersides that face the plate, extends downward vertices to the build plate so the gap is eliminated while preserving materials and colors. The prompt states the measured volume this adds; build-item and component transforms are honored when the vertices are extended.
- **Flatten (sink) to plate**: sinks the model through the plate by the gap height. The prompt states the measured volume that ends up below the plate and is clipped.
- **Reorient (lay flat)**: records a rotation that puts the largest face on the plate, with no supports value attached, and clears the recorded support decision, so the post-rotation slice evaluates the support question freshly. When the model already lies on its largest face (the turn would be within half a degree of no turn), the reply says so, nothing is recorded, and the button is not offered again for that upload; after a real reorientation the button is not offered again either, since pressing it twice gives the same pose. A multicolor model turns as one piece: every part rotates together and keeps its place on the others (letters stay on their plaque), and it still prints on one multicolor plate.
- **Print anyway, accept the risk**: the explicit waiver for a low-clearance finding. It prints only where print delivery is on, like every print button; with printing off it reads **Slice anyway (accept the risk)** and slices without starting. Extend and sink are not offered on a turned job (they edit the authored mesh), and Reorient is not offered over a fit turn, on split or rearranged plans, or with several copies.

A measured low gap and the slicer's floating-region warning are separate findings. When the gap faces the plate and a repair applies, the Ready question names the measured gap on its own line, says supports cannot reach it, and leads with **Extend underside to plate** and **Flatten (sink) to plate** as the recommended actions. If Orca also reported floating regions, the with-supports line says supports help those regions only and are not recommended for the gap. Nothing here is AI: the same deterministic rules decide both the Ready buttons and the post-slice buttons.

The Ready question keeps the time and filament estimates for both options. When the with-supports preview has been checked, it also reports verified coverage, gaps, or that coverage could not be verified. The later check may reuse only a verified result for identical finalized G-code and matching geometry and mapping inputs. A gap still requires the ordinary warning and decision; a changed slice, repair, or unverified result is checked again.

If you pick supports anyway, the post-slice gate that follows (low gap still open, or the coverage check failed) shows the same repair buttons next to **Print anyway** and **Cancel**, in the same intake. A repair writes a copy of the model (the original is kept), keeps your selected filament and source, re-slices the copy, and runs the clearance and support coverage checks again. It does not waive a separate coverage failure, does not grant approval, and does not start anything: the ordinary start question still follows, and Print anyway stays the only waiver. Over another part, on a turned job, or on a job built from several files, no repair is offered and the gate is unchanged.

When the only evidence is a low-clearance underside (no slicer floating-region finding), supports cannot reach the gap, so the with-supports option is labeled "not recommended" (its button reads "Print with supports (not recommended)") and the without-supports option is listed first instead.

The question ends with the target nozzle and bed temperatures, read from the sliced file, and "Pressing a print button confirms the bed is clear." The buttons no longer each say "(bed is clear)", so a recommendation fits on the button itself: **Print with supports (recommended)**. Pressing any print button is still the bed-clear confirmation.

Discord and Telegram buttons show a short form of the longest choices, so a phone shows them whole: **Print now** is "Slice and print now", **One color for all** is "One color for everything". Matrix and web chat show the full text, and a typed answer may use either.

Both slice variants run speculatively in the background when flagged. Because the operator makes the choice and confirms the bed is clear in one press, the print starts immediately with the chosen slice and no second question interrupts the start. The post-slice dialog remains only as a fallback for un-prechecked cache misses and never asks twice for the same recipe.

The intake's **Preparing to start** message names the build plate and the source of the bed temperature saved with the selected slice. Older slices may show **unknown plate** or **not recorded** rather than guessing from the current printer settings.

## Phase 2 hardening

- A fit-flow rotation's "no supports" is an estimate, not an answer. When a model is turned or stood on another face to fit, the offered row carries the overhang estimate it was measured with; a row whose button said "+ supports" is the operator's approval, but a supports-off estimate is recorded with `supports_source: fit_estimate`. The slice still runs with supports off, as the fit was verified, and a floating cantilever or floating region the slicer then reports still asks the support question; the operator's answer replaces the estimate on every slicing path. Before this, a part stood on end printed a cantilever with supports off and nobody asked.
- A sloped wall that roots into the shelf below it is not a floating underside: a sloped face (downward normal within 55 degrees of vertical, not near-horizontal) whose sub-1.0 mm clearance strip is narrower than 2.0 mm and touches a zero-clearance anchor edge is recorded as a `sloped_wedge_root` region and does not make the model risky. The strip's width is measured across the slope, so a bottom chamfer that follows a part's whole outline counts too.
- A gap at the plate no taller than the first layer height the job slices with (the designer's first layer when the project sets one inside the nozzle's range, else the nozzle's tuned 0.24 mm for a 0.4 mm nozzle) is read as contact. Over another part a gap is never contact: the squish only closes it at the plate, not as a low-clearance gap: the first layer is squished into it, so the underside prints as resting on what is below it. Such a gap never makes the model risky, never marks the supports option "not recommended", never asks for Print anyway after slicing, and never suggests extend or sink. A slope that rises from such a gap is treated like a wedge rooting into contact. Gaps from the first layer height up to 1.0 mm are unchanged.
- A designed overhang is not a low-clearance finding (#1373). When the underside sits over the **same part** (one stacked scale or step over the next, inside one mesh) and the designer's project 3MF prints with supports off (`enable_support = 0` in `Metadata/project_settings.config`), the region is recorded as `designed_overhang`: it never makes the model risky, is never a coverage target, and never asks about supports, extend, sink or Print anyway. The same gap over a **different** part, or in a file that says nothing about supports (an STL, a plain 3MF), keeps the usual screening, and its line now says "its own surface below" instead of "the part below" when the surface is the same mesh.
- "Without supports" is always a slice made without supports. The first background slice runs before any choice, so a designer project with supports on (or painted support enforcers) slices with them; choosing "without supports" then re-slices instead of reusing that artifact (#1373).
- The with-supports option shows its own time and filament before it can be chosen: the Ready question waits for the first slice's verdict and then for the speculative supports slice (up to two minutes each), with a Stop button. A comparison slice still running after that says so, and choosing it waits for it. A trial slice that ends without numbers says so instead of "slicing...".
- Choosing "with supports" does **not** waive a low-clearance finding (a gap under 1.0 mm). Supports cannot fit into such a gap, so that choice is satisfied only by a verified geometry repair (extend, sink, reorient) or by choosing **Print anyway** explicitly, and it must additionally pass post-slice toolpath coverage verification for every flagged region before the print starts. Choosing "without supports" is the operator's explicit as-authored decision after seeing the findings and is recorded as such (`via = without_supports`).
- Geometry analysis also emits `supportable_overhang` regions (clearance at least 1.0 mm, area at least 500 mm2 or span at least 15 mm). They are not risky at pre-check; when the job is sliced with supports they are the required targets for the coverage check: 100% of the 3 mm cells the region's underside footprint covers (its bounding box when no footprint was recorded) must be crossed by a `;TYPE:Support` / `;TYPE:Support interface` toolpath (for tree supports, `Support interface` only, when the file has any) at a height that can hold that underside up. When slicing centered, scaled or rearranged the model, the regions are first mapped into the sliced coordinate system from the model's overall bounds in both systems. When the coverage check fails, the question names the part and roughly how high the overhang is, and says what **Print anyway** and **Cancel** each do; the measurement stays in the intake receipt (`support_coverage`). Known limit: when Orca rearranges a multi-part plate and the slice carries no object labels (the AD5X template has `gcode_label_objects` off), the regions are mapped from the whole plate's bounds, so a part Orca moved can be checked in the wrong place and fail even though it is supported (#1612).
- A single mesh can bake its support pillars into the part itself, leaving no named support object to detect. When one mesh's downward overhang area is at least five times its bed-contact area (and at least 500 mm2), the analysis names it as a single-mesh cantilever warning. If Orca warns about floating regions or a cantilever and the operator chooses to print without supports, the job records an explicit `UNSUPPORTED_CANTILEVER_OVERRIDE` bound to the warning text and the source hash.
- A single-object 3MF without material attributes (`pid`/`pindex`, as OpenSCAD exports) is treated exactly like a single-part STL across clearance analysis, single-color slot binding and post-slice verification; STL sources get the same clearance analysis as 3MF sources.
- Cancelling at the post-slice support prompt cancels the start, not the slice: once a slice is referenced by `JOB.json` and the intake receipt, its files stay on disk with status `SLICED_NOT_STARTED`.
- Uploading an already-sliced `.gcode.3mf` package is refused with that explanation; it is not reported as a corrupt 3MF structure.

## Filament warnings (print anyway)

No filament condition blocks a print. A filament finding stops the slice once with the warnings listed, and **Print anyway (accept the filament warnings)** records an acceptance bound to those exact warning texts, the source file and the selected plates. The acceptance covers one slicing run: a reslice asks again. Findings include unknown or disagreeing per-plate filament usage, damaged usage records in the source, and three cases that print from a named fallback slot:

- **A used filament with no slot chosen** prints from the slot already chosen for that same source filament, otherwise the slot chosen for the first part on that plate, otherwise the fallback slot below.
- **A slot number past the printer's slots** (for example slot 6 on a four-slot AD5X) prints from the fallback slot.
- **Color choices never made** print every part in one color from the fallback slot, the same as choosing one color for everything.

The fallback slot is the printer's active slot when the printer record names one that is loaded, otherwise its first loaded slot. With no loaded-slot information at all it is slot 1, and the warning says so. The warning always names the slot. The substitution is made before slicing, so the G-code only uses slots the printer has and goes through the same bounds and slot checks as any other print. The job keeps the color choices you made; the slots the print used are recorded with the sliced file.

## Material warnings at print start (print as sliced)

The same ruling holds when a print starts: no material condition hard-blocks it (#1336). When the start finds one of the conditions below and nothing else is wrong, nothing is uploaded and the chat asks once, on every transport (Discord, Telegram, Matrix and the Web UI chat), for the intake start, `/print-next`, `/print-again` (reprints and copies 2 and later) and the Discord plate and Retry buttons:

- **Reslice for the loaded material** (the first button and the safe answer): nothing starts; send the model or link again and it is sliced for what is loaded now.
- **Print as sliced**: the start runs again with your answer for this exact G-code only.
- **Cancel**.

The conditions, each named with its consequence in the question:

- **Sliced for one material, another loaded** (for example a PETG file with PLA loaded), on every printer family. Printing it as sliced heats to the G-code's own temperatures, the ones for the material it was sliced for, never the loaded spool's.
- **Abrasive filament on a brass or other soft nozzle** (carbon fiber, glass fiber, glow, wood, metal fill). The warning says plainly that this filament will wear out the nozzle.
- **A material the printer maker does not recommend** for the printer (Bambu Lab's list).
- **A Bambu AMS with no tray holding the required material**: the warning names the tray that would be used, and Print as sliced uses it for this start.
- **An AD5X slot screen label of another material family** than the job selected (a family match such as PLA for PLA+, or SILK for Silk PLA, is not a difference).

What an acceptance never does:

- It never waives a mechanical limit. The axis bounds and the heater maxima are checked on every accepted start, as on a yolo start; a file over the maximum still refuses.
- It never carries over. It is bound to the SHA-256 of the exact G-code it was given for and to the materials it names, and it lasts one start: another file, another mismatch, a later copy, a reprint or a Retry asks again.
- It never skips the nozzle check. An accepted start checks the loaded material against the fitted nozzle and shows the result; abrasive filament on a brass nozzle is its own warning, accepted on its own.

A refusal that names a material warning beside a real fault (a wrong nozzle size, for example) offers no Print as sliced: fix the fault first.

Two more material conditions join the slicing round described above (**Print anyway (accept the filament warnings)**), so they are answered on every surface that already answers filament warnings:

- **The job's saved slot selection no longer matches the slot**: "slot N now holds <current>; the job chose <saved>". Accepting slices the job for what the slot holds now (the job's selection moves to the slot's current spool).
- **Abrasive filament on a brass or other soft nozzle** at slicing time, with the same plain wording.

A remap to a slot holding another material (`model_job remap-slot` or `print-now --remap-slot`) warns the same way, and accepting it (`--accept-material-mismatch`) reslices the job for that slot: re-finalizing the old G-code would keep the sliced material's temperatures. A file with no single-plate job to reslice from is refused with that reason.

A slot spool swapped since slicing (same material family) is asked in chat as **Use the loaded spool**, which passes `--accept-spool-change` for that start.

A Spoolman spool that is archived or records another material than the slot record is a plain warning at start (usage may be charged to the wrong spool until Spoolman is corrected); the print uses the slot record.

From the command line, `model_job print-now` (and `--reprint`) takes `--accept-material-mismatch` to print as sliced through every material warning of that run. A chat answer passes the exact warnings with `--accept-material KEY` (the `[accept KEY]` the refusal printed) and `--accept-material-sha256` for the G-code it was given for.

### Not enough filament on a slot (print anyway)

Before anything is uploaded, a Klipper start (the AD5X and other Moonraker printers) compares the grams the G-code says each slot feeds with what that slot's spool has left: Spoolman's remaining weight, else the slot record's. Every slot the print uses is checked, not only the first, and tools that share a slot add up. When a spool has less than the print needs, the same question as above asks, on the same transports and flows, with two buttons:

- **Print anyway**: the start runs again with your answer for this exact G-code only. The spool may run out partway, which pauses the print until the slot is reloaded.
- **Cancel**: nothing starts. Load more filament (or correct the spool's weight in Spoolman) and start again.

Each short slot is named with its spool, the grams needed and the grams left, for example "Slot 2 (bronze PLA+ spool #19) needs about 6.8 g but Spoolman says the spool has 0 g left, short by about 6.8 g". A spool at 0 g still asks, and the warning says the 0 g came from Spoolman: a spool whose remaining weight was never set in Spoolman reads as 0 g, so check it there if the spool is not really empty. A spool whose weight is unknown (no Spoolman weight and no slot record) is not asked about. From the command line the shortage keys work like the material ones (`--accept-material KEY`, or `--accept-material-mismatch` for every warning of that run).

## Every other warning (information only)

Other non-critical warnings never gate, block or add a button. Identical text is shown once, and the pre-print summary carries one compact line (count plus the first warning); the full list stays in the job's slice provenance. Warnings known to be harmless go in `print_handy/data/slice_warning_ignore.json` (`{"ignore": [{"pattern": "<regex>"}]}`); they are logged and not shown. The support finding cannot be ignored.
