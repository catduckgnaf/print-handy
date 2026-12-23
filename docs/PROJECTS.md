# Multi-part print projects

A model can be made of several printable components. Print Handy already
supports selecting parts/versions from a model-site link, combining them into
a geometry-only 3MF where appropriate, and making a multi-plate print plan.
The same behavior now applies to **several STL/3MF files attached to one
Discord message**. This feature needs no configured AI provider.

## Upload a multi-part model

Attach the STL/3MF files together in one message. For example, select the
center tray, left arm and right arm from a rack mount. Print Handy inventories
each as a separate source rather than ignoring the message because there are
too many attachments. You may choose all required parts or a subset. It
recognizes common filename alternatives such as with/without logo, without
silently discarding left/right pairs.

The chosen files are copied separately to the archived job, even if two
original attachments share the same filename. The existing multi-file
combiner then tries to place them together at original scale; the normal
printer fit, slot/color, slice and approval questions still apply. The
combined 3MF is an intermediate print input, **not an assembled CAD model**.

A single STL/3MF upload works as before. A model link in the same message
still takes precedence over attached files.

## Collect a project over several messages

When the parts do not fit in one message, collect them:

1. Send the first part(s) with the words **add to project** (or type
   **start a project** first). Print Handy answers with the project's file
   list and two choices: **Done adding** and **Cancel project**.
2. Send the other parts in later messages in the same chat or thread. Each
   upload is asked **Add to project** or **Print it on its own**; nothing
   joins the project unless you choose Add to project (or the upload's own
   text says "add to project"). Print it on its own runs the normal
   single-upload intake for that file, as if no project were open.
3. Press **Done adding** (or type **done adding**). The collected files then
   go through the same part chooser, combiner, fit, color, slice and
   approval steps as files attached to one message. **Cancel project** (or
   typing **cancel project**) discards the collected files.

A collection belongs to you, in this chat or thread, for the printer the
channel serves. Another person's upload, an upload in another thread or
another printer's channel, and any upload while no project is open never
join it. Two files with the same name are kept as two parts. A file whose
bytes equal a part already collected is not added again (the reply says
so): print more copies with the copies question at print time instead.

On Discord the choices are buttons; on Telegram, Matrix and the Web UI chat
they use the same choice prompt every other question uses (Matrix answers
by number). The collection is saved in the bot's state folder
(`upload_collections.json`, with the files under `upload-collections/`), so a
restart keeps it; buttons posted before a restart stop answering, so type
**done adding** or send the next part to continue. An unfinished collection
expires after 7 days. Nothing is sliced or started while a project is
collecting.

## Upload a ZIP of model sources

A `.zip` sent in its own message is opened as a source archive. Print Handy
reads its directory first and refuses the whole archive, before anything is
written, when an entry is encrypted, a symbolic link, an absolute path or a
path that climbs out of the archive (ZIP-slip). It also refuses archives
over these bounds:

| Bound | Limit |
| --- | --- |
| Entries | 1,000 |
| Printable STL/3MF files | 64 |
| One printable file, uncompressed | No separate cap (the all-entries total and the usual [intake limits](INTAKE-LIMITS.md) apply) |
| All entries, uncompressed | 512 MiB |
| Compression ratio of an entry over 1 MiB | 100:1 (a ZIP bomb) |

