"""#2230 section 3 (from #2119): Discord and Web UI intake through to a Snapmaker U1 print.

Each journey posts a model where an operator would (a file in the bot's Discord channel, a file in
Web UI chat), picks the U1 over the default AD5X, answers the bot's own buttons and presses Slice
and print. Intake, planning, G-code checks and the start itself (``print-now``: launch lock, live
verification, bed-clear approval, upload, readback) are the production code. Simulated: the chat
client, Spoolman, the model site and the printers' Moonraker transport (u1_roster). Nothing here
is evidence of a physical print.

Two tiers, like the rest of the corpus: without a slicer the Orca CLI is replaced by a stub that
writes U1 G-code for the tools the handed file assigns; with PRINT_HANDY_REAL_SLICER=1 (CI's
Slicer test jobs) the same journeys slice with the pinned OrcaSlicer.
"""
import io
import json
import os
import re
import shutil
import urllib.error
from email.message import Message
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.gcode.verify import _gcode_tools
from print_handy.jobs import sources as jobs_sources
from print_handy.launch import print_now as launch_print_now
from print_handy.printers.snapmaker import start_order
from print_handy.runtime import spool_sync
from tests.pipeline.test_direct_links import PUBLIC, FakeResponse

from . import harness, make_models, spool_fixture, u1_roster

REAL = os.environ.get("PRINT_HANDY_REAL_SLICER") == "1"
ENTRIES = ("discord", "webui")
both_entries = pytest.mark.parametrize("entry", ENTRIES)
# These end before a slice or judge chat wording, so the stub slicer is enough for them.
stub_slicer_only = pytest.mark.skipif(REAL, reason="a failure journey; the real slicer adds nothing to it")

U1_HOST = "u1.test"
TOOLHEADS = {"White": 0, "Black": 1, "Red": 2, "Blue": 3}  # u1_roster.U1_SPOOLS
LINK = "https://files.example/models/holder.3mf"


# ----------------------------------------------------------------------------- the journeys' models

def corpus_model(name):
    return lambda folder: harness.CASES / name / harness.load_case(harness.CASES / name).model.name


def two_color_assembly(folder):
    path = folder / "badge.3mf"
    make_models.write_assembly_3mf(path, [("Base", 1, make_models.box(40, 40, 3)),
                                          ("Trim", 2, make_models.box(30, 30, 2))],
                                   [("#FFFFFF", "PLA"), ("#000000", "PLA")])
    return path


def shopping_cart_coin(folder):
    """The coin's measured size (tests/pipeline/test_u1_archive_baseline.py), one part, one color."""
    path = folder / "shopping-coin.3mf"
    make_models.write_3mf(path, [("Coin", 1, make_models.box(23.5, 49.5, 2.2), (100, 100))],
                          [("Plate 1", [0])], [("#FFFFFF", "PLA")])
    return path


