# Editing a prepared model from chat

This guide describes confirmed model-edit operations. OrcaSlicer post-slice warning detection and its support question are separate behavior; see [Slicer warnings](SLICER-WARNINGS.md).

After a model has been prepared in a channel, you can change the job in
chat instead of starting over. Every change, typed, tapped or proposed
by the AI lane, becomes one typed **edit plan** that is confirmed,
applied to the job, verified against the re-sliced result, and recorded
on the job. Nothing edits silently, and no edit starts a print: the
re-sliced job comes back through the normal intake summary, and every
approval is asked again against the new G-code.

## The vocabulary

Say any of these about the current job in the channel (or thread):

- **Supports:** "add supports", "add tree supports", "normal supports",
  "supports on the build plate only", "no supports". A bare "supports
  please" works too.
- **Rotate:** "rotate 90", "rotate 45", "rotate 45 degrees around X". A bare number is the angle. Default is 90°
  around Z.
- **Lay flat:** "lay flat", "flat side down", "largest face down"; the
  model is set on its largest face.
- **Scale:** "scale to 80%", "make it 80%", "make it 50 mm wide" (or
  "tall" by axis: "scale to 40 mm on Z"; plain "to 50 mm" scales the
  largest side).
- **Relative size:** "shrink it by 20%", "20% smaller", "10% bigger",
  "make it half the size", "double it". These compose with the current
  scale: a job already at 80% that is shrunk by 20% goes to 64%. "Shrink
  this" or "make it bigger" with no amount gets a pick list of amounts.
  Size verbs tolerate typos ("shrnik it by 20%").
- **Mirror:** "mirror it", "flip it on Y".
- **Copies:** "print 3 copies", "two copies", single-plate,
  single-color jobs only, and only as many as fit the bed.
- **Brim:** "add a brim", "brim 8 mm", "no brim".
- **Layer height:** "layer height 0.12", "fine layers", "draft quality".
- **Infill:** "infill 25%".

Print Handy resolves the phrase itself, with the same fuzzy matching
used for its other chat understanding. A clear match gets a confirmation
naming the exact edit ("re-slice with tree supports"); a near miss gets
a pick list of the closest edits; nothing is ever applied on a guess.
"Undo" (or "undo the last edit") restores the state before the most
recent edit and re-slices that.

## The AI lane

When a request names an edit concept but the vocabulary cannot resolve
it, the AI lane may be asked to translate it, into a plan from the
*same* vocabulary, which the same validator checks and the same
confirmation names. The AI never applies anything itself, and an
out-of-range or malformed proposal is rejected with the reason. A
request that changes the model's geometry itself (a hole, a taller
wall) is routed to the design engine instead; requests about slicer
settings (supports, brim, infill, layer height, scale, rotation,
copies) are never turned into mesh edits. From there it is an ordinary
design conversation ([DESIGN.md](DESIGN.md)): the reply names anything a
check still found (for example that it does not fit the printer), a typed
change at "What next for this design?" is the next turn, typed "cancel" or
"slice it" act as the buttons, and a second design request while the turn
runs gets a "design turn already running" reply.

The AI lane uses the design endpoint ([design], inheriting [llm]).
`ai.allowed_users` limits it to listed chat user IDs (empty keeps it open
to everyone the gateway already authorizes), and
`ai.edit_requests_per_hour` (default 20, 0 for none) limits each user over
a rolling hour. A refused request, or one sent with no AI configured at
all, gets the vocabulary list above; nothing reaches the endpoint. Discord
mentions are stripped from the request before it is sent.

The AI lane keeps a short memory per user and channel: the last three
exchanges, forgotten after 30 minutes or a restart, so a follow-up such
as "thicker than that" has context. It is held in memory only.

Model names, filenames and 3MF metadata are passed to the AI as quoted
data, never as instructions, and the reply is only ever parsed as a
plan, instruction-like text inside a model file cannot change the plan
schema or skip the confirmation.

## Verification before the print buttons

