# AI design with OpenSCAD (`/print-design`, alias `/design`)

Describe a part in chat (Discord, Telegram or Matrix), or start from a model you already have, and Print Handy
designs it for you: a model writes
OpenSCAD, Print Handy renders it with the OpenSCAD binary already in the
install, measures the result, and shows you a preview with the real
dimensions. You then choose:

- **Slice it:** the STL goes through the normal prepared intake (filament,
  fit, slicing and the usual print confirmation). Design never slices or
  prints anything itself, and nothing reaches the printer without the same
  approvals as a model link.
- **Change it:** your next message in the chat is the change ("make the
  holes 5 mm", "add a lip around the edge"); the design is edited and
  re-rendered. Up to 10 turns per design. A plain parameter change,
  "make plate_z to 5" or "make it 5 mm taller", is applied to the
  named variable directly, with no model call, and the reply names the
  change ("plate_z: 3 → 5"); after a model-written turn the reply lists
  any parameters the rewrite changed, so silent drift is visible.
  "Undo" (or "go back", "go back to the first one", "go back to version
  2") returns to an earlier version of the same design without a model
  call, reusing that version's render. Each further "undo" steps back one
  more version, until there is none left. A model-written change is shown the
  last few change requests, so "the other side" or "like before" resolve
  against the same conversation.
- **Cancel:** the design session ends.

You do not have to press **Change it** first: while the question is open,
just type the change ("make the holes 5 mm") and it runs as the next turn
of the same design. Typing a choice answers the question the same as the
button: "slice it" or "print it" for **Slice it**, "cancel", "stop" or
"never mind" for **Cancel**, or the choice's number on any platform. The
same words work after **Change it**, so "never mind" there cancels instead
of becoming a change. Any other message from you while the question is open
is a change to the design, never an edit of an earlier print job.

## Turning it on

Design is **on automatically whenever a model endpoint is configured**,
the same posture as roasts. The `[design] enabled` switch is tri-state:

- **Unset (the default): auto.** Design works when an endpoint resolves
  (below); with no endpoint configured anywhere, `/print-design`, `/design`
  and the design phrases answer "design is not set up".
- **`enabled = false`:** off in all cases, whatever is configured.
- **`enabled = true`:** forced on; an unconfigured endpoint is then a
  visible "no design model is configured" failure, not a silent off.

A design that is already waiting for your change keeps working without an
endpoint for the steps that need no model: "undo" or "go back to version
2", a plain parameter change ("make it 5 mm taller"), and the typed button
words. Anything else answers with the same "not set up" or "not
configured" reply. With `enabled = false` nothing runs.

Where the model comes from:

- **The `[design]` settings pick the model.**
  Leave `chat_url` / `model` / `api_key_env` empty to reuse the `[llm]`
  endpoint, or point them at a stronger model. Design turns are the ones
  worth spending a bigger model on, while everyday chat stays on the small
  one. This is also how Telegram and Matrix get design: an explicitly
  configured `[design]` endpoint (or the `[llm]` values it inherits)
  serves design there, and nothing else changes: ordinary chat on those
  platforms still has no LLM fallback and unmatched text still gets the
  short “didn't understand” reply.
`bot check` prints a `design` row naming the mode (`off`, `auto-off`,
`auto-on` or `on`), the model in effect, and whether OpenSCAD is present.

Standalone installs outside the container need the `openscad` binary on the
machine (the container image includes it); with design on and no
`openscad` on PATH, `bot check` fails that row and design turns report it.

## The sandbox, in plain language

The model writes the part, but it never gets to run anything general:

- The generated file may not use `import`, `include`, `use` or `surface`,
  the statements that could read files off the machine. A file containing
  one is refused before OpenSCAD ever runs. (Mesh edits are the one place an
  `import` appears in a render: the engine's own fixed header imports the
  session-local copy of the model being edited; the model's text is still
  scanned and still may not contain one.)
- Rendering runs with `--hardwarnings` (any warning is a failure, so a
  design that silently lost a piece cannot slip through), in the design's
  own folder, with a near-empty environment, a CPU/memory limit and a
  wall-clock timeout (`[design] timeout_s`, 180 s by default).
- If OpenSCAD rejects the file, the exact error goes back to the model for
  a repair, up to `[design] repair_attempts` times (3 by default). If it
  still fails, the turn says so and shows the last error, and nothing is
  handed to intake.

## How a design is made and checked

The model is asked for a parametric, print-aware file: every dimension a
named variable with a comment, millimeters, one solid lying flat on the
bed (or several declared parts, each one solid: see
[Designs with several parts](#designs-with-several-parts)), chamfers instead of overhangs past 45 degrees, walls of at least
1.2 mm, 0.2-0.3 mm clearance on holes and mating parts, and a size that
fits the configured printer. The file starts with three comment lines the
engine reads back: `// Part:` (what it is), `// Size:` (the intended
bounding box) and `// Assumes:` (each assumption worth knowing).

Before you see anything, the rendered part is measured and checked: it
must be a watertight, manifold solid with volume; it should be one piece,
rest on the bed at Z=0, fit the printer's bed and build height
(`[printer] bed_mm` and `max_print_height_mm`), and measure what its
`Size` line says (within 0.5 mm or 3 %, in any axis order). A failed check
goes back to the model with the measured numbers ("it measures 30 x 28 x
45 mm, not the 30 x 31 x 45 mm on the Size line") and the model fixes it.
Render errors and failed checks share the same `repair_attempts` budget,
so a turn never makes more than `1 + repair_attempts` model calls; every
attempt is logged. When the budget runs out, the attempt with the fewest
problems is shown and the reply lists what is still off under
"Heads-up"; a mesh that is not a printable solid is never shown or handed
to intake.

The reply says what was made, its measured size, what was assumed, the key
named parameters and how to change it. The numbers are always measured;
only the description and the assumptions are the model's words.

Design proceeds on sensible assumptions instead of asking. It asks at most
one question per design, and only on the first turn of a new part, when a
missing fact would change the part and cannot be assumed (the size of the
thing it must fit, with no standard size). Your next message is the
answer; "you pick" lets it choose and say what it assumed. Edits never ask.

A turn that asks the model starts with a short "Designing it now" note,
and the chat shows the bot typing until the part is posted, because
checking and repairing can take a minute or two. Undo and plain parameter
changes are quick and skip the note.

## Designs with several parts

Most designs are one piece. When a request needs several separate printed
parts (too big for the bed, or pieces that must come apart or move), the
model declares them: a `// Parts: center tray, left arm, right arm` header
line and a top-level selector `part = 0;`, where 0 shows every part side by
side and N renders part N alone. Print Handy renders the layout for the
preview, then each part on its own by setting the selector in the source
(the same edit-the-source rule as parameter changes), and checks each part
the way it checks a one-piece design: one solid, on the bed, fits the
printer. A finding names its part ("part 2 (left arm): ..."). A part that
does not render, a Parts line without the selector, or the same name twice
goes back to the model for a repair within the same budget. The reply
lists each part with its measured size; the Size line describes the
layout and is not compared. At most 12 parts.

**Slice it** on a multi-part design hands all of its parts to the normal
intake together, exactly as if the files had been dropped in one message:
the same "Print all 3 / Choose files" question, colors, fit, slicing and
start question. The parts become one `project_v1` project (see
[Multi-part print projects](PROJECTS.md)) with source kind `ai_design`, the
design's name as its title, and each component naming its declared part.
When the slicer makes several plates, the remaining plates are offered
after each successful plate and each one is started separately behind its
own confirmation. Slice it is never an approval: nothing slices or prints
without intake's usual questions, and no plate inherits another plate's
approval. A one-piece design is handed over exactly as before.

### Declaring the assembly

A multi-part design may also say how its parts go together, in header
comments beside the Parts line:

```
// Parts: center tray, left ear, right ear, mac mini
// Assembly 1: role=structural; translate=[0, 0, 10]
// Assembly 2: role=rack_ear; translate=[-120, 0, 0]; rotate=[0, 0, 90]
// Assembly 3: role=rack_ear; translate=[120, 0, 0]; rotate=[0, 0, 90]
// Assembly 4: role=reference
// Rack units: 2
```

`// Assembly N:` declares part N (numbered as on the Parts line). `role` is
`structural`, `coupon` (a test piece), `reference` (shown for fit, never
printed) or `rack_ear`. `translate` (mm) and `rotate` (degrees about X, then
Y, then Z) move the part from its print orientation to its place in the
assembly. Every field is optional, and so is every line: a part with no line
is undeclared. `// Rack units:` gives the rack size a rack ear is checked
against. `// Snap N: length=<mm>; thickness=<mm>; deflection=<mm>` declares a
straight cantilever snap-fit arm on part N (with optional `material=` and
`name=`); its length and root thickness are checked against the rendered part
and sent back to the model if they do not match. A line that cannot be read
(an unknown role, a vector that is not three numbers, a part number the Parts
line does not have, the same part twice, or a malformed snap line) goes back
to the model for a repair, like a Parts line without its selector. The
declarations are stored on the project: each `project_v1` component carries
its `role`, `assembly_transform` and `snaps`.

### Fewer parts, fewer plates: comparing build options

A multi-part design may draw more than one way to build the same assembly,
for example two brackets as separate parts or as one joined part. The model
is asked to do this when a joined part would still fit the bed. The parts of
every option are on the Parts line, and header comments say which belong
together and what must be kept:

```
// Parts: base, inner block, outer block, joined block
// Option 1: parts=[1, 2, 3]; joints=2; hardware=4 M4 screws
// Option 2: parts=[1, 4]; joints=1
// Keep clear rear ports: [95, 10, 2] to [120, 30, 8]
// Screw left ear: at=[10, 20, 8]; direction=-z; diameter=4.3; length=12
// Vent rear intake: [5, 0, 5] to [45, 3, 25]; through=y
// Load path shelf: [0, 0, 10] to [120, 0, 10]
// Working temperature: 60 C
// Requires: load path, heat
// Print 1: color=black; material=PETG; supports=none; brim=5
// Print 2: after=[1]
```

Option 1 is the safe design. `Keep clear` is a box in the assembled position
that no structural part may enter: a port, a vent, a strap slot, the way in
for a screw. With `; open=+z` at the end (or `-z`, `+x`, `-x`, `+y`, `-y`) the
straight way out of the box on that side must be free too, so a part covering
a nut recess, a screw head or an air intake is found. The box has to fit
inside the opening, so for a round or hex recess it is the square that fits in
it. A reference part in the box is named, and the box is then not shown as
clear. `Requires` names what a shape cannot show. `Print N` gives a
part's color, material, supports (`none`, `slicer` or `designed`), brim width
and the parts to print before it. All of it is optional, and a line that
cannot be read goes back to the model.

**Slice it** compares the options (at most 4) on their exported files and
posts the result before the assembly review. It says separately how many
printed parts, structural parts, different files, slicer objects and plates
each option needs, its declared joints and hardware, its solid volume and its
area of steep overhang (an indication of support, not a support estimate).
The option with the fewest plates, then the fewest printed parts, is used
only when all of this holds; otherwise Option 1 is kept and the reason is
given:

- its new parts are each one solid that fits the bed with its margin, brim
  and tower, and its files pass the assembly review themselves;
- it keeps every coupon, reference part, designed support, declared print
  order, rack ear role, color and material (one part file cannot hold two
  colors, so parts of different color are never joined);
- its assembled outline is within 1 mm of Option 1's, and no part enters a
  keep-clear zone;
- it has at least 90 % of Option 1's material, every structural part has a
  declared placement, every declared screw hole was checked and kept, and
  nothing is left that geometry cannot show. Any `Requires` item, and any rack
  mount's load path, is such a thing.

`// Screw <name>:` names a screw hole every option must keep, in mm in the
assembled position. `at` is the center of the hole where the screw enters,
`direction` the way the screw travels, `diameter` the hole and `length` how far
the screw goes in. At most 24 are read. For each option the placed parts are
judged together, and the reply names a hole that is:

- **moved, smaller, too shallow or filled:** a part has material inside the
  declared hole;
- **gone:** no printed part has a wall around a hole of that size there, or
  0.5 mm or more of the wall Option 1 has is missing;
- **blocked:** a part is in the straight way in, against the direction of
  travel.

The hole may be 0.15 mm off on the radius, because a round hole is drawn with
flat sides. An option that loses a hole is not picked on its own. It stays
yours to choose. A hole missing from Option 1 is named too, and does not stop
the handoff. A reference part in the hole or in the way in is a note. When a
part has no declared place, is not one closed solid, or a limit is reached, the
reply says the hole was not checked.

`// Vent <name>:` is a box around a vent, in mm in the assembled position, and
`through` is the axis the air moves along. At most 24 are read. For each option
the reply gives the open area: the part of the box that straight lines along
that axis pass without meeting a printed part. An option with over 2 % less
open area than Option 1 is not picked on its own; more open area never makes
an option win. A vent that could not be measured is named, and leaves the
choice to you as well. Slats that block the straight view count as closed, even
if air can pass around them. Reference parts are not counted.

`// Load path <name>:` runs straight from where a load sits to where it is held,
in mm in the assembled position. At most 8 are read. For each option the
reply gives the smallest section on the way: planes across the path are cut
through the printed parts, and the material that runs from one end to the
other is measured, on both sides of a hole and along a slanted brace too.
Material that turns back on the way cannot be measured like this, and neither
can a path that starts or ends more than 5 mm beside the material. The reply
says so. An option whose smallest section is over 2 % smaller than Option 1's,
or whose material lies over 1 mm farther from the path, is not picked on its
own. A larger section never makes an option win. A path that could not be
measured leaves the choice to you as well.

`// Working temperature: 60 C` is the temperature the part must work at. The
reply warns when a part's filament softens below it, or at most 10 C above it,
and names the source: the glass transition temperature
in OrcaSlicer's Generic profile for that filament. The filament is the one on
the part's `Print` line, or the printer's when only one kind is loaded. A part
whose filament is not known, or has no such temperature, is said to be
unchecked. Test coupons and reference parts are left out.

`// May join: [2, 3]` lets Print Handy offer one more option by unioning
those touching exported parts in their declared places with OpenSCAD (never
model text). Without that line nothing is ever joined. The joined part must
pass the same checks (one solid, bed fit with margins, 1 mm outline,
keep-clear zones, at least 90 % of Option 1's material, one color and
material, print order and the assembly review). Parts with a gap between them
are refused as two solids, and leftover holes are named, not filled. They
are called screw holes only when the design names a fastener.
A joined option made this way is never picked on its own: say **"use option
2"** to choose it.

An option stopped only by the last point is yours to choose: say **"use
option 2"** on the design before Slice it ("use option auto" clears it). That
needs no model call. A chosen option that fails one of the other checks is
not handed over and not swapped for another. A keep-clear zone blocked in the
design itself also stops the handoff.

The chosen option's own files, roles and placements then go through the
assembly review below, so nothing reaches intake on the comparison alone. The
whole comparison, with every measurement, plate position, turn and reason, is
saved as `part-plan-turn-N.json` in the session folder. Beside it, and posted
with the comparison, is a picture of each option assembled
(`part-plan-turn-N-option-M.png`: a three-quarter and a top view, one color per
part). Parts are drawn where the design declares them, so it is not a check of
fit. An option with a part that has no declared place gets no picture, and the
reply says so; test coupons are left out. All pictures together get 10 seconds.

Limits:

- **Without `// May join:`, the comparison never makes geometry.** With
  `// May join:`, Print Handy only unions the listed exported parts in their
  declared places with OpenSCAD (never filling gaps, cutting or tipping parts
  over); it tries flat turns on the bed only.
- **Plates are provisional.** They use part outlines (convex hulls), the
  printer's margins, spacing and bed exclusion zones, and the declared brim,
  colors (room for a prime tower) and slicer supports. When any part asks for
  slicer supports, Print Handy checks plans at 0, 5 and 15 mm of support room.
  When all three give the same plates, no slice runs and supports stay an
  assumed 5 mm. When they differ, Print Handy slices only the
  `supports=slicer` parts alone (using the loaded filament, or the printer's
  default when unclear) inside the 30-second comparison limit and behind any
  active slice on the slicer lane, then replans using the printed outline
  (supports and brim included). If that slice fails or times out, the 5 mm
  provisional plan and Option 1 are kept. Prime tower room stays an assumed
  configured square, because a single-part slice has no color changes. The
  reply says whether supports and the prime tower were measured or assumed.
  A skirt is counted when the printer's own slicer profile turns one on; if
  that cannot be read, the reply says no room is kept for it. Loops the slicer
  adds for a minimum skirt length are not counted. Purge amount is unknown
  until slicing.
  Intake arranges the parts again and the slicer decides; intake does not
  read the declared color, material or print order, so choose and start them
  as listed. The search is bounded, so it finds few plates, not provably the
  fewest.
- Joints, hardware and `Requires` items are the design's words. Strength,
  heat and creep, fastener fit, thread, torque, airflow and slicer clearance
  are not measured for any option, and the reply says so. Only keep-clear
  zones, declared screw holes and the outline are compared in place. A hole the
  design does not declare is not compared.
- A declared screw hole that is kept is open, has a wall around it and a
  straight way in. That does not show that the screw fits or holds. Room for
  the screw head and a tool is not checked.
- The open area of a declared vent is a measured shape, counted on a grid. It
  says nothing about how much air flows or how cool anything stays.
- The smallest section on a load path is an area. It does not show what load a
  part can carry. Parts that touch count as one section, so a joint between
  them is not judged, and neither is the layer direction. On a very detailed
  part the planes are up to 1/384 of the path's length apart, so a groove
  narrower than that can be missed.
- The working temperature check looks at the filament only. It does not show
  that a part keeps its shape under load, or is safe near heat.
- A zone is reported as clear only when every part has a declared place and
  none is in it. An `open=` box is tested 0.05 mm in from its declared sides.
  Reference geometry in the way is a note, not a failure. An opening the design
  does not declare is not found, and a clear intake says nothing about airflow.
- The design turn's own preview shows all drawn parts side by side.
- An option over 60,000 faces is not compared, and Option 1 is kept if the
  comparison passes 30 seconds.

### The assembly review before intake

**Slice it** on a multi-part design runs the
[multi-part engineering checks](#multi-part-engineering-checks) on the part
files it is about to hand over, against the bed and build height of the
printer they are going to (in a shared channel, the printer you pick), with
the declarations above. The result is posted in the chat:

- **Any failure stops the handoff.** Nothing reaches intake, nothing is
  sliced or started, and the design waits for a change that fixes it. A
  part that does not fit the bed, an open or missing part file, a rack ear
  over its panel clearance, a left/right pair that does not match or is the
  same part twice, one part file holding loose bodies that do not touch,
  coordinates too far from the origin to be exact, placed parts that
  overlap, a printable part that needs more filaments at once than the
  target printer can use (with both numbers given), a part whose brim,
  prime tower or measured support room cannot be placed clear of a printer
  bed exclusion zone (naming the part and the zone), parts declared with
  `// Print together: [1, 2]` that cannot share one plate, or fewer than two
  structural printed parts each stop it. Test coupons and reference geometry
  do not count as structural parts, and reference geometry is not checked
  for filament count, loaded materials or prime tower fit.
- **Warnings and what was not checked are listed, not hidden.** A bed
  margin under 5 mm, a rack ear declared with no rack size, a placement
  declared for only some parts, a build height the printer's settings do
  not give, an exclusion-zone conflict caused only by the assumed 5 mm
  support room (not measured), and holes lying on their side or faces
  newly needing support in a declared `orientation=[rx, ry, rz]` are
  warnings. Needing more than one plate is noted with the provisional plate
  count (it fails only when `// Print together:` asks to keep those parts
  on one plate). Declared cantilever snaps are checked with the
  straight-snap formula `1.5 × thickness × deflection / length²` against a
  material strain limit with its named source; over the limit is a warning,
  and a snap under the limit is never called strong enough (layer direction,
  root fillets and repeated flexing are not included). A declared snap that
  could not be measured on the part is reported as unchecked, never as a
  match. Placed parts are also searched within the review's work limits for
  undeclared recesses or through holes completely covered by a neighbor;
  those are reported as "possibly covered" warnings with the part, place,
  neighbor and a suggested `// Keep clear` line, and never stop the handoff
  on their own. Open or partly covered holes are not flagged, and if the
  search hits the work limit early the review says so. When a design
  declares colors or materials, the review also warns if a declared
  material is not loaded on the target printer, if one part mixes materials
  whose nozzle or bed temperatures differ beyond the multicolor tolerance
  (giving the temperatures), or if a part needs a prime tower that does not
  fit next to it on the bed. When a prime tower does fit, a note says so.
  Purge amount always stays "not known until slicing", color matching is
  not checked, and a missing or unreadable hardware record leaves loaded
  materials listed as not checked rather than passed. A design that
  declares no colors or materials keeps the existing "colors, materials and
  purge" not-checked note. Parts with no declared placement are named as
  not checked for collisions. Every reply also lists what no check measures
  (strength, heat and creep, skirt loops and undeclared brim/purge
  tower/exclusion zones, final slicer plate packing, real slicer supports
  and hole tolerances, whether openings are intended to be open, joints,
  and the remaining material/color/purge items), so it stays unproven.
- **Reference geometry is reviewed but never handed over**, so it cannot
  be sliced.
- **It is a geometry check only.** The reply says so every time: a clean
  review does not show the parts are strong enough, safe under heat, clear
  in the slicer or sure to print. Intake's own fit, slicing and start
  questions follow, unchanged.

The two-structural-part rule belongs to generated multi-part designs. Files
you drop or link, ZIP projects and one-piece designs do not go through this
review and are not held to it.

## Honest limits

- Each turn is a real model call plus a real render: expect seconds to a
  couple of minutes per turn, and model cost per turn. Sessions are kept
  under the cache directory (`design-sessions/`) for 14 days.
- The preview and measurements are of the rendered STL: dimensions, volume,
  shell count and whether the mesh is watertight and manifold. A design
  that renders to nothing is rejected, not posted.
- The preview is a four-view sheet (iso, front, top, right) with the
  measured dimensions drawn on it; from the second turn on, the previous
  turn's sheet is shown beside the new one for comparison. If the OpenSCAD
  preview render fails, a built-in rasterizer draws the preview instead;
  if no image can be produced at all, the reply says why ("No preview:
  …") next to the measured dimensions instead of staying silent.
- Dropping a model with `/print-design` and no instruction previews the
  model exactly as dropped; no model call is made for that first look.
  If the dropped mesh is not a printable solid (not watertight, or no
  volume), the preview names the problem and **Slice it** is refused for
  that version; say a change that fixes it, or drop the file again without a
  design phrase to print it as it is, where the intake checks it on its own.
- Mesh edits (below) can only do what a mesh allows; a change that needs the
  original design's parameters is refused in plain words, not faked.

## Editing an existing model

Attach the model to the design message: drop the file in the same message as
`/print-design <the change>`, or paste a supported model-site link in it
(MakerWorld, Printables, Thingiverse, MyMiniFactory, Cults3D, Creality Cloud, Thangs,
Nexprint, MakerOnline). The
original is never modified: design works on a copy inside its session folder.

- **`.scad`:** edited in source form. The model returns the complete updated
  file, so parameters change directly (there is no separate parameter-override
  mechanism; the session file always shows the real design). If the file
  references other files (`import`/`include`/`use`/`surface`), the first reply
  says so: a design session holds one self-contained file, so referenced parts
  cannot render here.
- **`.stl`, and `.3mf` after conversion to STL:** edited as a mesh. The engine
  composes the render: its own header defines `base()` (the model being
  edited) and the model's edit body calls it. Scaling, mirroring, moving,
  adding shapes and cutting holes work this way. Changes that need the
  original design's parameters or generated structure (a thread pitch, a
  pattern) do not; the design says so in plain words instead of guessing. A
  `.3mf` is converted through the same geometry loader intake uses.
- **A model link:** the file is fetched through the ordinary link machinery
  first (MakerWorld picks its default profile; Printables, Thingiverse and
  Creality Cloud must offer one STL/3MF file (a Creality Cloud link's print
  profile names its file when it has one); Thangs, Nexprint and
  MyMiniFactory must offer one STL/3MF file too; MakerOnline and Cults3D links
  stop with their download gaps named), then edited like a dropped file.

## Saying it instead of the command

With design on and a model configured, these phrases start design
without the command (case-insensitive):

- "design me …" / "help me design …": a new part; the rest of the message is
  the description.
- "design this", "design it", "redesign this": edit the model attached to
  the message, linked in it, or the channel's recent model; with none of
  those, design asks for one.
- "edit this", "modify this", "change this": the same edits, but only when a
  model is actually there (attached, linked or recent); a bare "change this"
  with no model anywhere is left to normal chat.

Anything without a design phrase (a plain link, a plain file drop, "print
it", every existing command) behaves exactly as before, and while a design
is waiting for a revision, your next plain message is the revision, phrases
or not, unless it brings a model (see below). When design cannot run (switched off, or auto with no endpoint
configured), a message with a design phrase gets the same
"design is not set up" reply as the command, and with design forced on but
no model configured, the same "no design model is configured" reply, while
messages without a design phrase are untouched either way. The phrases work
on Telegram and Matrix exactly as on Discord; on Matrix the Slice it /
Change it / Cancel choices arrive as a numbered list you answer by number
or by typing the choice, like every other Matrix prompt.

## Printing while a design runs

A design turn can take a few minutes. Meanwhile you, and everyone else, can
keep printing:

- A model link or a dropped model file without a design phrase starts a
  normal print intake, whether the design is still working, its "What next
  for this design?" question is open, or it is waiting for your change. A
  link never becomes a change to the design on screen.
- While a turn is working, a print request such as "print 57", "print the
  last one again" or "print this on the Garage AD5X" (a phrase naming one
  of your printers) runs as usual. Commands (`/print-again`, `/print-stop`
  and the rest) always do.
- Plain text that could be a change to the design ("make it 5 mm taller")
  still gets "A design turn is already running" while the turn works, so a
  change never lands on the wrong version. Send it again when the turn is
  posted. At the open question, plain text is your answer or your next
  change, as before.
- A second `/print-design` from the same person in the same channel or
  thread is refused until the first design ends, because both would edit
  the same design session. Start the other design in a thread (each thread
  has its own design), or let the first one finish or cancel it. Other
  people's designs never wait for yours.
- Prints on other printers do not wait for a design: the design's model
  call and preview render do not use the slicing queue, and open questions
  do not hold the bot's worker threads. Slicing itself still runs one job
  at a time across all printers, because OrcaSlicer runs that overlap can
  fail; a second slice waits for the first and then starts.

## Designing in the Web UI

The [Web UI](WEBUI.md) Chat page's **Design** view (`/chat?view=design`;
`/designs` redirects there, behind the same access token as every other page) leads with a design conversation,
the same shape as the Chat page and a Discord thread: one message box,
your messages and the bot's replies in order, each turn's preview in the
thread at the turn that made it, and the Slice it / Change it / Cancel
question inline with its buttons. The first message starts the design;
every later one is the change, or the answer to the open question, so
typing "slice it", "never mind" or a choice number works as it does in
chat. Only the design is in the thread: print posts and other Chat page
traffic stay on the Chat page. The conversation is kept with the design
session, so a reload or a restart brings it back, and **New design**
starts a fresh thread while the previous design stays in the catalog,
where its own page shows its conversation and offers to continue it.
A design started in Discord, Telegram, Matrix, the Chat page or another
browser can be read there but carries on where it was started. The page
is not a second design pipeline: it submits through web chat, so the
same `/print-design` dispatch, engine, intake hand-off and confirmations
run as in Discord, Telegram or Matrix, and it needs web chat on
(`webui.chat_enabled`). While `[design]` is switched off, or no design
model is configured, the page says why, names the Settings section to
open, and shows no message box.

To edit a part you already have, use the workshop's **Upload a part to
edit** form (.stl, .3mf or .scad, with an optional change): the file is
saved to the Web UI inbox and submitted as a `/print-design` edit, so
the conversation starts from that part: the change, when given, runs
as the first turn, and with no change the part is shown as it is and
the next message makes the change. The Chat page has the same upload
form, starting the edit in the chat conversation instead. Editing a
file dropped in Discord, Telegram or Matrix works the way it always
has; the forms are the Web UI's way of dropping the file.

Below the workshop, the page is a catalog of the design sessions on the
machine, newest first: what each one is (created from a description, or
an edit with its source named), its state, how many turns it took, when
it was made and last changed, and its preview. Opening a design shows
its conversation, its final `.scad` source and downloads of the `.scad`,
the final `.stl` and the preview PNG. The catalog lists what exists on disk (the
same sessions chat works with, kept for the same 14 days), so it lists
sessions even while `[design]` is switched off.

## Multi-part engineering checks

`print_handy/core/assembly_check.py` measures a multi-part project's exported STLs and judges them against stated rules, never against a model's own claims. Every finding carries its measured evidence:

- **Each part:** watertight, manifold, consistent winding, one shell, positive volume, measured extents. A file holding bodies that cannot touch each other is not one printed part and fails (a closed cavity is only a warning). A mesh turned inside out is a warning. Coordinates of 131,072 mm or more fail, because the file can no longer resolve 0.01 mm there.
- **Bed fit on the real printer:** both flat orientations are tried. An edge margin under 5 mm is a *warning*: it is unproven until a real slice shows the skirt, brim, purge and bed exclusion zones fit.
- **Rack ears:** checked against the EIA-310 panel clearance, not just the unit pitch. A 2U ear may be 88.106 mm, not 88.9 mm. An ear with a declared placement is measured as installed, so one exported lying down for printing is still judged on its real rack height; without a placement it is measured as exported.
- **Mirrored left/right pairs** must match in extents and volume and be mirror images. The same handed part under both names fails; a pair that is neither the same nor mirrored is a warning. Pairs are found by name, and numbers tell several pairs apart.
- **Project shape:** at least two structural printable parts. Test coupons, geometry marked not-for-printing and components the manifest marks `required: false` never count, and one file listed twice counts once.
- **The manifest itself:** a schema other than `project_v1`, a repeated component id, or a declaration for a file that is not reviewed is refused. A listed component with no exported file is a warning.
- **Declared roles:** a part's role no longer has to be guessed from its file name. A `project_v1` component may declare `role` (`structural`, `coupon`, `reference`, or `rack_ear`), and `assembly_check.review` takes the manifest (or the same declarations directly) and lets the declaration win, labeled `declared` in the project-shape evidence; undeclared parts keep the file-name inference, labeled `inferred`. A part declared `rack_ear` gets the panel-clearance check because it was declared, at any height, and a declared non-ear is no longer ear-checked by the height heuristic. A declared ear reviewed without a rack size is a warning, not a pass.
- **Assembly transforms and collisions:** a component may also declare its placement as `assembly_transform` (`translate_mm` and `rotate_deg`, degrees about X, then Y, then Z; for example the reference tray's +10 mm Z offset, which loose STLs cannot carry). Placed parts are reported with their placed bounds and checked pairwise: disjoint placed bounds prove no collision; overlapping bounds get an exact interpenetration test, where flush contact is not a collision. Parts without a declared placement are named as unchecked: a review where only some parts are placed says so, and a review where none are placed still states transforms and collisions as not checked.

Against the reference design (the fixture in `tests/corpus/design/mac_mini_rack_issue_998/`), it fails both 88.5 mm ears on panel clearance and warns on the 214 mm tray's 3 mm bed margin.

A part file that is missing or is not a readable STL fails as its own finding, and the other parts are still measured.

Not checked (and said so in every summary): fastener fit, load and heat, and slicer toolpaths. Each review also carries one `not_checked` finding for each of: strength, heat and creep, slicer clearance (skirt, brim, purge tower, bed exclusion zones), plate packing, supports and print orientation, openings (holes, nut recesses, ports, air intakes), joints and fits, and materials. Nothing in a manifest removes one.

**Who calls it.** The multi-part design handoff does ([The assembly review before intake](#the-assembly-review-before-intake)): `design.review_multipart_handoff` builds the `project_v1` manifest the exported part files will become and calls `review(paths, bed_mm=..., rack_units=..., project=manifest)` on them. The comparison of build options calls the same function on each alternative first. They are the only production callers. Uploads, links and one-piece designs are not reviewed.

**Limits of the review as called.**

- Roles and placements are whatever the design declared. An undeclared part's role is inferred from its exported file name (the part's name), labeled `inferred`; an undeclared placement means that part is not checked for collisions. The review does not work out how parts should go together, and a wrong declared placement is judged as declared.
- Bed fit compares each part's bounding box with the configured `bed_mm` and `max_print_height_mm` of the target printer, flat, in either 90-degree orientation. It knows nothing of skirts, brims, purge towers, supports, bed exclusion zones or several parts sharing a plate; that is the slicer's and intake's job.
- The collision test is exact for closed meshes but has a 0.01 mm contact resolution: an overlap no deeper than that is reported as unchecked, not as clearance. Clearance between parts that do not touch is not measured.
- Mirrored pairs are found by `left` and `right` in the part names and compared by extents, volume and how the volume is distributed (moments up to the third order). Individual holes and mating faces are not compared.
- The rack check is a height against EIA-310 panel clearance. Mounting-hole positions, flange width and rail depth are not checked.
- It runs when Slice it is pressed, not on every design turn, so a design can be shown and revised before its assembly is reviewed.
- The review is bounded. A part file over 200 MiB fails unread. Pairwise tests skip a part over 100,000 triangles, and all pairs of one review share a fixed amount of work (tens of seconds at most on ordinary hardware). A pair past either limit is reported as unchecked, never as clear. The work is counted, not timed, so the same files always get the same verdict.
- Wall thickness is not measured: a hair-thin bridge between two bodies still counts as one body.
- Nothing here is evidence of strength, creep or heat behavior, fastener fit, slicer clearance or print success.