def coffee_clip(folder):
    """Seven full-size parts on one source plate: too many for one U1 bed at 100 percent."""
    path = folder / "coffee-clip.3mf"
    shapes = [(f"Clip {n + 1}", 1, make_models.box(100, 100, 12), (110 * (n % 3), 110 * (n // 3))) for n in range(7)]
    make_models.write_3mf(path, shapes, [("Plate 1", list(range(7)))], [("#FFFFFF", "PLA")])
    return path


def answers(*picks, printer=u1_roster.U1_NAME, start="Slice and print now"):
    """The buttons every journey presses, after this model's own ``(question, button)`` picks."""
    rows = [("Which printer", printer), *picks, ("Is the bed clear", "Bed is clear"),
            ("Use these colors?", "Change colors"), ("Same colors as last time", "Change colors"),
            ("pick the rest?", "Pick every color"), ("How many copies", "One copy"),
            ("Work on a repaired copy", "Not now"), ("·", start)]
    return [{"question": question, "button": button} for question, button in rows]


def one_color(color):
    return [("Choose colors for these parts", "One color for everything"), ("Choose the color for", color)]


def per_part(colors):
    return [("Choose colors for these parts", "Choose colors"), *colors.items()]


FOUR = {f"Part {n} (source: Part {n})": color for n, color in enumerate(("Blue", "Red", "Black", "White"), 1)}
JOURNEYS = {
    "simple-stl": S(model=corpus_model("stl-single-part"), picks=one_color("White"), tools={0}),
    "single-color-3mf": S(model=corpus_model("core-one-color"), picks=one_color("White"), tools={0},
                          colors={"Gear": "white", "Axle": "white"}),
    "non-first-tool": S(model=corpus_model("single-part"), picks=one_color("Red"), tools={2},
                        colors={"Cube": "red"}),
    # Neither color sits on the first toolhead, and the parts are not in toolhead order.
    "two-colors": S(model=two_color_assembly, picks=per_part({"Base": "Red", "Trim": "Black"}), tools={1, 2},
                    colors={"Base": "red", "Trim": "black"}),
    "four-colors": S(model=corpus_model("four-colors-one-plate"), picks=per_part(FOUR), tools={0, 1, 2, 3},
                     colors={"Part 1": "blue", "Part 2": "red", "Part 3": "black", "Part 4": "white"}),
    "merged-coin": S(model=shopping_cart_coin, picks=one_color("Blue"), tools={3}, colors={"Coin": "blue"},
                     footprint=(23.5, 49.5)),
    "full-size-clip": S(model=coffee_clip, tools={3}, plates=2,
                        picks=[("does not fit", "split"), ("Which plate prints first", "Plate 1"), *one_color("Blue")]),
}


def _case(name, model, clicks, **extra):
    return S(name=name, dir=model.parent, model=model, data={}, clicks=clicks, expect={}, entry={}, **extra)


def _said(run):
    """Everything the operator was shown, as it reads at the end (Discord edits its posts)."""
    posts = getattr(run.adapter, "messages", None)
    return "\n".join([m.content for m in posts] if posts is not None else run.adapter.sent)


def _asked(run):
    return "\n".join(q["question"] for q in run.adapter.questions)


def _buttons(run):
    return [label for q in run.adapter.questions for label in q["choices"]]


def _checked(run):
    """The harness's own health: every question answered by a rule, no request past the simulation."""
    assert not run.adapter.unanswered, "\n".join(run.adapter.unanswered) + "\n" + harness._transcript(run)
    assert not run.adapter.errors, run.adapter.errors
    run.printers.assert_contained()
    return run


def _nothing_printed(run):
    _checked(run)
    assert run.printers.uploads == [] and run.printers.starts == [], harness._transcript(run)
    assert "Print started" not in _said(run)
    return run


def _printed_once_on_the_u1(run, tools):
    """One upload and one start, on the U1 only, of the file the operator approved, with these tools."""
    _checked(run)
    assert run.receipt["status"] == "STARTED", harness._transcript(run)
    assert run.job["printer_id"] == u1_roster.U1 and (run.receipt.get("scale") or 1.0) == 1.0
    assert len(run.printers.starts) == 1, run.printers.starts
    (host, name, sha), = run.printers.uploads
    assert run.printers.starts == [(host, name)] and host == U1_HOST
    assert {where for where, _script in run.printers.scripts} <= {U1_HOST}
    if run.printers.print_task is not None:  # what the firmware primes and probes for, set before the start (#2328)
        task = run.printers.task_at_start
        assert {head for head, used in enumerate(task["extruders_used"]) if used} == tools
        assert task["auto_bed_leveling"] is True
    assert sha == run.receipt["gcode_sha256"][str(run.gcodes[0])], "the file sent is not the file approved"
    for path in run.gcodes:
        text = path.read_text(errors="replace")
        assert _gcode_tools(text) == tools, path
        assert start_order.preparation_problems(text, "Snapmaker U1") == [], path
        assert "START_PRINT" not in text, "the AD5X's start macro in a U1 file"
    said = _said(run)
    assert said.count("Print started:") == 1 and f"Printer: {u1_roster.U1_NAME}" in said, said
    assert all(f"oolhead {tool + 1}" in said + _asked(run) for tool in tools)
    return run


def _outer_wall_size(path):
    """X and Y extent of the outer walls Orca wrote: the printed size, so a silent rescale shows."""
    points, x, y, wall = [], None, None, False
    for line in path.read_text(errors="replace").splitlines():
        if line.startswith((";TYPE:", "; FEATURE:")):
            wall = "outer wall" in line.casefold()
        elif re.match(r"G[0-3]\b", line):
            words = dict(re.findall(r"([XYE])(-?[\d.]+)", line.split(";")[0]))
            start = (x, y)
            x, y = float(words.get("X", x or 0)), float(words.get("Y", y or 0))
            if wall and float(words.get("E", 0)) > 0 and None not in start:
                points += [start, (x, y)]
    assert points, f"{path.name} has no outer wall"
    return tuple(max(p[axis] for p in points) - min(p[axis] for p in points) for axis in (0, 1))


# ----------------------------------------------------------------------------- the models that must print

@both_entries
@pytest.mark.parametrize("name", list(JOURNEYS))
def test_a_model_prints_on_the_u1_from_each_entry_point(entry, name, tmp_path):
    journey = JOURNEYS[name]
    case = _case(name, journey.model(tmp_path), answers(*journey.picks))
    run = u1_roster.run(case, tmp_path / "run", entry=entry, real_slicer=REAL)
    try:
        _printed_once_on_the_u1(run, journey.tools)
        assert _asked(run).count(u1_roster.WHICH_PRINTER) == 1
        assert len(run.gcodes) == getattr(journey, "plates", 1)
        if hasattr(journey, "colors"):
            assert {part: color.casefold() for part, color in harness.colors_by_part(run).items()} == journey.colors
        if REAL and hasattr(journey, "footprint"):
            size = _outer_wall_size(run.gcodes[0])
            # The wall's center line runs half a line width inside the part.
            assert all(want - 1.0 < got < want + 0.1 for got, want in zip(size, journey.footprint, strict=True)), size
        if name == "full-size-clip":
            plates = run.job["full_size_split_plan"]["plates"]
            assert sorted(key for plate in plates for key in plate) == sorted(
                part["key"] for part in run.job["color_manifest"]["parts"])
            assert len(plates) == 2 and all(plates)
    finally:
        if REAL:
            shutil.rmtree(run.archive, ignore_errors=True)


# ----------------------------------------------------------------------------- the failures an operator can meet

def _edit_u1(ctx, change):
    """Change the U1's hardware record the run reads, as a repair or a spool change would."""
    path = ctx.hardware_root / "printers" / u1_roster.U1 / "printer_hardware.json"
    state = json.loads(path.read_text())
    change(state)
    path.write_text(json.dumps(state))


def _cube(tmp_path, color="Black", **extra):
    return _case("cube", corpus_model("single-part")(tmp_path), answers(*one_color(color)), **extra)


def _choose_white(case):
    case.clicks[:] = answers(*one_color("White"))


@stub_slicer_only
@both_entries
def test_an_unrecorded_nozzle_is_read_from_the_printer_and_the_print_goes_on(entry, tmp_path):
    state = u1_roster.u1_state()
    del state["nozzle"]
    case = _cube(tmp_path)
    case.clicks.insert(0, {"question": "no recorded nozzle diameter", "button": "Yes, read it from the printer"})
    # A repaired slice needs its own start approval.
    case.clicks.insert(0, {"question": "Start this exact plate?", "button": "Start next plate"})
    run = _checked(u1_roster.run(case, tmp_path / "run", entry=entry, u1=state))
    assert "The Snapmaker U1 has no recorded nozzle diameter, so I stopped before slicing." in _asked(run)
    assert run.u1_state["nozzle"]["diameter_mm"] == 0.4
    _printed_once_on_the_u1(run, {1})


@stub_slicer_only
@both_entries
def test_an_unrecorded_nozzle_can_be_cancelled(entry, tmp_path):
    state = u1_roster.u1_state()
    del state["nozzle"]
    case = _cube(tmp_path)
    case.clicks.insert(0, {"question": "no recorded nozzle diameter", "button": "No, cancel"})
    run = _nothing_printed(u1_roster.run(case, tmp_path / "run", entry=entry, u1=state))
    assert run.receipt["status"] == "CANCELLED"
    assert "Slice retry cancelled. Nothing was uploaded or started." in _said(run)


@stub_slicer_only
@both_entries
def test_a_u1_with_no_spools_says_how_to_record_them_and_takes_the_model_again(entry, tmp_path):
    held = {}
    case = _cube(tmp_path, resend=lambda: _load_black_pla(held["ctx"]))
    run = u1_roster.run(case, tmp_path / "run", entry=entry, spools=(), before_run=lambda ctx: held.update(ctx=ctx))
    said = _said(run)
    assert ("That model could not be prepared: this printer requires one to four distinct configured toolheads. "
            "Nothing was sliced, uploaded or started. Record the loaded spools with `/spool change <slot> <spool#>` "
            "or on the Web UI Spools page, then send it again.") in said, said
    # The second send gets past that refusal. Whether it prints is the next test's question.
    assert "Toolhead 2 black PLA: needs about" in _asked(run) or run.slice_starts, harness._transcript(run)


@stub_slicer_only
@pytest.mark.xfail(strict=False, reason="P04 (#2230 section 1): a U1 with no global active spool fails G-code "
                                        "verification on the merged route; tracked there, not worked around here")
@both_entries
def test_a_u1_whose_first_spool_was_just_recorded_prints(entry, tmp_path):
    held = {}
    case = _cube(tmp_path, resend=lambda: _load_black_pla(held["ctx"]))
    run = u1_roster.run(case, tmp_path / "run", entry=entry, spools=(), before_run=lambda ctx: held.update(ctx=ctx))
    _printed_once_on_the_u1(run, {1})


def _load_black_pla(ctx):
    """The production bind behind /spool change, against the run's fake Spoolman."""
    made = spool_sync.create_spool(spool_sync.parse_new("Corpus, PLA, Black, 1000"), client=ctx.spoolman)
    spool_sync.bind_slot(2, made["spool_id"], client=ctx.spoolman, mr=spool_fixture.fake_moonraker,
                         state_path=ctx.hardware_root / "printers" / u1_roster.U1 / "printer_hardware.json",
                         push_screen_update=False)


@stub_slicer_only
@both_entries
def test_a_toolhead_with_no_material_is_named_and_prints_once_it_is_recorded(entry, tmp_path):
    held = {}

    def material(value):
        _edit_u1(held["ctx"], lambda state: state["filament_slots"]["2"].update(material=value))

    def before(ctx):
        held["ctx"] = ctx
        material(None)
    case = _cube(tmp_path, resend=lambda: material("PLA"))
    run = u1_roster.run(case, tmp_path / "run", entry=entry, before_run=before)
    said = _said(run)
    assert "The spool recorded in position 2 of this printer has no material." in said, said
    assert "record it again with `/spool change 2 <spool#>`, then send the model again." in said
    _printed_once_on_the_u1(run, {1})


@stub_slicer_only
@both_entries
def test_a_material_with_no_temperatures_is_named_and_another_spool_prints(entry, tmp_path):
    case = _cube(tmp_path)
    case.resend = lambda: _choose_white(case)
    run = u1_roster.run(case, tmp_path / "run", entry=entry, before_run=lambda ctx: _edit_u1(
        ctx, lambda state: state["filament_slots"]["2"].update(material="PEEK")))
    said = _said(run)
    assert "Print Handy has no temperatures for PEEK filament, and it does not guess them." in said, said
    assert "Send the model again and choose a spool of another material." in said
    assert not any("Retry slice" in label for label in _buttons(run)), "a blind retry fails the same way"
    _printed_once_on_the_u1(run, {0})


@stub_slicer_only
@both_entries
def test_a_material_too_hot_for_the_u1_is_named_and_another_spool_prints(entry, tmp_path):
    case = _cube(tmp_path)
    case.resend = lambda: _choose_white(case)
    spools = tuple((slot, brand, "PC" if slot == 2 else material, color, grams)
                   for slot, brand, material, color, grams in u1_roster.U1_SPOOLS)
    run = u1_roster.run(case, tmp_path / "run", entry=entry, spools=spools)
    said = _said(run)
    assert "The chosen filament needs more heat than this printer allows:" in said, said
    assert "exceeds the Snapmaker U1 limit of 100 C" in said
    assert "Send the model again and choose a spool of another material." in said
    _printed_once_on_the_u1(run, {0})


@stub_slicer_only
@both_entries
def test_an_offline_u1_is_named_and_retry_starts_it_once_it_is_back(entry, tmp_path):
    case = _cube(tmp_path, controls=[{"question": "Didn't start", "button": "Retry"}])  # Discord's own button
    case.clicks.append({"question": "Retry this start?", "button": "Retry"})  # Web UI chat's question

    def before(ctx):
        def back_online(event):  # the operator switches the printer on, then presses Retry
            if event[0] == "prompt" and ("Didn't start" in event[1] or "Retry this start?" in event[1]):
                ctx.printers.offline.clear()
        ctx.events.watchers.append(back_online)
    run = u1_roster.run(case, tmp_path / "run", entry=entry, offline={U1_HOST}, before_run=before)
    shown = _asked(run) + _said(run)
    assert ("Didn't start: the printer is unreachable. Nothing was uploaded or started. "
            "Check that the printer is on and connected, then ") in shown, shown
    assert "Check the printer screen" not in shown and not any("restart" in b.casefold() for b in _buttons(run))
    assert len(run.starts) == 2, "the refused start and one retry"
    _printed_once_on_the_u1(run, {1})


@stub_slicer_only
@both_entries
def test_a_firmware_without_the_print_task_still_starts_and_says_so(entry, tmp_path):
    from print_handy.printers.snapmaker import print_task

    def before(ctx):
        ctx.printers.print_task = None
    run = u1_roster.run(_cube(tmp_path), tmp_path / "run", entry=entry, before_run=before)
    _printed_once_on_the_u1(run, {1})
    assert print_task.UNSUPPORTED_NOTE in _said(run)


@stub_slicer_only
@both_entries
def test_a_print_task_that_does_not_read_back_starts_nothing_and_keeps_the_approval(entry, tmp_path):
    case, consumed = _cube(tmp_path), []
    case.clicks.append({"question": "Retry this start?", "button": "Cancel"})

    def before(ctx):
        ctx.printers.task_ignores = True
        ctx.patch(launch_print_now, "_consume_bed_clear", lambda *a, **k: consumed.append(a))
    run = _checked(u1_roster.run(case, tmp_path / "run", entry=entry, before_run=before))
    assert len(run.printers.uploads) == 1 and run.printers.starts == [] and consumed == []
    assert run.receipt["status"] == "START_REFUSED" and run.receipt["uploaded"] is True
    shown = _asked(run) + _said(run)
    assert "it reports toolheads none in use, but this print needs 2" in shown, shown
    assert "Print started" not in shown


# What a start of the black cube (toolhead 2) sends the U1's print task before its start request (#2328).
SETUP = ["SET_PRINT_USED_EXTRUDERS EXTRUDERS=1", "SET_PRINT_PREFERENCES BED_LEVEL=1"]
EARLIER = [True, False, False, True]
EARLIER_AGAIN = "SET_PRINT_USED_EXTRUDERS EXTRUDERS=0,3"


def _task_scripts(run):
    return [script for _host, script in run.printers.scripts if script.startswith("SET_PRINT_")]


def _start_requests(run):
    return [url for method, url in run.printers.requests if method == "POST" and "/printer/print/start" in url]


def _answer_start(ctx, error, flags, **after):
    """The U1 answers the start request with ``error``; ``after`` is set on the simulation just before."""
    ctx.printers.print_task["extruders_used"] = list(flags)

    def answer():
        for name, value in after.items():
            setattr(ctx.printers, name, value)
        raise error
    ctx.printers.on_start = answer


@stub_slicer_only
@both_entries
@pytest.mark.parametrize("flags, refused, sent, left", [
    (EARLIER, False, [EARLIER_AGAIN], False),
    ([False] * 4, False, [], True),  # the command takes at least one head: nothing can be sent
    (EARLIER, True, [], True),  # the firmware refuses the restore: the start's own refusal must stand
], ids=["earlier-flags", "no-earlier-flags", "restore-fails"])
def test_a_rejected_start_puts_the_earlier_toolhead_flags_back(entry, flags, refused, sent, left, tmp_path):
    from print_handy.printers.snapmaker import print_task

    def before(ctx):
        _answer_start(ctx, u1_roster.http_error(400, "Must home axis first"), flags, task_refused=refused)
    run = _checked(u1_roster.run(_cube(tmp_path), tmp_path / "run", entry=entry, before_run=before))
    assert len(_start_requests(run)) == 1 and run.printers.starts == []
    assert _task_scripts(run) == SETUP + sent
    if sent:
        assert run.printers.print_task["extruders_used"] == flags
    assert run.receipt["status"] == "START_REFUSED" and run.receipt["uploaded"] is True
    shown = _asked(run) + _said(run)
    assert "the printer rejected the start request (HTTP 400: Must home axis first)" in shown, shown
    assert (print_task.LEFT_FLAGGED in shown) is left, shown


@stub_slicer_only
@both_entries
@pytest.mark.parametrize("flags, sent, left", [(EARLIER, [EARLIER_AGAIN], False), ([False] * 4, [], True)],
                         ids=["earlier-flags", "no-earlier-flags"])
@pytest.mark.parametrize("stop", ["approval", "crash", "lease"])
def test_a_start_stopped_between_setup_and_request_puts_the_flags_back(entry, stop, flags, sent, left, tmp_path):
    """Refused by a check, ended by an error, or without its lease: the start request is never sent."""
    from print_handy.core import launch_state
    from print_handy.printers.snapmaker import print_task
    case = _cube(tmp_path)
    case.clicks.append({"question": "Retry this start?", "button": "Cancel"})
    words = {"approval": "REFUSED: the bed-clear approval for this G-code was already used. Nothing started.",
             "crash": "the job record could not be written",
             "lease": "REFUSED: this launch lost its printer lease before sending; nothing started."}[stop]

    def fail(*args, **kwargs):
        raise RuntimeError(words) if stop == "crash" else SystemExit(words)

    def before(ctx):
        ctx.printers.print_task["extruders_used"] = list(flags)
        if stop == "lease":
            ctx.patch(launch_state.Lease, "submitting", fail)
        else:
            ctx.patch(launch_print_now, "_consume_bed_clear", fail)
    run = _checked(u1_roster.run(case, tmp_path / "run", entry=entry, before_run=before))
    assert len(run.printers.uploads) == 1 and _start_requests(run) == []
    assert _task_scripts(run) == SETUP + sent
    assert run.receipt["status"] == "START_REFUSED"
    assert words in run.receipt["start_refusal_detail"]  # its own reason is kept
    shown = _asked(run) + _said(run)
    assert "Didn't start" in shown and (print_task.LEFT_FLAGGED in shown) is left, shown


@stub_slicer_only
@both_entries
@pytest.mark.parametrize("error, heating", [
    (lambda: TimeoutError("timed out"), False),
    (lambda: u1_roster.http_error(503, "Service Unavailable"), False),
    (lambda: u1_roster.http_error(400, "macro failed"), True),
], ids=["lost-reply", "http-503", "rejected-but-heating"])
def test_an_uncertain_start_leaves_the_toolhead_flags_alone(entry, error, heating, tmp_path):
    """The printer may be printing with these flags, so nothing more is sent to its print task."""
    from print_handy.printers.snapmaker import print_task

    def before(ctx):
        _answer_start(ctx, error(), EARLIER, **({"_bed_target": {U1_HOST: 60.0}} if heating else {}))
    run = _checked(u1_roster.run(_cube(tmp_path), tmp_path / "run", entry=entry, before_run=before))
    assert len(_start_requests(run)) == 1 and _task_scripts(run) == SETUP
    assert run.receipt["status"] == "START_PENDING"
    assert print_task.LEFT_FLAGGED not in _asked(run) + _said(run)


@stub_slicer_only
@both_entries
def test_an_offline_u1_left_alone_starts_nothing_and_never_the_other_printer(entry, tmp_path):
    case = _cube(tmp_path)
    case.clicks.append({"question": "Retry this start?", "button": "Cancel"})
    run = _nothing_printed(u1_roster.run(case, tmp_path / "run", entry=entry, offline={U1_HOST}))
    assert run.receipt["status"] == "START_REFUSED" and run.receipt["uploaded"] is False
    assert "the printer is unreachable" in _said(run)


@stub_slicer_only
@both_entries
@pytest.mark.parametrize("failure, cause", [
    (lambda url: urllib.error.URLError("no route"), "Print Handy could not reach the host for that link"),
    (lambda url: urllib.error.HTTPError(url, 404, "not found", Message(), io.BytesIO(b"")),
     "The host for that link answered with HTTP 404"),
], ids=["unreachable", "http-404"])
def test_a_failed_download_is_named_and_the_same_link_prints_once_it_works(entry, failure, cause, tmp_path):
    down = [True]
    case = _cube(tmp_path, resend=down.clear)
    case.entry = {"kind": "typed", "texts": [LINK]}
    model = Path(case.model).read_bytes()

    def site(url):
        if down:
            raise failure(url)
        return FakeResponse(model, {"Content-Type": "application/octet-stream"})

    def before(ctx):
        ctx.patch(jobs_sources, "_resolve_host_ips", lambda host: set(PUBLIC))
        ctx.patch(jobs_sources, "_open_once", site)
    run = u1_roster.run(case, tmp_path / "run", entry=entry, before_run=before)
    said = _said(run)
    assert f"That file could not be fetched. {cause}" in said, said
    assert "Nothing was downloaded or sliced. Check the link" in said
    _printed_once_on_the_u1(run, {1})


@stub_slicer_only
@both_entries
def test_a_change_after_slicing_asks_for_a_new_slice_not_a_printer_restart(entry, tmp_path):
    """The approved file is out of date, not the printer: no reboot offer, and sending it again prints."""
    case = _cube(tmp_path)
    case.clicks.append({"question": "Retry this start?", "button": "Cancel"})
    held = {}

    def recolor():
        held["ctx"].before_start = None
        _edit_u1(held["ctx"], lambda state: state["filament_slots"]["3"].update(material="PETG"))

    def before(ctx):
        held["ctx"], ctx.before_start = ctx, recolor
    case.resend = lambda: None
    run = u1_roster.run(case, tmp_path / "run", entry=entry, before_run=before)
    said = _said(run)
    assert ("Didn't start: the sliced file no longer matches this printer's nozzle, profiles or settings, so nothing "
            "was uploaded or started. Send the model link or file again to slice it fresh.") in said, said
    assert not any("restart" in label.casefold() for label in _buttons(run))
    _printed_once_on_the_u1(run, {1})


# ----------------------------------------------------------------------------- advisory spool facts never block

def _low_black_spool(grams):
    return tuple((slot, brand, material, color, grams if slot == 2 else full)
                 for slot, brand, material, color, full in u1_roster.U1_SPOOLS)


@stub_slicer_only
@both_entries
def test_a_short_spool_is_shown_before_the_start_and_slice_and_print_accepts_it(entry, tmp_path):
    run = u1_roster.run(_cube(tmp_path), tmp_path / "run", entry=entry, spools=_low_black_spool(4))
    assert "spool has 4 g, short by about 5.6 g." in _asked(run)
    _printed_once_on_the_u1(run, {1})


@stub_slicer_only
@both_entries
@pytest.mark.parametrize("answer", ["Print anyway", "Cancel"])
def test_a_shortage_found_at_the_start_asks_and_print_anyway_overrides_it(entry, answer, tmp_path):
    case = _cube(tmp_path)
    case.clicks.insert(0, {"question": "needs about 9.6 g but Spoolman says the spool has 2 g left", "button": answer})

    def before(ctx):
        def weigh():  # Spoolman's weight for the black spool is corrected between Ready and the start
            ctx.before_start = None
            spool_id = json.loads((ctx.hardware_root / "printers" / u1_roster.U1 / "printer_hardware.json")
                                  .read_text())["filament_slots"]["2"]["spoolman_id"]
            next(row for row in ctx.spoolman.spools if row["id"] == spool_id)["remaining_weight"] = 2.0
        ctx.before_start = weigh
    run = u1_roster.run(case, tmp_path / "run", entry=entry, before_run=before)
    assert "needs about 9.6 g but Spoolman says the spool has 2 g left" in _asked(run), harness._transcript(run)
    if answer == "Cancel":
        _nothing_printed(run)
        assert run.receipt["status"] == "SLICED_NOT_STARTED"
        assert "Cancelled. Nothing uploaded or started." in _said(run)
    else:
        _printed_once_on_the_u1(run, {1})


@stub_slicer_only
@both_entries
def test_another_active_spool_in_moonraker_does_not_stop_the_print(entry, tmp_path):
    def before(ctx):
        ctx.printers.active_spool = 99
    run = u1_roster.run(_cube(tmp_path), tmp_path / "run", entry=entry, before_run=before)
    _printed_once_on_the_u1(run, {1})