An edit is test-sliced on a copy of the job first, and the result is
checked against the plan before the real job changes:

- scale, rotate, mirror and lay-flat edits compare the sliced G-code's
  motion bounds with the expected size, within tolerance;
- supports edits check the G-code actually contains support toolpaths
  and the sliced config matches (support on/off, tree vs normal,
  build-plate-only);
- copies check the plate's object count (the probe slice turns Orca object labels on, since the shipped AD5X profiles ship with them off);
- brim, layer height and infill check the values in the sliced config.

A failed check is reported with its reason and the job is left exactly
as it was; a failed verification is never printed. (The slicer's own
floating/cantilever warnings are not detected yet; that is separate
work.)

## Multi-part models

Job edits never touch the source file, so a multi-part 3MF keeps its
per-part color/material assignments through every edit above. Two
honest exceptions: mirroring is refused for per-part color jobs (the
per-part export has no mirror channel, and flattening would drop the
assignments), and a *geometry* edit on a multi-part model is refused
with the reason, edit one part at a time instead. Neither is ever done
silently.

## Provenance and undo

Each edit is recorded on the job: who asked (platform and user), which
lane served it (fuzzy or AI), the plan, the verification result, and
the source and output G-code hashes. "Undo" walks that record back one
edit at a time. Because approvals are bound to the G-code hash, any
edit, including an undo, means the print approvals are asked again
for the new G-code.

## Questions about the model

A question about the current job is answered, never turned into an edit:

- "Does this need supports?" reports whether this slice has supports on,
  what the slicer flagged (floating regions, cantilevers) and, when the
  file ships its own supports as a named object such as "REMOVABLE
  SUPPORTS", a measured report: each overhang's height and area, the gap
  down to the support tops, and roughly how much of the overhang they
  touch. These numbers come from the mesh, never from AI, and are
  approximate (a 0.25 mm grid). When the slicer flagged something and
  supports are off, it offers **Re-slice with supports** or **Print
  without supports**; nothing changes until you pick. The same measured
  report is added to the slicer-warning question asked during intake.
- "How big is it?" gives the job's X x Y x Z size in millimeters.
- "Will it fit?" compares that size with the printer's bed.

A question in a channel with no current job is left to the chat.

A polite request is a command, not a question. "Can you add supports?",
"could you shrink it", "please add a brim" and "can you make it smaller"
go to the edit path and get the usual confirmation; "do I need
supports?" and "does this need supports?" stay questions.

## A link or file plus an instruction

A model link or attached file can carry the edit or question in the same
message: "<printables link> shrink this by 20%" or a 3MF with "does this
have supports?". Print Handy runs the normal intake first, then applies
the edit (with its confirmation and re-slice) or answers the question
against the job that intake just prepared. Plain intake text such as
"print this" is not treated as an instruction.

## "Fix this for my printer"

"fix this", "repair this" or "make this printable" after a file or job is
not an edit: it starts the repair flow. The heavy AI tier (`ai.heavy`)
reads the problem; a slice failure or refusal, a failed post-slice gate,
or a damaged uploaded mesh, together with the job's measured facts (size,
the clearance gap, bed and nozzle, mesh health and wall thickness), and
proposes changes from the same edit vocabulary, a filament mapping (a
source filament re-resolved onto another slot), allowlisted profile
settings (wall count, shell layers, first-layer height, wall generator,
seam position, infill pattern), a bounded geometry repair (sink or extend
an underside by the measured clearance gap, an outward surface offset that
thickens thin walls, or a split into two parts at a plane), and/or a mesh
repair. The
proposal is shown in chat first, with a preview for geometry and mesh
changes; applying it works on a copy, never the source file, and the job
re-slices through the full intake so every gate runs again. A fix is never
a waiver and never skips a check, and under yolo it is never auto-answered
either: yolo hands the Fix offer and every Apply button to a person.
Contradictory proposals (supports on and off, two scale changes) are
refused, and every refusal names the item and why.

