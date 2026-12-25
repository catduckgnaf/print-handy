# Performance regressions

Print Handy has slowed down for users more than once, and several of those
slowdowns came back in another form because the fix landed without a guard
that would notice a repeat. This file is the record: what was slow, why, how it
was fixed, what now guards it, and what it taught. Read it before you touch a
hot path (G-code scans, mesh parsing, the fit search, the slice pipeline), and
add an entry whenever a slowdown is reported or found (#1392).

## When something is slow

1. **Measure the real case, not a guess.** Every job folder has `TIMING.jsonl`
   (stage timestamps, slicer time split from Python time since #993), and the
   log lines carry the intake id. Write down the gap that grew, in seconds, and
   which stages bracket it. For intake to the first Ready question, subtract
   `message_received` from `ready_question_posted`. The interval includes any
   earlier operator choices, so use the same fixture, slicer, configuration
   and host, with prompt answers supplied immediately, for comparisons. A
   failed prompt send does not record Ready. A successful send is measured
   at the adapter, not at the client display. A worker's log lines are relayed
   when it returns, so read the per-day file log for when a step really started.
2. **Profile the artifact that was slow.** Copy the job folder to a scratch
   directory inside the running container and re-run the step under
   `python -m cProfile`, never on the live archive. Then time the hot functions
   alone without the profiler: cProfile inflates pure-Python loops 1.5x to 2x.
3. **Check which release added it.** Compare against the previous release's
   numbers for the same model. For CI timing data, normalize each run by its
   runner's own speed (the median ratio over the cases that did not change):
   hosted runners differ by about 1.5x, and that alone has passed for a
   regression (#1332) and hidden one (#1347, #1388).
4. **Fix the work, not the threshold.** Remove a repeated pass, a redundant
   parse, a list that is never read. Keep every verdict the same: pin the old
   behavior with a frozen copy of the removed code and an equivalence test.
5. **Guard it by work done, not only by time.** A timing gate on small mock
   cases cannot see a pass that only hurts on a 25 MB G-code. Count the work
   (passes over the file, parses of the archive, probes) in a test, so a repeat
   fails on any runner. Timing gates stay as the second line.
6. **Record it here.** Add an entry below with the numbers, the cause (say
   "unverified" when it is), the fix, the guard and the lesson. A re-recorded
   baseline that rises names its entry here in its `reason`.

## Ledger

Newest first. "Guard" is what fails if it comes back; "none" is a known gap.

### Unreleased: the early first slice stood still while the bed fit check had the slicer (#2329)
- **Seen:** the large painted gate on `c8fc7faa5`, U1, real Orca, two runs. The color question was on screen at 3.98 and 4.22 s, and the early first slice began at 6.24 s in both. It then spent 3.3 s of its own time, 2.5 s of it on the package export.
- **Cause:** a slice worker took the slicer lane before it started. The bed fit check held that lane, which has one slot with Flatpak Orca. So work that needs no slicer waited for the slicer.
- **Fix:** when one step holds the lane and the host has room for two heavy steps (4 CPUs, 4 GiB), the early slice starts at once and prepares its input. It waits for its lane slot only before it starts the slicer (`slicer_gate`). Slicer runs still never overlap. The wait is recorded as `slicer_wait_s` and is not part of `slicer_s` or `python_s`.
- **Guard:** `tests/pipeline/test_early_slice_prepares_while_waiting_2329.py` (order, stop, other answers, a dead worker, a small host, the same slicer input) and `test_a_slice_that_waited_for_its_turn_matches_one_that_did_not` (the same G-code from real Orca).
- **Lesson:** a queue for one tool should hold back the step that uses the tool, not the preparation before it.

### Unreleased: the 3MF for the slicer was compressed twice after the export
- **Seen:** on a developer PC with the synthetic painted Bambu project of `tests/corpus/large_painted` and a stand-in slicer, the steps in `slice_model` between the finished geometry and the slicer took 2.05 to 2.16 s at 800,000 triangles and 0.60 to 0.72 s at 200,000 (two runs each). A foreign project sliced as it is took 2.26 to 3.18 s at 800,000 (three runs). The mesh was read whole three times and written whole twice. A 3MF without project settings was read once and never written.
- **Cause:** `sanitize_project_settings` and `adopt_job_settings` run one after the other on the same private copy. Both change only small settings members, and each rewrote the archive, so the unchanged mesh was unpacked and compressed again for each.
- **Fix:** in `slice_model` the first step hands its changed member to the second (`pending`), which writes both changes in one rewrite. Now 1.06 to 1.07 s painted and 1.18 to 1.36 s foreign at 800,000, and 0.43 to 0.44 s painted at 200,000. The archive the slicer gets is byte for byte the same. The namespace step still reads every member first, so a damaged file is refused at the same place.
- **Guard:** `test_slicer_input_is_rewritten_once_with_the_bytes_of_two_rewrites` counts the writes of the mesh and compares the archive with the one two separate rewrites give.
- **Lesson:** changing one small member of a zip costs a compression of the largest one. Steps that edit the same archive in a row should share one write.

### Unreleased: a chat edit that measures the model stood the bot still for seconds, up to 56 s
- **Seen:** measured on a developer PC (WSL, loaded by other work) with one synthetic mesh as STL and 3MF, as the longest gap between 5 ms event-loop ticks and the time from the message to the question, two to four runs each. At 800,000 triangles, 3MF: "lay it flat" stalled the loop for 6.01 to 8.00 s before and 0.01 s after, and the question came after 6.00 to 8.00 s before and 1.92 to 1.96 s after; "rotate it 30 degrees" 3.42 to 3.94 s before and 0.03 s after (question after 3.42 to 3.94 s and 3.35 to 3.37 s); a design edit 2.55 to 2.71 s before and 0.14 to 0.15 s after (10.18 to 10.72 s and 10.52 to 10.53 s). The same model as STL: 4.17 to 5.16 s, 1.80 to 1.92 s and 1.97 to 2.42 s before, at most 0.05 s after. A curved 3MF of the same size has thousands of face directions to try: "lay it flat" stalled for 51.4 to 55.7 s before and 0.03 s after, and its question still takes that long (51.2 to 54.8 s). At 1,000 triangles every question still came within 0.05 s.
- **Cause:** `edit_plan.enrich_plan` (chat edit, chat fix, intake fix) and the design edit's measurements before and after its turn read the mesh on the event loop, and the design edit read the edited STL twice. A thread alone did not free the loop for lay flat: `np.unique(points, axis=0)` sorts rows as opaque records and holds the interpreter lock for the whole sort (1.7 s), and `np.asarray` on compact mesh storage built every triangle as Python tuples first (0.5 to 0.6 s in one stretch).
- **Fix:** those steps run in `owned_worker.in_thread`. Lay flat takes the compact arrays as they are and finds the distinct points with `placement_numpy.unique_rows`, whose `np.lexsort` releases the lock and gives the same list. The edited STL is read once for both of its checks.
- **Guard:** `tests/pipeline/test_edit_geometry_off_loop.py` checks the thread of every mesh read and measurement in all four flows, one read of the edited file, the words of the refusals, that Stop waits for the thread and changes nothing, and that lay flat neither calls `np.unique` over rows nor walks compact storage one triangle at a time.
- **Lesson:** before moving a step to a worker process, look at what holds the lock. Two lines did here, and replacing them made lay flat three to six times faster on the flat-sided model as well, with no process to start.

### Unreleased: the bot stood still while a slice was hashed and a split plan was written
- **Seen:** synthetic G-code on a developer PC, warm cache, a 5 ms ticker on the loop. From the slice's return to the start, eight 25 MB plates held the loop for up to 1.46 to 1.53 s in one piece (three runs); 0.17 to 0.24 s after the fix. Nearly all of it was the split plan. Hashing the plates alone held it for 120 to 128 ms (37 to 39 ms for one 57 MB plate), and 367 to 491 ms (111 to 148 ms) with the CPU's SHA instructions turned off, as on older processors; 5 to 13 ms after. The time to the start did not change, and one 57 MB plate keeps gaps of about 0.18 s from other reads in that window.
- **Cause:** `write_split_plan` read every plate's G-code through `plate_estimates` inside the intake's coroutine. The hashes that bind a slice to its approval were computed there too, after the first slice, after each of the three re-slices and once more for the start target. The breakdown and estimate reads around them had moved to threads in #2193, these had not.
- **Fix:** the estimates are read through `owned_worker.in_thread` and handed to `write_split_plan`, which still writes the plan and JOB.json in one go. The same hashes, in the same places and order, go through a thread too. None was dropped: the slicing worker has already hashed the same file for JOB.json, but the file can change before the intake reads it.
- **Guard:** `tests/pipeline/test_gcode_hash_off_loop.py` (the thread, the order and the bound value for one plate, two plates and every re-slice; the same split plan as before; a cancel during the hashes or the plan's read; the same message again during a hash; a file replaced after the start hash).
- **Lesson:** move the read off the loop, not the write. Nothing is recorded until the read returns, so a cancel in the new wait leaves no approval and no half-made plan.

### Unreleased: collecting uploads and sending the sliced files hashed whole files on the event loop
- **Seen:** found by reading, then measured on a developer PC in WSL with synthetic files already in the disk cache and a CPU with SHA instructions, three runs each, as the longest gap of a 5 ms ticker. Adding one 200 MB upload to a project held the event loop for 209 to 270 ms, five uploads of 20 MB for 101 to 135 ms, one of 20 MB for 27 to 64 ms. "Send the files here" held it for 35 to 42 ms with one 57 MB G-code, and every further plate adds its own. No chat could be answered meanwhile.
- **Cause:** `upload_collection.handle` called `add`, which hashes and copies each file, directly on the loop, and `prepared_intake._deliver` did the same with `delivery.bound_artifacts`, which hashes each G-code again.
- **Fix:** both run in a thread that a Stop waits for. The gap is now 5 to 10 ms, and the answer comes after about the same time. `add` holds the collection lock while it copies, so a message that looked at a collection meanwhile would have stopped the loop on that lock: messages now take turns, in the order they arrived, before they use it.
- **Guard:** `tests/pipeline/test_file_hashing_off_loop.py` checks the threads, the messages that arrive during a copy, a Stop during it and a copy that fails.
- **Lesson:** moving work that holds a lock into a thread moves the stall to the next caller of that lock. Look for who else takes it on the loop. The size check after a Bambu package was suspected too, and costs nothing: the package is already compressed, so it is never compressed again to size it.

### Unreleased: accepting an AI fix held the event loop for the whole model check
- **Seen:** synthetic 3MF models on a developer PC, intake stubbed, 5 ms ticker, native XML counter not installed, three interleaved runs each. After intake finished, the longest event loop gap was 0.45-0.48 s at 200,000 triangles and 1.76-1.94 s at 800,000. No chat, button or timer was served in that time.
- **Cause:** an accept checks the repaired copy before and after normal intake. The first check ran in a thread, but the second ran inside `fix_session.process_turn`, which the accept called on the loop. A fix workspace is not a job folder, so no receipt shortens that check.
- **Fix:** the accept runs the second check with `owned_worker.in_thread` while it still holds the session lock, and hands the verdict to `process_turn`. The decision and the job write stay on the loop in one step. The longest gap after intake is now 8-18 ms at every size; the time to the answer is unchanged (1.79-2.00 s against 1.76-1.93 s at 800,000 triangles). STL copies were never slow here: only their header or count is checked.
- **Guard:** `tests/bot/test_fix_accept_off_loop.py` counts both checks and requires that neither runs on the loop thread. It also covers a second accept, a cancel, a replaced session, a refusal and Stop during the check.
- **Lesson:** a function that is safe in a thread for one caller can be called on the loop by another. Check every caller, and move the reading only, so the decision still sees the session as it is when the job is written.

### Unreleased: the remap slice route compressed its package twice
- **Seen:** profiling the geometry export of a synthetic painted two-part project (800,000 triangles, 67 MB of model XML, 12.5 MB zipped) on a shared developer PC. After the model is measured, the steps other than the paint rewrite and its first decode took a median of 5.4 s, now 4.2 s (4 alternated pairs in one process); without paint 6.9 s, now 5.1 s (5 pairs). A whole painted export takes about 20 s there, and other load hid the difference in its total. The largest size of the temporary files fell from 25.0 to 12.5 MB, and peak memory did not rise (1,015 to 999 MB).
- **Cause:** `slice_route.export_per_part` had `remap_package` write a staged package, read it back, moved the build items onto the bed and wrote the package again. Each write deflated the whole model and ran its own CRC pass.
- **Fix:** `remap_package` with no target returns the members it checked in memory. The route moves the build items of those, runs the integrity check and writes once. Before the file replaces the target it is synced, CRC tested and read back, and what it reads back must equal the checked members byte for byte; the final file used to get the CRC test only. Members, order, compression and refusals are unchanged.
- **Guard:** `tests/pipeline/test_remap_one_compression.py` counts the compressions of each member, compares the package with the two-write result on unpainted, painted, PrusaSlicer painted and off-center projects, and refuses a sound zip that holds other bytes than the checked ones.
- **Lesson:** a check on a staged copy says nothing about the file written after it. Change the members in memory, write once, and check that file.

### Unreleased: building a model fix froze the chat for up to 1.5 s
- **Seen:** with a 5 ms ticker beside the build, on synthetic meshes on a busy developer PC (two runs each), the longest event loop gap was 0.35 and 0.43 s for a 200,000-triangle 3MF sink, 1.54 and 1.43 s at 800,000 triangles, 0.79 and 0.80 s for an 800,000-triangle mesh repair and 0.91 and 0.67 s for an 800,000-triangle STL sink. The builds take 2 to 18 s.
- **Cause:** `ai_fix.build_fixed_copy` ran in a thread. `ET.fromstring` over a whole model, the numpy row sort in `mesh_repair.weld` and the conversion of a triangle list to an array are each one C call that keeps the interpreter lock, so the thread stopped the loop anyway.
- **Fix:** the chat repair and the three intake repairs build through `intake.worker.build_fixed_copy`, a heavy worker step. The longest gap is now 0.01 to 0.04 s at every size, with the same model bytes and report. The answer on large models does not come sooner: at 200,000 triangles the 3MF builds took 0.1 s less to 0.7 s longer, on a busy PC. A 1,000-triangle model took 0.01 to 0.12 s longer with a warm worker and 0.18 to 0.36 s longer with a cold one. The bot makes and removes the staging folder, so a Stop or a killed worker leaves none behind.
- **Guard:** `tests/pipeline/test_model_fix_offload.py` checks the worker requests of the flows, that the answer equals a direct build, that a refusal stays a `FixError`, and that a Stop leaves the job as it was.
- **Lesson:** feeding the XML in pieces would have fixed one of three holders. Find every long C call in a step before choosing between smaller pieces and another process.

### Unreleased: print list reads behind a held lock waited for each other's whole limit
- **Seen:** with the print-number registry's lock file held by another process, three simultaneous `printed_jobs()` reads (the `/print-again` list, "print N", a roast) were refused after 10, 20 and 30 s, though the limit is 10 s. With another thread of the bot holding the lock for 25 s, all three waited the 25 s. Two runs each, same figures, on a developer PC with an empty synthetic archive.
- **Cause:** the state-file lock (`state_file.locked`) takes a thread lock and then the lock file, and `wait_s` covered only the lock file. A read queued behind another read of the same process waited out that one's limit before its own began.
- **Fix:** `limit_thread_wait=True` puts both waits under the one `wait_s`, with the same `TimeoutError`. Only `printed_jobs()` asks for it: all three reads are now refused at 10 s in both cases. Writers still wait for another thread without a limit, because a refused write can lose data (a refused mint starts the print without its number).
- **Guard:** `tests/runtime/test_state_file.py` (both waits together stay inside the limit on a fake clock; a limited wait ends while the lock is still held; other callers stay unlimited) and `tests/runtime/test_print_number_followups.py` (three print list reads end while the lock is held; a mint keeps waiting).
- **Lesson:** a limit on a lock made of two locks has to cover both. Check what a refusal costs each caller before shortening a wait: a list can be asked for again, a write may not be repeated.

### Unreleased: small facts were read by walking the whole G-code, 16 times for one start record (#1476)
- **Seen:** profiled after the earlier post-slice work, not reported by a user. Synthetic Orca-shaped plates on a developer PC under load, base and new code alternated for three runs each. The start record, which is written before "Print started" is answered, took 2.97-3.26 s on a 57 MB U1 plate and 3.71-3.90 s on a 57 MB two-color AD5X plate, 1.66-1.83 s at 25 MB and 0.35-0.42 s at 5 MB. The file checks of a U1 launch without its verification took 1.36-1.71 s at 57 MB. No network or printer time is in these numbers.
- **Cause:** the start record ran one `^; key = ` search over the file for each setting and a second one for each setting it found; the engine tries `^` at every character, and the settings are at the very end. The estimate, the total grams and the prime tower check each did the same once. `_gcode_tools`, asked five times over a U1's verification and launch, split the file into a list of lines to find a few `T<n>` lines.
- **Fix:** the start record asks all its keys of one `GcodeLines` scan. A single question finds its literal words first and tries its unchanged pattern only there (`gcode_lines.search_line`). `_gcode_tools` jumps from `T` to `T` and checks the rest of that line by the line breaks `str.splitlines()` uses. Every caller still reads the text it was handed; nothing is remembered between calls and no check was dropped. At 57 MB the start record is now 0.09-0.16 s (U1) and 0.50-0.53 s (AD5X), and the U1 file checks 0.17-0.18 s.
- **Guard:** `tests/pipeline/test_gcode_fact_scans.py` counts splits into lines, whole-file searches and scans, and compares every answer with a frozen copy of the old code on every line break, every Unicode space and digit, edge cases and 20,000 generated texts.
- **Lesson:** a helper that looks like a dictionary lookup (`cfg(key)`) can be a pass over the whole file. Several questions about one text belong in one scan; one question should search for its words, not for a line start.

### 2.3.9: the model audit unpacked the same model member once per question
- **Seen:** the audit of a source in a job folder opened and unpacked `3D/3dmodel.model` five times: once for its text counts, three times in the color inventory (paint check, part list, mesh tables) and once for its own mesh report. Without the paint and `Metadata/` members the inventory read it four times (the face color check too). Measured with the audit alone on synthetic 800,000 triangle models (76 MB member with paint), Rust extension on, held to 4 CPUs of a shared developer PC, 10 interleaved pairs each: painted median 2.88 to 2.57 s (mean of the pairs -0.20 s, faster in 9 of 10), unpainted 4.52 to 4.28 s (-0.33 s, 10 of 10). Peak memory of the process: painted 245 to 213 MB, unpainted 243 to 251 MB.
- **Cause:** the part list already kept the member's bytes for the rest of the inventory, but the paint and face color checks ran before it and streamed the archive, and the mesh reader streams every member over 4 MB from the archive without looking for bytes already held.
- **Fix:** the paint check does the one read and the rest of the inventory uses it (`painted_geometry.held_member`). Nothing is kept longer than the inventory already kept it. A member that cannot be read whole is still streamed for the paint check, so a damaged file gets the same error in the same order. The resource check, the audit's text counts and its mesh report keep their own reads: the inventory works on a private snapshot of the source, the others on the source itself, and sharing between the two could pair one version of a file with another.
- **Guard:** `tests/pipeline/test_audit_one_model_read.py` counts how often one audit opens the member (painted, unpainted, and without `Metadata/`), and checks the error order for a damaged member and that a rewritten file is never served from held bytes.
- **Lesson:** a shared cache only helps the readers that ask it. When a pass already holds the bytes, check what runs before it and what streams around it.

### Unreleased: the supports question read the whole model on the event loop
- **Seen:** found by reading, then measured on a developer PC in WSL with synthetic painted 3MFs (`tests/corpus/large_painted`), three runs each. The modeled-support note held the event loop for 0.42 to 0.43 s at 200k triangles and 1.70 to 2.08 s at 800k, once per supports question. No chat could be answered meanwhile.
- **Cause:** `_prepare_link` called `modeled_supports.safe_describe`, which parses the whole model, directly on the loop.
- **Fix:** the note is read in a thread, before the slice estimates, so the wait cannot put numbers from before and after a slice finished in one question. Alone this is a partial fix: the parse is one long call that holds the interpreter lock, so the longest stall is still 0.31 to 0.36 s at 200k and 1.32 to 1.34 s at 800k. Feeding the parser in pieces, which removes most of that, is a separate change (#2307): with an early version of it the stall was 0.07 to 0.09 s and 0.26 to 0.31 s.
- **Guard:** `tests/pipeline/test_modeled_supports_off_loop.py` checks the thread, the order and the unchanged text, not the length of a stall.
- **Lesson:** measure the loop's longest gap, not only which thread runs the work: a thread does not help while one call holds the interpreter lock.

### Slash-command choices waited 8 to 30 s for their source, past Discord's 3 s
- **Seen:** found by reading the Discord paths for waits past Discord's window. Developer PC, synthetic holds, two runs, three keystrokes at once: with the print-number registry's lock file held, the job choices took 10, 20 and 30 s; with a Spoolman that accepts but never answers, 8 s and three requests; with such a Moonraker, the macro choices took 15 s and three requests. The plan folder was listed on the event loop.
- **Cause:** each autocomplete provider waited for its source's own timeout, which is sized for commands, and every keystroke started another read. Reads of the job list also queue behind each other on the registry's thread lock, so their waits added up.
- **Fix:** `_ac_rows` in `bot/client.py` runs one read per list at a time in a worker thread and waits 2 s for it. After that the last list, if it is under a minute old, or an empty one answers, while the read runs on to its own timeout and serves the next keystrokes. Same holds after the fix: 2.0 s for every keystroke and one request. Timeouts of the commands themselves are unchanged.
- **Guard:** `tests/bot/test_autocomplete_in_time.py` holds each source on an event and checks that the answer arrives before the source finishes, that three keystrokes start one read, and that no read runs on the loop thread.
- **Lesson:** a caller with a short window needs its own wait; the timeout of the thing it calls was chosen for someone else.

### Unreleased: a supports question about a large model froze every chat button
- **Seen:** measured on a developer PC (WSL, loaded by other work) with synthetic 3MF files, as the longest gap between 5 ms event-loop ticks while "does this need supports?" was answered, three runs each. One mesh of 200,000 triangles: 0.79 to 0.97 s before, 0.03 to 0.04 s after. 800,000 triangles: 3.17 to 3.27 s before, 0.12 to 0.17 s after. 200,000 triangles with a named support object: 6.78 to 7.85 s before, 0.30 to 0.38 s after. The answer itself takes about as long as before: 3.16 to 3.27 s against 3.35 to 3.56 s at 800,000 triangles, and no slower on the other two files.
- **Cause:** the question handler called both mesh checks (`modeled_supports.safe_describe` and `support_clearance.safe_analyze`) on the event loop. A thread alone still left a stall of about 1 s at 800,000 triangles: the scan for support object names parsed the whole model in one `ET.fromstring` call, which holds the interpreter lock until it returns.
- **Fix:** the answer is worked out in `owned_worker.in_thread`, and the name scan feeds the parser 1 MB at a time, so other threads run in between. 64 KB pieces kept the stall as short but made the scan slower (1.8 to 2.3 s against 1.5 to 1.8 s at 800,000 triangles): the garbage collector can run between pieces, and it ran over 800 times on the growing tree, about 0.5 s. `safe_analyze` in a thread stalled the loop for at most 0.014 s, so it needs no worker process here.
- **Guard:** `tests/bot/test_supports_question_off_loop.py` checks the thread both checks run on, that the answer is unchanged, that Stop waits for the check, that the parser is never fed more than 1 MB of the model in one call, and that pieces of any size give the result or error of a single call.
- **Lesson:** a thread helps only when the work gives up the interpreter lock. One C call over a whole file does not, however fast it is per byte; feed it in pieces, and time the whole step too, since very small pieces cost more than they save.

### Unreleased: the slot relabel split a whole G-code into lines twice
- **Seen:** found while looking at launch time on large plates, not reported by a user. On synthetic mapped AD5X plates (a developer PC, three runs each, base and new code interleaved) the two scans took 0.66-0.77 s on 57 MB, 0.28-0.35 s on 25 MB and 0.05 s on 5 MB, and now take 0.31-0.35 s, 0.11-0.14 s and 0.02 s. With a map that is already the identity, 57 MB went from 0.25-0.30 s to 0.10-0.11 s. The whole step, with its file read and write, went from 0.66-0.78 s to 0.39-0.43 s on 57 MB.
- **Cause:** `tool_renumber.used_tools` and then `relabel` each split the file into a Python string per line (2 million in a 57 MB file) and stripped every one to look at its first character. Only tool lines and comments that start with `; ` can matter; nearly every line is a move.
- **Fix:** one pattern finds those candidate lines, and the unchanged per-line rules decide on each of them, in file order. `relabel` copies the untouched stretches between edits whole. `used_tools` honors every line boundary `str.splitlines()` knows, so a file with a boundary other than LF or CRLF is still split first, at the old cost. Nothing is cached and no check was dropped.
- **Guard:** `tests/pipeline/test_slot_relabel_scan.py` counts whole-file splits (none allowed) and the comment lines checked for a tool map, and compares both functions with frozen copies of the old loops on every line boundary, tool-like text in comments and thumbnails, refused maps, raised errors and 20,000 generated texts.
- **Lesson:** narrow which lines reach the rules, not the rules. A pattern that may only match too much cannot change which spool prints a color.

### 2.3.9: the model audit slows when it shares a small CPU budget (#2167, #2285)
- **Seen:** on an 800,000 triangle painted project the audit took 0.98 and 1.34 s longer once it ran beside the support clearance and bed fit checks. Reproduced with the synthetic model of `tests/corpus/large_painted`, native kernels loaded, real heavy workers held to 4 CPUs on a busy developer PC, no OrcaSlicer, 4 interleaved pairs: the audit alone took 6.12, 2.83, 3.15 and 3.58 s, beside the other steps 7.24, 3.32, 3.39 and 4.26 s. With 24 CPUs to share there was no slowdown.
- **Cause:** cores, not a lock or a shared lane: each step is its own process, and the audit has the most work. A third of it was the placement report, which tested all 400,000 points against every edge of the octagon in each of five orientations, then listed tens of thousands of survivors as tuples and read them back into an array.
- **Fix:** `placement_numpy._surely_inside` settles most points with two interpolations over a slightly smaller polygon; only the band along the outline meets every edge, so the mask is the same bit for bit. The octagon is now a stage of `_prune`, on arrays. The report went from 0.84, 0.99 and 0.94 s to 0.37, 0.34 and 0.27 s. The audit alone took 4.53, 2.55, 2.26 and 2.70 s, beside the other steps 4.32, 2.86, 2.94 and 2.78 s.
- **Guard:** `tests/pipeline/test_placement_numpy.py::test_the_hull_tests_only_the_outline_against_every_edge` counts the per-edge tests; `test_the_inside_mask_equals_testing_every_point_against_every_edge` holds the mask to the plain test.
- **Lesson:** overlapping steps saves only what the cores can carry. When a step slows beside others, make the step itself smaller before changing the order.

### 2.3.9: "Extend underside" and "Flatten (sink)" froze every chat while the mesh was rewritten
- **Seen:** no user report; found by reading the intake and timed on synthetic meshes on a developer PC, two runs per case (STL and 3MF, both buttons). The longest event-loop stall per press was 0.54 to 0.96 s at 50k triangles, 1.8 to 3.2 s at 200k and 5.5 to 19.6 s at 800k. Nothing else the bot serves, buttons included, was answered during it.
- **Cause (timed step by step):** `_prepare_link` called the repair, the hash of the rewritten source and `support_clearance.safe_analyze` directly on the event loop. The repair is most of it: pure-Python XML or per-triangle writes. A thread was not enough: with only the repair in a thread, an 800k mesh still stalled the loop for 1.8 to 2.4 s, because that code holds the GIL.
- **Fix:** the repair and the analysis run in the heavy worker's general lane and the hash in a thread; the longest stall is 0.02 to 0.07 s at every size. The work itself is not faster, and two worker starts add about 0.4 to 0.8 s to a 50k repair. A worker can be killed part-way and the STL repair writes in place, so all three steps use a copy beside the source, which replaces it (`os.replace`) right before JOB.json is written, with no await between them. If that write fails, the original source is put back.
- **Guard:** `tests/pipeline/test_mesh_repair_off_loop.py` presses both buttons in the real intake flow: no step on the loop's thread, repair and analysis sent to the worker, bytes and result equal to a direct call, and source and JOB.json unchanged after a killed worker, a failed repair, a failed JOB.json write or a Stop. It checks threads and worker requests, not time.
- **Lesson:** before moving a step that rewrites a file into a process that can be killed, make it write a copy and swap that in at the end.

### Unreleased: exporting a large painted model decoded the same paint codes for every triangle (follow-up to #2285)
- **Seen:** the geometry export of the synthetic gate model (800,000 triangles, 480,000 painted, 4 distinct codes, all four colors kept) for the AD5X, on a developer PC shared with other work, native extension built, three interleaved pairs: 27.3, 25.4 and 14.7 s before, CPU 21.8, 21.2 and 14.7 s. Counting paint states and rewriting paint codes took 6.9 s of the quietest run.
- **Cause:** `painted_geometry.paint_states_in` and `rewrite_paint_bytes` parsed the `paint_color` text of every triangle in Python, although a painted model repeats a few codes hundreds of thousands of times. Only the package remap runs them (the slice route that keeps the source project, and the editable export). The Snapmaker U1 slices the rebuilt export, which already remapped each code once (#2152).
- **Fix:** both decode a distinct code once per pass; the census multiplies by how often the code occurs. The same three pairs after: 19.2, 11.5 and 11.8 s, CPU 16.7, 11.4 and 11.8 s. The two passes went from 6.9 s to 4.1 s in the quietest pair. The package is byte for byte the same apart from the zip timestamps. With 350,500 distinct codes among the 480,000 (the worst case) the time is within the noise and it holds about 65 MB more.
- **Guard:** `tests/pipeline/test_paint_decoded_once_per_code.py`: the number of parses per distinct code, and the census, the rewrite, the refusals and the exported package against the frozen per-triangle code.
- **Lesson:** when one route gets a fix, check the other route for the same loop: #2152 fixed the rebuilt export and left the remap.

### 2.3.9: the tool map line was found by walking the whole G-code, about five times a job (#1476)
- **Seen:** measured again after #1392, on synthetic Orca-shaped plates on a developer PC under load, with the Rust bounds extension built, base and fix alternated for three runs each. On a two-color AD5X plate one read of the map took a median of 87 to 99 ms at 25 MB and 181 to 224 ms at 57 MB. A mapped job reads it about five times: at verification, for the Ready summary, twice at launch and for the start record.
- **Cause:** `tool_map.parse` split the file into a list of lines and tested each one for the map prefix in Python, to find one line near the top.
- **Fix:** search for the prefix and check only that a line starts there, by the same line breaks `str.splitlines()` uses. Every caller still parses the text it was handed; nothing is remembered between checks. One read is now 5 ms at 25 MB and 11 ms at 57 MB. Run medians at 57 MB: the full verification after a slice went from 886-1081 ms to 719-781 ms, the launch checks up to the upload (full verification included) from 2479-2837 ms to 1950-2060 ms, and the offline verification of a U1 plate, which has no map line, from 790-817 ms to 620-660 ms. The network and the printer are not in these numbers.
- **Guard:** `tests/pipeline/test_tool_map_scan.py` (the map is found on a text that refuses to be split into lines, directly and through the AD5X launch map check; map, refusal type and wording equal a frozen copy of the old walk on every line break, edge cases and 20,000 fuzzed texts).
- **Lesson:** a pass that is cheap once is not cheap at every caller: count the callers of a whole-file read, not only its own time. The 4.2 s and 3.0 s medians in #1476 came from older production data; on this setup no single post-slice or launch pass is over 1 s at 57 MB any more.

### 2.3.9: `/print-colors <job>` prepared its questions on the event loop
- **Seen:** found by reading the code, then measured; nobody reported it. A synthetic painted 3MF (243,602 triangles) with no stored inventory froze the event loop, and so every chat, for 4.00 and 4.15 s before the first question. Finding a job by title among 500 froze it for 0.10 and 0.09 s. A developer PC with other work running, two runs each.
- **Cause:** the handler looked the job up in the archive and read the printer record, and `discord_color_intake.collect` inventoried the source and grouped its colors, all directly on the loop. The command asks neither the printer nor Spoolman, so no network timeout bounds it: a print number can wait 10 s for the number registry's lock, and the 3MF work has no deadline.
- **Fix:** the work before a question runs through `owned_worker.in_thread`. The longest stall is now 0.51 and 0.43 s on the painted file and 0.01 s or less for the lookup. The question does not come sooner. The save stays on the loop: it reads JOB.json, checks it and writes it back, and in a thread another handler's write in between would be lost. It reuses the inventory of the same command and held the loop for 0.006 s on the painted file; it still hashes the source twice, so it grows with the file size.
- **Guard:** `tests/pipeline/test_discord_color_intake.py` records the thread of every read before a question, pins the slot saved for each part, and checks that a job write made during those reads is kept. `tests/pipeline/test_discord_color_hook.py` covers the job lookup, the printer record and a second tap during the lookup.
- **Lesson:** split a slow command at its writes. Reads can leave the loop; a read, check and write of a shared file cannot, unless every writer takes the same lock for all three.

### 2.3.9: a tap on an expired Discord question waited for a message edit before it was answered
- **Seen:** code reading, then a synthetic run on a developer PC: a 500-entry prompt ledger and a channel edit held for 4 s. Press to acknowledgement took 4.17, 4.13 and 4.10 s before, and 0.015, 0.014 and 0.004 s after. Discord allows about 3 s, then shows "This interaction failed". No field report was measured.
- **Cause:** the press on a question that timed out, or was posted before a restart, first removed the dead buttons with an ordinary channel message edit and only then replied. discord.py waits out rate limits inside that call and sleeps 1, 3, 5, 7 and 9 s between tries on a server error, so the edit alone can outlast the window.
- **Fix:** the buttons are removed by the interaction's own response (`response.edit_message`), so the edit is the acknowledgement; the same private explanation follows. The channel edit remains for a press that was already acknowledged, or whose response Discord did not take.
- **Guard:** `tests/bot/test_stale_prompts.py::test_a_stale_press_is_acknowledged_before_the_buttons_are_removed` holds the edit on an event and checks that the press was already answered, and that a second tap meanwhile changes nothing.
- **Lesson:** a Discord call is slow work too. Nothing but the acknowledgement itself may be awaited before the acknowledgement.

### 2.3.9: plain-language spool questions froze every chat while Spoolman answered
- **Seen:** a loopback fake Spoolman that takes 1 s per request, on a developer PC, two runs each. "How much purple PLA do I have?" stalled the event loop for 2.03 and 2.04 s and read the same spool list twice; a help question stalled it for 1.01 s both times. With a Spoolman that accepts and never answers, the stall was 16.02 and 16.03 s (two 8 s timeouts), and a message in another chat waited just as long.
- **Cause:** `BotCore._natural_language_answer` called the synchronous `natural_language.answer()` on the loop. It reads the spool list to learn the owner's colors and brands, and the answer function then read the same list again. Discord, Telegram, Matrix and Web Chat share this path.
- **Fix:** parsing stays on the loop; the reads and the wording run through `owned_worker.in_thread`, one turn per chat so answers keep their order and a follow-up sees the question before it. The answer reuses the list already read. A failed read is still tried again, as before. Longest stall afterwards: 0.018 s or less in every run, and the other chat's reply took 0.014 s or less. The spool answer took 1.03 s instead of 2.03 s; an outage still takes 16 s to report, in that chat only.
- **Guard:** `tests/bot/test_spool_question_offload.py` holds a request open until another chat is answered, checks the thread on each platform, and counts one read per question with the wording pinned.
- **Lesson:** an `async` wrapper around a synchronous answer still blocks. Follow the call down to the socket.

### 2.3.9: "Which plate is next?" read every plate once per plate (#2230)
- **Seen:** synthetic plates on a developer PC (Linux, Python 3.12, other work running; two runs before, at least three after): eight 25 MB plates held the bot 12.3 and 12.4 s before the question appeared, four 57 MB plates 7.0 and 7.1 s. Not measured on a live install.
- **Cause:** a plate's label looks its job up with `find_job`, and `plates_of` then reads the whole G-code of every plate in that job for its time and grams, so N plates cost N x N reads (twice that when each plate prints with several slots). `/print-next` and the "Which plate prints first?" question after a split slice both did this on the event loop, so every chat and button waited too.
- **Fix:** `_plate_facts` reads a plate once per file identity (path, size, mtime) for its time, total grams and per-tool grams, and its searches start at the line that holds their words. Both questions run it in a worker thread. The same plates take 0.26 to 0.29 s and 0.40 to 0.44 s, with the loop held 0.04 s at most. The labels are identical, and the hash checks before a start still read the file.
- **Guard:** `tests/pipeline/test_plate_question_reads_off_loop.py` (one read per plate for 20 plates, a rewritten file is read again, both questions stay off the main thread, the shortened searches match the full ones).
- **Lesson:** a display helper that looks harmless for one item can hide a pass over all of them. Count reads for the whole question, not for one label.

### 2.3.9: Discord timing profile drift on EPYC 9V45 (cause unverified)
- **Seen:** CI run 50535901060, `discord-timing` artifact, median of 5 on AMD EPYC 9V45. The per-CPU profile has 94 raised metrics across 81 cases versus the prior profile recorded for 2.3.4. The largest individual rise is 0.19 s; the default baseline and other CPU profiles are unchanged.
- **Cause:** unverified; no case-specific runtime cause was isolated across the release-range changes. Each raised case retains `raised_from` and a fresh reason in `tests/corpus/timing_baseline.json` under `by_cpu["AMD EPYC 9V45 96-Core Processor"]`.
- **Fix:** none claimed; this is a measurement re-record, not a code change.
- **Guard:** `discord-timing` and its existing 0.35 s minimum slack and cumulative-drift rules; thresholds are unchanged.
- **Lesson:** keep CPU-specific data separate and disclose unexplained drift rather than letting it silently affect the default profile.

### 2.3.9: /print-again and the start post read whole plates on the event loop
- **Seen:** synthetic plates on a developer PC (Linux, Python 3.12, other work running, so runs vary; the quietest two runs each way): after the Start tap on a 57 MB plate the bot was held 0.45 and 0.44 s for the estimate, and 0.48 and 0.43 s more for the start post. With four 25 MB plates in the job the start post held it 0.84 and 0.80 s. Not measured on a live install.
- **Cause:** `/print-again` read the G-code on the loop for the estimate, and again for the figures in a several-copies or next-copy question. `_announce_command_start`, which the plate, Print as sliced and Retry buttons use too, called `find_job` there, and that reads every plate of the job.
- **Fix:** those calls run in a worker thread through `owned_worker.in_thread`. Order, wording and the hash checks before a start are unchanged. The same plates hold the loop 0.20 to 0.22 s, and 0.10 to 0.11 s for the four-plate start post. The rest is Python's interpreter lock: one search over a whole plate keeps every other thread waiting until it ends.
- **Guard:** `tests/runtime/test_print_again_off_loop.py` (no plate is read on the main thread; a second command, a second tap or a shutdown during a read starts and announces nothing more).
- **Lesson:** a thread frees the loop only between long C calls. Measure how long the loop is held, not only which thread does the work.

### 2.3.9: real-Orca first-prompt rises below same-runner repeat ranges (cause unverified)
- **Seen:** CI run 50535901060, `slicer-timing-real` artifact, median of 3 on Intel Xeon 6975P-C. `plates-multicolor/direct` first-prompt rose 0.07→0.08 s and `witch-ghost-cults3d/direct` rose 0.05→0.06 s.
- **Cause:** per-run cause is unverified. The 0.01 s median rises are smaller than the same-runner three-repeat ranges: 0.035 s for `plates-multicolor/direct` and 0.113 s for `witch-ghost-cults3d/direct`. The raised entries retain `raised_from` and record that context in `tests/corpus/timing_baseline_real_slicer.json`. The older 91-run spread is not used to explain these CPU-profile-specific rises.
- **Fix:** none claimed. The real-Orca leg remains reporting-only for 2.3.9: the leave-one-out baseline still has 1,838 failing pairings of 8,190 at 10% tolerance and 1.0 s slack.
- **Guard:** reporting-only real-slicer comparison and its variance record; no promotion to a required gate.
- **Lesson:** a clean individual run is not enough to promote a noisy timing leg when the leave-one-out criterion still fails.

### 2.3.7: real-Orca witch-ghost wall time +0.33 s on the EPYC 9V74 runner since 2.3.4 (cause unverified)
- **Seen:** `main` CI run 45431783584 at 6f44cc1 (`slicer-timing-real`, AMD EPYC 9V74), the first candidate baseline run for 2.3.7, measured `witch-ghost-cults3d/direct` at 13.30 s wall (repeats 13.30, 13.19, 13.32 s) against the 9V74 profile's 12.97 s, recorded for 2.3.4 from run 43685401435. That is +2.5%, inside the leg's +10% +1.0 s reporting limit, and outside this job's own 0.13 s repeat spread. The two other proposed raises in that run were not slowdowns: `plates-multicolor` fit check 0.0157 s rounds to 0.02 s against 0.01 s, and `stl-single-part` fit check 4.835 s rounds to 4.84 s against 4.83 s, inside its 4.79 to 4.87 s repeats.
- **Cause:** unverified. It is not the OrcaSlicer 2.5.2 upgrade (#1875): run 45317564701 at b52b371, on the same CPU and still on Orca 2.5.1, already measured 13.26 s. It lies somewhere between 2.3.4 (595ef05) and b52b371; no bisection was run.
- **Fix:** none. The real-Orca leg is reporting-only. The 2.3.7 baselines were recorded from the later run 45438378964 at 453d90d (#1873 merged after 6f44cc1), whose real-Orca leg drew an Intel Xeon 6975P-C and became that CPU's first profile. The 9V74 profile was not re-recorded for 2.3.7 (deferred on release checklist #1870), so its 12.97 s baseline stands and keeps reporting the rise on that runner.
- **Guard:** the real-Orca leg's warning past +10% +1.0 s (reporting only); none blocking.
- **Lesson:** compare against an earlier run on the same CPU before naming the newest change: the obvious candidate here, a new Orca, was already ruled out by a run from earlier the same day.

### 2.3.2: the Ready question waited 26 s after OrcaSlicer on a large single-color job (#1392)
- **Seen:** a 25 MB, 1.16M-line single-color G-code (the lantern at the designer's 0.20 mm layers and gyroid infill): OrcaSlicer took 9.6 s, then 26 s passed before the Ready question.
- **Cause (profiled in the container):** post-slice Python passes over the file. The ZMod finalize ran twice: `slice_model` finalizes with the one-slot map built from `filament_slot`, and every single-color caller in `jobs/slice.py` then called `finalize_multicolor` with the same map, re-normalizing the whole file for identical bytes (5.1 s). `slice_guard.post_slice`'s bed check parsed every word of every move into a dict and kept a list of every point (10.0 s for the whole guard, 6.2 s of it the bed loop). Neither was new in 2.3.2; the designer's settings made the G-code larger, so every pass cost more.
- **Fix:** `finalize` returns early when the file already carries a valid checksum and exactly the map and color lines it would write; the bed loop reads only X and Y (4.7 s).
- **Guard:** `tests/pipeline/test_finalize_once_1392.py` (one normalization per single-color slice, byte equality with a full re-finalize, the bed verdicts against the frozen old loop).
- **Review correction:** the first-round early return trusted a file that carried a valid MD5 and Print Handy's own map lines. Both can be written by hand, so a crafted file skipped the start-heater normalization and the material and tool checks. The second round removes it: every finalize runs in full again, made cheap instead (1.7 s on the lantern, from 5.1 s), and an unchanged result is not rewritten. Guarded by the two crafted-file tests in `test_finalize_once_1392.py`, which fail on the first-round code.
- **Second round (same issue):** timed on the same G-code in the container, the passes after OrcaSlicer went from about 15 s to 3.6 s:
  - `post_slice` 8.5 s to 1.2 s. The bed loop moved to a Rust port in the bounds extension (`native/bounds/src/bed_scan.rs`, 4.7 s to 0.18 s), with the Python loop kept as the contract and fallback under the bounds parser's rules (ASCII only, version handshake, golden self-check). The settings regexes run only on comment lines with an `=`, the filament-ID search only when there are no IDs to check, the time-estimate search looks at both ends of the file first, and the tool scan reads only lines that start with a T or a blank.
  - The ZMod start-code checks (`native_startup.valid` and `normalize`) 0.9 s and 1.7 s to 0.4 s each: they built a list of every command line to read one `START_PRINT` and its neighbors.
  - `GcodeLines._scan` (offline verify) 1.1 s to about 0.2 s: a `^`-anchored regex is tried at every character; one led by a newline jumps from line to line.
  - The approved-baseline config read 0.8 s to 0.45 s (only comment lines with an `=`).
- **Guard (second round):** `tests/pipeline/test_native_bed_scan.py` (Rust and Python agree on every fixture and on fuzzed G-code; the dispatcher uses the extension when it is built; the time-estimate search never reads the whole file when the footer has it; tool scan and time check against the old whole-file regexes), `tests/pipeline/test_native_startup_1392.py` (the start-code checks against a frozen copy of the old code), and the existing `tests/core/test_gcode_lines_equivalence.py`.
- **Lesson:** large real artifacts expose costs the mock timing cases never see. Two callers each doing "the safe thing" made the same pass twice. Skipping a safety pass because a file looks already processed is a trust decision, not an optimization: make the pass cheap instead. Python's `re` scans about 20 MB/s when it has to try a match at every character: on a 25 MB file each whole-text `^` search is a second, so find candidate lines with plain string operations first.

### 2.3.2: shrink-question intake +0.27 s (#1378, accepted in #1388)
- **Seen:** `must-shrink` and `stl-must-shrink` rose from about 0.44 s to 0.71 s (about 1.5x after normalizing for runner speed).
- **Cause (isolated in #1396):** timed 5 rounds each on the trees before and after #1378 (must-shrink median 1.10 s to 1.31 s, stl-must-shrink 0.73 s to 0.95 s, all of it between the answer and the slice start) and profiled: #1378 added `_refresh_posed_clearance`, which re-runs the support-clearance analysis (`support_clearance.posed_report`, about 0.28 s on the case) for the pose the job prints. A shrink scales every gap, so the report made at intake for the full-size pose is wrong for it.
- **Fix:** none; accepted. It is a correctness fix from the #1373 review, it runs only when the pose changed, and the rasterizer is already vectorized.
- **Guard:** the gate's drift limit; the rise is under its 0.35 s floor.
- **Lesson:** an absolute slack floor hides slowdowns on short flows; normalize per runner to see them. Not every rise is a defect: name the work that was added and decide.

### 2.3.1: Discord-flow overhead +50% since 2.2.9 (#1349, cause #1343, fixed by #1352)
- **Seen:** islands-144 0.87 s to 1.35-1.42 s; witch-ghost 1.43 s to 1.78-1.93 s.
- **Cause (bisected, 12 samples per commit):** after #1343 moved the handlers, loading the plugin recompiled every handler (1.5 ms to 120 ms per load), mostly a harness cost.
- **Fix:** #1352 caches the compiled handler bodies.
- **Guard:** `test_no_case_stands_past_the_drift_warning_on_main`; the drift check refused the re-record that would have hidden it.

### 2.3.0: baselines recorded on a fast runner (#1347, reverted by #1350)
- **Seen:** main went red on four cases after the re-record.
- **Cause:** the source run landed on a runner about 30% faster.
- **Guard:** process: the runner CPU is recorded in every timing artifact, and the release checklist requires the release commit's run on a runner at baseline speed.

### 2.3.0: a timing "rise" that was runner hardware (#1332, #1335)
- **Seen:** the same commits fell into speed bands about 1.6x apart over 28 runs; every phase scaled together.
- **Fix:** `time_corpus.cpu_model()` records the runner CPU.
- **Lesson:** record the CPU and compare like with like before blaming code.

### 2.2.x: the speed plan (#1153; #1165, #1222, #1250, #1264, #1335)
- **Seen:** a linear scale search of up to 54 probes of 4-6 s each; 0.6-1.1 s of cold Python per heavy step; Web UI status running the doctor on every request; painted fit 10-17 s.
- **Fix:** bisected scale search (about 12 probes), lazy imports (printers import 601 ms to 61 ms), the warm heavy worker, a cached status, painted fit 4.5-5 s.
- **Guard:** `test_sizing.py::test_largest_fitting_scale_matches_the_linear_walk_with_far_fewer_probes`, `test_lazy_registry.py`, `test_working_signal.py`, `tests/perf/test_perf_gate_1153.py`, `tests/pipeline/test_slice_reads_1153.py` (the slice reads its G-code once for its checks).

### 2.2.5-2.2.7: re-records hid real slowdowns (#1142; #1139, #1170, #1188)
- **Seen:** mock first prompt 0.01 s to 0.13-0.39 s and real witch-ghost +62% (#943); assembly cases +20-30% (#1073), each re-recorded with a copied reason.
- **Cause:** a flat 0.5 s slack could not fire on sub-second cases. #943's mock rise was the intake reorder (by design), its real rise runner noise; #1073 was real, spread intake work, no single culprit.
- **Guard:** `timing_gate.py`: slack max(0.35 s, 10%), a fresh reason of 20+ characters on every raise, cumulative drift against `original` (warn at +25%, fail at +50%).

### 2.2.5: large-slice post-processing (#925, fixed by #929 and #931; #952)
- **Seen:** a 54 MB tree-support slice: about 58 s in Orca plus about 99 s in Python (finalize scan 25 s, verify 37 s, a duplicate verify at print-now 17.4 s, packaging 19.5 s).
- **Fix:** single-pass tool scans, a verified-artifact reparse skip at launch, head/tail metadata reads, zip level 1. #952 then found the live re-slice still slow because #925's proposed savings had been read as #929's shipped ones (checklist audit A11); #993 split slicer time from Python time in `TIMING.jsonl`.
- **Guard:** `tests/perf/test_perf_gate_1153.py::test_verify_scan_perf_gate` (synthetic plate, ratio based); the real-slicer `stl-large-plate` case (reporting only).
- **Lesson:** keep proposed savings apart from shipped ones; a large real-slicer case must count, not just report.

### 2.2.x: per-line regex recompilation on a huge plate (#742)
- **Seen:** a 347 MB, 12.5M-line plate: 238M `re._compile` calls (187 s) plus 125M enum unwraps.
- **Fix:** regexes compiled once.
- **Guard:** none at that scale.

### 2.2.x: AD5X "slow start" of 31-47 s (#739, #745)
- **Seen:** every start since 10-30 took 31 s or more; two prints were reported failed but printed.
- **Cause (printer logs):** screenless ZMod homes, runs KAMP and loads filament inside the start request (up to +239 s); the 30 s client timeout produced the "31 s". `_wait_printing` also missed the `3mf_print/` name.
- **Fix:** #745 and #739's progress messages; #691/#698 for the false failures.
- **Guard:** recorded-response replay tests; no timing guard. A slow start is often the printer, not Print Handy.

### 2.2.0: Orca hangs at the container PID limit (#631)
- **Seen:** "Orca fit probe timed out".
- **Cause (live):** thread pools sized to the host's 72 CPUs under `--cpus 2`; pids reached 256 of 256.
- **Fix:** pools sized to the cgroup quota (`core/resources.py`); a named `ResourceLimitError`.
- **Guard:** resources unit tests; no timing guard.

### 2.1.x: fit checks of 36 s and 280 s (#634, #601)
- **Seen:** a desk organizer fit check about 36 s; the Duplo fit about 280 s.
- **Cause (cProfile):** the 3MF re-parsed 45 times (89 s) and O(n*m) hull packing (69-138 s); no-op rearrange and split searches on a single body.
- **Fix:** #601 (41 s with real Orca), #634 (about 12 s).
- **Guard:** the mock `fit_check_s` timing, small cases only.

### 2.0.x: huge-mesh audit hang (#188)
- **Seen:** a 1.06M-triangle 3MF sat in the audit for 15+ minutes, then failed.
- **Cause (faulthandler):** `placement_candidates` re-rotated every vertex for about 1,750 candidates.
- **Fix:** #188 (27 s for that step) and a large-model notice.
- **Guard:** `tests/core/test_large_model_notice.py` only.

## Guards and what they cannot see

| Guard | Measures | Blind to |
|---|---|---|
| `discord-timing` (`tests/corpus/timing_gate.py`, `timing_baseline.json`) | mock-slicer intake: wall, first prompt, fit check, medians of 3 | real Orca time, large G-code, rises under 0.35 s, runner speed differences |
| `slicer-timing-real` (`timing_baseline_real_slicer.json`) | six real-Orca cases incl. `stl-large-plate` | reporting only; seconds of noise |
| `tests/perf/` | in-process ratio gates on synthetic meshes and plates, with work-done checks | end to end flow, real model sizes, container limits |
| Work-count tests (`test_slice_reads_1153.py`, `test_finalize_once_1392.py`, probe counts) | passes, reads and probes per operation | anything not counted |

Not guarded at all: printer start latency, production startup time, models over 1M triangles or G-code over 50 MB end to end, behavior under a container CPU or PID cap.
