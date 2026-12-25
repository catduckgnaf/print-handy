# Copies to Ready benchmark (#1779)

`elf_ready_bench.py` times the span Discord reports as "copies chosen to Ready" for one
MakerWorld 3MF. It drives the real `prepared_intake.prepare_link` flow: the real background
slice (Orca CLI, `jobs_slice.slice_job`), the speculative with-supports slice when the flow
launches it, the support coverage check and the Ready question. The site download, the
printer hardware record, the answers to every question and Moonraker (a loopback fake that
answers the slice-time printer check) are canned. Spoolman points at a closed loopback port.
Sockets to anything but loopback raise. It never uploads or starts a print: the run ends when
the Ready question is posted and is answered with its Cancel button.

## Inputs

- `--source`: the 3MF the intake would download.
- `--job-record`: the archived `JOB.json` of a real intake. It supplies the model inventory,
  the hardware record and the color decision. The color decision slot must be an integer.
  Elf shorts: slot 3, red PLA, Spoolman spool 24.
- `--copies` (default 2), `--out` (JSON report), `--workdir`, `--timeout`.
- `--think` (default 0): seconds before the fake chat presses "Use these colors".

## Run it (the test host, never a workstation)

Orca is in the Print Handy image, so run in the image with the checkout mounted over `/app`
code and the network disabled:

```sh
B=$HOME/print-handy-test/<bench-dir>   # holds app/ (the checkout), in/source.3mf, in/JOB.json, out/
timeout 900 docker run --rm --network none --entrypoint sh -v $B:/b -w /b \
  -e PYTHONPATH=/b/app -e BENCH_HEAD=$(git -C <checkout> rev-parse --short HEAD) -e HOME=/tmp/benchhome \
  ghcr.io/catduckgnaf/print-handy:develop -c \
  "mkdir -p /tmp/benchhome && cd /b/app && python scripts/bench/elf_ready_bench.py \
   --source /b/in/source.3mf --job-record /b/in/JOB.json --out /b/out/run1.json --copies 2 \
   --workdir /tmp/work-run1"
```

Exit code 0 means a report with a Ready time was written.

## Report