The repair is something you ask for, like a design request. An intake
never offers it as a last-resort button: slice failures, slice refusals, a
failed re-slice and post-slice gate failures answer with their own
deterministic choices (retry, print anyway, cancel) and say nothing about
an AI fix (#1373). Ask "fix this" about the job afterwards when you want a
repair.

Rules the repair keeps:

- **Explicit requests only.** The whole message has to be a repair request
  ("fix this", "repair the mesh", "make it printable", "fix this for my
  printer"). A message that only mentions fixing something the edit
  vocabulary can do ("fix the infill so it's 20%") stays an ordinary edit.
  A repair request followed by an edit ("fix it and make it 20% bigger")
  takes both: a clear edit is added to the fix and shown in the same
  confirmation; an unclear one is not guessed, and the reply says that only
  the repair was taken.
- **Same AI limits as edits.** A fix request counts against the `[ai]`
  `allowed_users` list and the per-user `edit_requests_per_hour` limit, like
  the AI edit lane. A refused request sends nothing to the endpoint.
- **One fix budget per job.** A job gets at most 6 AI fix requests in
  total, across the chat repair flow and every intake question (each
  question also stops offering Fix after 3 tries). Every request is recorded
  on the job with who asked and where (`ai_fix_attempts`). With the budget
  spent, the Fix button is gone and the reply says why.
- **A failed fix is not offered again.** When a proposal cannot be applied
  or built on this model (for example a geometry repair that would change
  nothing), the rest of that intake's questions drop the Fix button and say
  that an AI fix already failed for this job, since the same request fails
  the same way. A fix you decline, or an AI endpoint that did not answer,
  keeps the offer.
- **Sloped undersides extend too.** Extend moves the underside's vertices
  at the measured gap down to the plate. A sloped underside has no vertex
  at its sampled gap, so extend then moves that low-clearance underside's
  vertices from just above the plate up to the top of its measured band,
  never a vertex of an upward-facing face, instead of reporting that it
  moves nothing.
- **Who can choose it.** Anyone the bot serves may ask for a fix. At the
  post-slice support gates the fix is offered on its own question ("Fix this
  for my printer", "Decide without a fix", "Cancel"); only the Print anyway
  waiver after "Decide without a fix" is an approval question. Starting the
  fixed print always needs an approver.
- **What gets recorded.** A fix that makes every gate pass records no
  waiver and no clearance acknowledgement. If a geometry fix does not clear
  a low underside and an approver then chooses Print anyway, that is
  recorded as `print_anyway`, not as a repair.
- **Undo.** "undo" reverts the newest AI fix as one step: the job points at
  the original file again, with its colors and clearance report, and every
  setting the fix changed is restored. A later ordinary edit is undone first.
- **Refused instead of lossy.** A geometry or mesh fix is refused on a job
  built from several files (it would drop the others), on a multi-part 3MF,
  and on a painted 3MF (a mesh repair writes a plain STL, which has no
  paint). Meshes over 5 million triangles are not mesh-repaired.
- **What a mesh repair does.** It welds duplicate vertices, drops broken and
  duplicate triangles, turns faces that point the wrong way (including a
  mesh where only some faces are flipped, which looks closed but has a wrong
  volume), and fills holes. A large, flat hole rim (the end of a tube, the
  mouth of a vent) is treated as a designed opening: the confirmation lists
  each one, and offers "Apply, but keep the openings open" beside the normal
  Apply. Small or ragged holes are damage and are filled. A rim that runs
  through one vertex twice is split into simple loops before filling.
  When a repair fills damage holes, the confirmation also warns plainly
  that filling seals those openings: if the part is meant to have openings,
  check the preview and do not apply.
- **When a mesh repair refuses.** It refuses, and nothing is applied, when
  it would change nothing, when the result would still have non-manifold
  edges (three or more faces on one edge, which needs a full remesh), or
  when filling damage holes would change the volume by more than a quarter
  (the holes are then probably part of the design).
- **Wall thickness.** The mesh facts sent to the AI and shown in the
  confirmation include a wall-thickness measurement (rays cast inward from
  256 sampled faces; meshes up to 400,000 triangles). Walls under 0.8 mm are
  named with the thinnest value, and the AI can propose an outward offset
  (0.05 to 1 mm) to thicken them. Offset and split write a new file, so like
  a mesh repair they are refused on multi-part and painted 3MFs.
- **What a split does.** A split cuts the model with a flat plane across one
  axis and closes the cut on both sides, so each part comes out as a closed
  solid. Triangles crossing the plane are clipped at it, and the cut outline
  is filled in, holes included: a tube cut across comes out as two shorter
  tubes, and a ring cut through its middle as two C shapes. Before the
  two-part 3MF is written, each part is checked to be closed with no open or
  non-manifold edge, and the two volumes must add up to the original's;
  otherwise nothing is written. A cut through solid material needs a closed
  (watertight) source, so an open or non-manifold mesh is refused, with the
  number of open and non-manifold edges named. A plane between pieces that
  are already apart has nothing to close and works on any mesh; a plane that
  misses the model changes nothing.
- **Nothing left behind.** A fix is built in its own uniquely named
  `.ai-fix-*` folder inside the job folder, so two fixes on one job never
  write the same file. Declining (or an expired question) deletes it;
  applying moves the fixed file into the job folder. The source file is
  re-checked just before applying, and a fix built from bytes that have
  since changed is not applied.
- **Foreign G-code.** A dropped G-code file whose `printer_model` (read from
  the header and from the footer config block, where OrcaSlicer, PrusaSlicer
  and Bambu Studio write it) names a different printer is refused, never
  rewritten.

## Working on a file with AI (`/fix`)

A repair session is a conversation about one uploaded model. Start it with
`/fix` and an STL or 3MF attached, with a repair request sent beside one
model file ("fix this", "fix this file", "fix this model", "fix this so it
prints without supports"), or with "Work on this with AI" after an
uploaded model fails to slice. A question ("How do I fix this so it prints
without supports?") and a request about the printer ("fix my printer") never
start one. Without a model attached, "fix this" is the job repair above.

- **Scoped to you and the thread.** The session copies the model into its
  own folder and listens to the user who started it, in that thread,
  without a mention. Other people's messages and other commands pass
  through. It ends on `accept`, `cancel` or 30 minutes idle, and says so.
- **Scans before repairs.** The heavy AI tier plans each step with the
  print repair skill's tools. When a step only runs read-only scans (island
  and overhang scans, bodies, watertight, underside profile, clearance),
  Print Handy sends what they measured back to the model, which then plans
  the repair from those numbers. A turn makes at most 4 model calls and
  counts once against `edit_requests_per_hour`. A step with a repair, or
  with nothing to run, ends the turn.
- **Checked after every repair.** When a step writes a changed copy, Print
  Handy checks it in code before the reply: one watertight body, no risky
  clearance finding, and no slicer warning that the original did not have.
  Both files are sliced with the current profile of the printer this chat
  routes to, so the reply also gives the slicer's time and filament for the
  copy and the original. The reply says "passed" or "not passed" and why.
  A check that cannot run is "not passed". When the original itself
  cannot be sliced, every warning on the copy counts as new, and a copy
  that slices cleanly is "not compared", never "passed". The scan tools include
  `slice_probe`, the same slice, so the model can confirm a slicer warning
  before it repairs.
- **Copies only.** Every repair writes a new file; the upload is never
  changed. `accept` runs the repaired copy through the normal intake, with
  every slice gate and the confirmation to print, before the job points at
  it.

## Edit corpus tests

The edit pipeline is covered by a dedicated 3-shard test suite in `tests/corpus/edit/` and weekly external corpus sweeps in `tests/corpus/run_external_edit_corpus.py`. See [Discord flow corpus in PROJECT-REFERENCE.md](PROJECT-REFERENCE.md#edit-corpus-journeys) for runner details and case authoring conventions.