Only `.stl` and `.3mf` entries are extracted, each into its own folder, so
equal names in different folders stay two parts. Everything else is listed
in the chat as left out and never extracted: STEP and other CAD sources,
images, READMEs and other documents, scripts and programs (never run),
already-sliced G-code, nested archives, operating-system metadata, and
reference envelopes such as `REFERENCE_MAC_MINI_ENVELOPE_NOT_FOR_PRINTING.step`
(a name starting with `REFERENCE_` or saying "not for printing" or "do not
print"). An archive with no printable part is refused with the list of what
it holds.

The extracted parts then take the same multi-file path as attachments:
the same chooser, combiner and project manifest. A 3MF is extracted byte for
byte, so a single 3MF inside a ZIP keeps its authored colors, plates and
object names exactly as an uploaded 3MF does, and a 3MF among STLs is offered
first as the laid-out model. Combining several files is still geometry only,
as above. Each part's path inside the ZIP is kept on its source row and
project component (`archive_path`), and `JOB.json` records the archive
report (`source_archive`: kept parts with their SHA-256, ignored entries with
the reason). A `.3mf` upload is not treated as a ZIP: it keeps its own path.
A message with STL/3MF attachments and a ZIP prints the attachments and says
the ZIP was left out; send the ZIP in its own message. A ZIP is never
collected into a multi-message project: "add to project" with a ZIP is
refused, and a ZIP sent while a project is collecting is its own project.

## A multi-part AI design

A design made with `/print-design` that declares several parts (see
[Designs with several parts](DESIGN.md#designs-with-several-parts)) enters
this same flow. **Slice it** hands its part files to intake together, as
if they had been dropped in one message, so the parts get the same
questions, the same combiner and the same project manifest. The manifest's
`source_kind` is `ai_design`, its title is the design's name, each
component also records its declared part (`design_part`), and `design`
records the design session and turn it came from. That record is
provenance only; it approves nothing. A one-piece design is handed over
as a single file, exactly as before.

Before the parts reach intake they pass the design's assembly review (see
[The assembly review before intake](DESIGN.md#the-assembly-review-before-intake)):
a failing finding stops the handoff, and reference geometry is never
handed over. A component the design declared a role or an assembly
placement for carries it as `role` and `assembly_transform`. The review,
and its rule of at least two structural parts, applies only to generated
multi-part designs: files you drop, links and ZIP projects are not
reviewed and are not held to that count.

## Project identity in JSON

For multiple selected source files, `JOB.json` now records a `project`
object with `schema: project_v1`, stable `project_id`, original source
kind (`uploaded_files`, `uploaded_collection`, `uploaded_archive` or
`linked_files`), and a list of required source components. A collected
project also records `upload_collection` (the collection id and each file's
name, SHA-256 and message). A project is not a plate:
three separate STL files may fit on **one physical print plate**.

When one project is sliced into multiple G-code plates, `multipart_plan`
preserves a plate id and alphabetic suffix (A, B, ... Z, AA, AB).

Slicing the model again, by an edit, **Resume** or sending it again, makes a new
plan with its own id and all its plates unprinted. The earlier plan keeps its
finished plates, start records and recorded distribution, and
`/print-next <plan id>` still reaches it by its own id.

Every print still gets its own permanent `print_number` (since #988 a
number names one print, not a job), so the plates of one project have
different print numbers: the center tray might be print #82 and an arm
#83. The project gets **one** readable number, the print number of the
first plate that starts. It is stored in the plan (`project_number`) and
never changes afterwards, so every plate's record carries the same project
label: `project_plate_ref` is `82A` for the tray and `82B` for the arm,
even though the arm's own print number is 83. A reprint of a plate is a new
print with a new print number and keeps its plate label (`82A`);
`print_attempt_id` tells the attempts apart. The label is for people: the
project id, the plate id and the print number stay the real identifiers.

Print records keep their usual names, one file per print number
(`print-0082.json`, `print-0083.json`), so every tool that finds a record
by its number keeps working; the plate label is a field inside the record.

These fields are additive. Old `JOB.json` and print records without
`project_id` still load; their integer IDs are never renumbered.

## Choosing a linked plate and resuming archived sources

If a model site provides multiple authored plates, include an explicit choice
with the link, for example `https://www.printables.com/model/123-example
print plate 2`. An unambiguous phrase such as `print only the second part`
can also select a plate when that part belongs to exactly one authored plate.
Unavailable or ambiguous requests do not silently fall back to a different
plate.

On Discord, reply in the same channel to the original model-link message with
`print plate 2` or `print only the second part` to make a fresh request using
your selection. The replyer's instruction is used rather than the original
message author's part/plate instruction. A message link can also be reposted
with the requester's plate or part instruction.

When more than one remaining plate is available, `/print-next <plan id>` asks
which plate to continue with; `/print-next <plan id> <plate>` selects one
explicitly. A requester's eligible sliced projects are matched to the same
requester, chat and printer. If several projects match, the picker lets the
requester disambiguate instead of silently taking the first project. Choosing
a plate is not approval: the selected plate still requires its own bed-clear
confirmation, and `Later` starts nothing.

For source files archived from a previous intake, `/resume-model` can offer a
picker when several eligible archived projects match. `print part 2` narrows
the request to source projects containing that authored part; if multiple
projects or plates still match, the picker identifies the intended one. A
specific authored plate may be requested as `/resume-model <plate_id>`. These
commands resume the source workflow for the same requester, chat and printer;
they do not bypass slicing, fit checks, the normal questions or print approval.

## Completing the project

When a project produces two or more sliced G-code files, it uses Print
Handy's existing [next-plate flow](PROJECT-REFERENCE.md): after a verified
print finishes, the completion message shows remaining plates and the
Discord next-plate selector offers a fresh bed-clear confirmation.
Nothing starts automatically. Without camera data, the normal
post-completion picker still works, while the optional camera empty-bed
offer requires an actual empty-bed observation.

Typing `/print-next <plan id>` without naming a plate, when two or more
plates are left, first asks **Which plate is next?** with one choice per
remaining plate and **Later**. The question is the same on Discord,
Telegram, Matrix and web chat: it goes through the shared chat prompt
layer, so the platforms without the Discord plate picker can pick a plate
out of plan order too. Choice labels are cut once to the shortest button
label any platform keeps whole, so every platform shows the same labels.
Picking a plate is not an approval: the picked plate still asks for its
own bed-clear confirmation, and Later starts nothing.

## Spreading a split project across printers

A plan with two or more plates left can be spread across compatible
printers from the command line. Every step is opt-in and nothing starts
on its own:

1. `model_job distribution-plan <plan id> --record` keeps a proposal of
   which printer takes each plate. One-plate plans are never spread, and
   every plate stays pending approval. The record also fixes the parts and
   copies each plate owes. A plan that no longer holds every part of its
   split exactly once is refused, and so is every later step when a plate,
   its parts or its copies no longer match the record.
2. `model_job distribution-plan <plan id> --prepare` checks each plate
   against its printer's build volume and slices it with that printer's
   profile, on disk only. A plate that fails its printer is marked failed
   and is never moved to another printer. A plate kept on the printer it
   was laid out for keeps its own G-code only when that G-code was sliced
   for the tool the proposal names; otherwise it fails and asks to be
   re-sliced. `/print-next` and the next-plate picker start a plate kept on
   its own printer only once `--prepare` has passed for it, and not again
   after its print fails until `--prepare` passes again.
3. `model_job distribution-plan <plan id> --start <plate> --bed-clear-sha256 <sha> --bed-clear-printer <printer id>`
   starts one prepared plate on its own printer. The SHA256 is that
   plate's bed-clear confirmation, shown on the `--recorded` view; a
   confirmation for another plate or another file is refused. The printer
   is the one whose bed you checked: when the plate has been moved since,
   nothing starts. Without it the confirmation is for the printer the plate
   is prepared for at that moment. Each
   printer gets its own confirmation, and approving one plate approves
   nothing else.

`--recorded` shows each plate as prepared, pending, started, uncertain or
failed. A plate already sent to start is never started again, not by a
second `--start` and not by `/print-next`. A plate the proposal sends to
another printer is not offered by the next-plate picker or `/print-next`
either: it starts only with its own `--start`, and the next-plate
confirmation names the printer it starts on. A plate printed in more than
one copy goes back to pending when a copy finishes, and each later copy
needs its own `--start` and confirmation. When a start cannot confirm
the outcome, the plate shows as uncertain and is left for the operator to
check on the printer. A refused start goes back to pending, and a failed
print needs `--prepare` and a new confirmation before it can start again.
A finished plate credits only its own plate on the plan, even when every
split plate's G-code is named `plate_1.gcode`. `--recorded` counts the
finished copies against the recorded ones: a failed or canceled print adds
nothing, and neither does a print that ended in an unknown state, which
stays started until you settle it. A late failure never reopens a finished
plate.

If the process crashes during a start or `print-now` returns an uncertain
outcome, check the destination printer before deciding. Show the recorded
printer and output with `model_job distribution-plan <plan id> --settle
<plate>`. If you saw the print reach the printer, record
`model_job distribution-plan <plan id> --settle <plate> --started`; the plate remains started and its claim is kept.
If you verified it never started, record
`model_job distribution-plan <plan id> --settle <plate> --not-started`;
that one plate returns to prepared with approval pending, and its start claim
is released. A new start needs a fresh bed-clear confirmation; it may instead
be moved with `--reassign`. If a plate is stuck in `started` because its
print record never arrived, `model_job distribution-plan <plan id> --settle
<plate> --failed` moves it to failed with approval pending and releases only
its verified start claim so it can be re-prepared with `--prepare` and a new
bed-clear confirmation, or moved with `--reassign`. These commands record only
the operator's answer and never contact a printer. A late answer after a print
record, or a second answer, is refused, and so is any answer while the start's
`print-now` may still be running, or `--not-started` after `print-now` reported
the start.

When a printer goes offline or a plate's print fails,
`model_job distribution-plan <plan id> --reassign <plate>` moves that one
plate to another printer that can take it now. Its earlier preparation and
confirmation do not carry over: it needs `--prepare` again and its own
`--start` with a fresh bed-clear confirmation for the new printer. Every
other plate keeps its printer, its prepared G-code and its start record, so
plates already printing are not touched. A plate already sent to start is
never moved, and Print Handy never moves a plate on its own. Moving a plate
whose print failed, or recording a new proposal for it, releases that
start's own claim, so the plate can start again after its new confirmation. When another
plate is still on a printer that cannot take it, `--recorded` names it so
it can be moved the same way.

## Reprinting a project

`/print-again` understands the plate labels. `/print-again 82B` reprints
exactly that plate. Picking a project plate by its print number or its
title first asks its scope, **This plate only**, **Entire project**,
**Choose a plate**, or **Remaining unprinted plates** when some plates are
not finished yet, because one plate of a project is not the project.
An exact label already names its scope, so it skips the question.

The entire-project and remaining-plates scopes queue the other plates as
one new reprint run: the first plate goes through the normal bed-clear
confirmation, each following plate is offered by the completion message
and started with `/print-again next` behind its own fresh bed-clear
confirmation, and `/print-again stop` drops the rest. No approval is
inherited between plates, and a reprint run never changes the original
project's completion counts.

A reprint is its own logical run. An entire-project reprint gets a new
`project_run_id` (for example `run-3f9c2a7b1d04`), shared by all of its
plates, and so does a reprint of one plate; the original plates keep
`project_run_id: original`. The new run id is recorded on the reprint's
start and completion records, every physical attempt still has its own
`print_attempt_id`, and a completion on a reprint run never credits the
original plan: its `completed_quantity` stays where the original run
left it. **Remaining unprinted plates** is the exception on purpose: it
finishes the original run, so those plates still count toward it. Each
start uses the approval asked for that start; an approval or a queued
plate's start claim is never reused for another plate. Only plates that were actually printed can
be reprinted; a plate that never printed stays on the next-plate flow
above. Legacy print numbers keep their exact old meaning: `/print-again 82`
still resolves print #82 first, and the scope question is what turns it
into a project reprint.

`/print-again list` groups a project's prints: a standalone print stays
one line, while the prints of one project are listed together under one
project line (its number, title, plate count and how many plates are
finished), each with its print number and exact plate alias such as
`plate 82B (Left arm)`. A project counts as one entry toward the list's
length, so grouping never pushes a standalone print off the list.

Project state is tracked internally (the job's manifest, the live plan
file and the print records) and worked from chat: `/print-next` continues
a project and `/print-again list` shows where each project stands. There
is no Web UI page for it.

**Not implemented yet:** an AI design's parts enter the project flow above,
but the design does not yet declare assembly roles or placements for them,
and the engineering-grade assembly generation described in
[#998](https://github.com/catduckgnaf/print-handy/issues/998) (research,
fit and collision checks across parts) is not claimed here.

## Safety and verification

The standard intake checks (actual bed/part footprint, G-code, printer and
spool compatibility, per-plate permissions and bed-clear confirmation)
are unchanged. Automatically generating a project manifest is **not**
permission to start a print. The tests for this feature run offline with
fake printer/chat endpoints. No live multi-plate print or mechanical
load validation is claimed by this documentation.