- `copies_to_ready_s`: copies answer delivered to the Ready question posted. `link_to_ready_s`: link to Ready.
- `slices.<first|supports>`: `slicer_s` (Orca), `python_s` (Print Handy's own work),
  `prepare_s` (inventory + geometry + other prepare work), `python_subphases_s`, `wall_s`, `verify_s`.
- `variants`: whether the with-supports slice launched, why not when it did not (the designer's
  support setting kept, no floating-region warning), and whether its G-code is identical to the
  first slice's (comparison ignores timestamp and generator header lines).
- `coverage`: the preview support coverage check (`elapsed_s`), when it ran.
- `gcodes`: digests and the `enable_support` flag of each G-code, read from a copy of the job
  folder taken when Ready is posted (Cancel deletes the sliced files).
- `timing_stages`: every `TIMING.jsonl` stage of the run.

The timing varies by a few seconds between runs; compare two or more runs per head.

## Large painted slice budget (CI gate)

The CI job `large-painted-slice-budget` (`.github/workflows/ci.yml`, #2147) runs this bench on
a synthetic model twice for the Snapmaker U1 and twice for the AD5X, then checks every stage
against a budget. It is blocking. The U1 runs are paired with the revision before #2177 (#2217), and
one more run per printer uses a flagged model (below).

- **Model**: `python -m tests.corpus.large_painted.make_model OUT.3mf [--size full|small|N]`
  writes a Bambu Studio style 3MF: four closed tori, 800,000 triangles at `full` (70 x 70 x
  36 mm), 60% of them `paint_color` painted across four states (`4`, `8`, `0C`, `1C`), Bambu
  configs, mostly-CRLF line endings and a double-escaped `Description` (`&amp;lt;p&amp;gt;`).
  That `&` once sent the whole model off the `mesh_fast` path (#2147); keeping it makes a return of that decline a budget breach.
  Stdlib only, deterministic, generated at run time; never commit the output.
- **Flagged model** (#2166): `--floating-bar` adds one unsupported bar 10 mm above the bed. Orca
  reports it, so the with-supports preview and the coverage check run. Reports `u1-supports` and
  `ad5x-supports` are held to `supports_slicer_s`, `supports_python_s` and `coverage_s`. CI's Flatpak
  Orca runs one slicer at a time, so these are the serial preview's times.
- **Job records**: `python -m tests.corpus.large_painted.make_job {u1|ad5x} OUT.json` builds
  the `--job-record` from the sanitized fixture `tests/pipeline/fixtures/printer_hardware.json`.
  Its docstring lists each field the bench reads. The loaded spools match the model's four
  author colors, so the intake proposes a complete mapping and the bench takes "Use these
  colors": all four painted colors reach the slice (`per_part`), not `single_color`.
- **Budgets**: `tests/corpus/large_painted/budgets.toml`, one table per printer, stages
  `audit` (source_checked to audit_done), `inventory` (slice_start to inventory_done),
  `python_s`, `printer_guard_s` (U1), `choice_to_ready_s` (the copies answer, or for a multi-color job the first "Slicing." prompt, to Ready) and `total` (link to Ready). A
  stage passes when `value <= ratio x slicer_s` **and** `value <= ceiling_s`, `slicer_s`
  being the same run's Orca time. A missing stage, a missing `slicer_s`, a run that never
  reached Ready or a report error fails.
- **Checker**: `python -m tests.corpus.large_painted.check_budget u1.json ad5x.json --budgets
  tests/corpus/large_painted/budgets.toml [--summary FILE]` prints a markdown table; exit 1 on
  any failure, 2 on unreadable input. A report's label is its file stem or `label=path`.
- **Depends on #2148-#2151**: the stage rows come from #2149 (before it the merged route wrote
  nothing after `inventory_done`), and the budgets are recorded with all four #2147 fixes. On
  the code before them every check fails; with #2149 alone the U1 guard, inventory, audit and
  totals still breach. This PR is merged after those four.
- **What each budget catches** (#2147 causes): the U1 guard re-parsing its G-code
  (`printer_guard_s`, `python_s`); a fast mesh reader declining the model (`inventory`,
  `audit`); source work repeated per process (`audit`, `inventory`); a slice route that stops
  writing rows (any missing stage fails); a large painted model getting slower anywhere
  (`choice_to_ready_s`, `total`).
- **Re-recording**: take both reports from the artifact of the first green run on main
  (`large-painted-slice-budget`) and set each ratio from them with about 30% headroom, and
  each ceiling at about three times the slowest value seen, so a slow runner does not fail on
  its own. Never loosen a budget without a linked issue. The budgets were last re-recorded
  after the native kernels for #2152 and #2154; the comment in `budgets.toml` lists the runs.

Run it locally in the image (no network, the image's own `/app` code and native kernel;
mount a checkout for the gate scripts):

```sh
W=<checkout>; S=<scratch dir>
python3 $W/tests/corpus/large_painted/make_model.py $S/model.3mf --size full
for p in u1 ad5x; do python3 $W/tests/corpus/large_painted/make_job.py $p $S/JOB_$p.json; done
for p in u1 ad5x; do
  timeout 1500 docker run --rm --network none --cpus 8 --user $(id -u):$(id -g) --entrypoint sh \
    -v $S:/s -e HOME=/tmp/benchhome ghcr.io/catduckgnaf/print-handy:develop -c \
    "mkdir -p /tmp/benchhome && cd /app && /opt/venv/bin/python scripts/bench/elf_ready_bench.py \
     --source /s/model.3mf --job-record /s/JOB_$p.json --out /s/$p.json --copies 1 \
     --workdir /s/work-$p --timeout 1400"
done
python3 $W/tests/corpus/large_painted/check_budget.py $S/u1.json $S/ad5x.json \
  --budgets $W/tests/corpus/large_painted/budgets.toml
```

### Source checked to first question (#2167)

The workflow `Intake overlap evidence` (`.github/workflows/intake-overlap-evidence.yml`) runs the U1
bench on the commit that overlapped the intake steps (#2176), on its parent and on the current head,
two pairs in reversed order on one runner. `compare_first_question.py` holds the drop in
`source_checked` -> `first_question_posted` to the parent's own support clearance time. The two judged
revisions are frozen, so it runs on demand or when the comparison or this bench changes. The head
column is context only: later work (#2168) shortened the same span.

The report also says, for each leg, how long the audit took, how long the question came after it, and
when slicing could start. Those rows are context and never decide the bar.

**Result: the overlap alone missed its bar.** In four pairs it saved -0.125 to 0.373 s of the 1.214 to
1.341 s required (#2330). Both revisions are frozen, so later work cannot change that.

`compare_first_wait.py` reports a second, separate result from the same run (#2330): the wait a person
feels, with the current head against the same baseline. The bar has the same size, the baseline's own
support clearance time, in both pairs. It counts all work since the baseline, so it says nothing about
the overlap. It refuses an invalid leg for the same reasons as the frozen comparison.

### Colors accepted to Ready by think time (#2165)

The early first slice runs while the color question is on screen, so what it saves is the time the
person spends looking. The gate's own pair (`compare_choice.py`) presses "Use these colors" at once: the
early slice then starts no sooner than a normal one, and one whole slice cannot be saved. The same
workflow repeats the pair with `--think 0`, `10` and `40` and `compare_think_time.py` reports all three
side by side. The bar of #2165 stays with the instant answer; the longer times show what a person gets.
`colors_accepted_to_ready_s` counts from the press, so the time spent looking is never in it.

### Why the earlier gates missed #2147

- The blocking perf gates (`tests/perf/`) time a 19,602-triangle grid with no metadata and pair
  each stage with a frozen old twin, so new code such as the U1 guard had no gate at all.
- The blocking Discord timing gate uses a mock slicer; no post-slice code ran on real output.
- The real-Orca timing job (`slicer-timing-real`) is reporting only (`continue-on-error`,
  `--warn-only`) and times six small AD5X cases; no U1 and no painted Bambu project.
- The large-mesh tier (`model-corpus.yml`) runs weekly on two STLs, times intake only and never
  slices.
- This bench ran by hand only, on one private model that was later lost (#1779, #2023, #1082),
  so no copies-to-Ready baseline existed in CI.
- U1 guard tests use G-code of at most about 27 KB, and an existing adversarial test pinned the
  mesh fast path declining on an entity outside `<mesh>` as correct.
