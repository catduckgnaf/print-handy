"""#2230 P21 / P22 and P25: one file posted twice at once in a shared channel, for a U1 and an AD5X.

The two conversations run at the same time through the real bot, on the fake Discord client. The
same operator picks a different printer in each and approves both starts. Intake, planning, G-code
checks and both starts (print-now) are the production code; the slicer program, Spoolman and both
printers' transport are simulated. The two slicer runs are held until both have begun, and so are
the two uploads, so neither printer can be served only after the other. No printer is contacted.
"""
import asyncio
import contextvars
import json
import sys
import threading
from pathlib import Path

from print_handy.core import orca_adapter
from print_handy.gcode.artifact import file_sha256
from print_handy.gcode.verify import _gcode_tools
from tests.corpus import fake_discord, harness, u1_roster  # by the name tests/two_printers.py patches them under
from tests.corpus.test_u1_entry_journeys_2230 import _case, _said, answers, corpus_model, one_color, stub_slicer_only
from tests.two_printers import AD5X, MODELS, PRINTERS, U1, WAIT_S, TwoPrinters, slicer

pytestmark = stub_slicer_only
COLOR = "Black"  # position 2 on the U1 and 3 on the AD5X
SLOTS = {AD5X: 3, U1: 2}
NAMES = {AD5X: u1_roster.AD5X_NAME, U1: u1_roster.U1_NAME}


class InTurn(dict):
    """A click rule that presses the next printer each time its question is asked."""

    def __init__(self, question, buttons):
        super().__init__(question=question)
        self._buttons = iter(buttons)

    def __getitem__(self, key):
        return next(self._buttons) if key == "button" else super().__getitem__(key)


_argv = contextvars.ContextVar("print_now_argv", default=None)
_out = contextvars.ContextVar("print_now_out", default=None)


class _Argv(list):
    """sys.argv as each print-now sees it: two run in this process at once, on their own threads."""

    def __getitem__(self, index):
        return (_argv.get() or list(self))[index]

    def __len__(self):
        return len(_argv.get()) if _argv.get() else super().__len__()


class _Stdout:
    def __init__(self, real):
        self._real = real

    def write(self, text):
        lines = _out.get()
        return self._real.write(text) if lines is None else lines.append(text)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _run_print_now(process):
    lines = []
    _argv.set(["model_job", *process.argv])
    _out.set(lines)
    try:
        u1_roster.jobs_cli.main()
        process.returncode = 0
    except SystemExit as exc:
        process.returncode = 0 if exc.code in (None, 0) else 1
        lines.append(f"{exc.code}\n" if isinstance(exc.code, str) else "")
    return "".join(lines).encode(), None


def _post_together(count):
    """harness._run_standalone, with the same file posted ``count`` times before any is answered."""
    def drive(case, work, model, plugin, events, patch, *, auto=True, followup_texts=(), starts=None):
        discord, core = harness._standalone_core(case, work, plugin, events, patch, auto=auto)

        async def post():
            drops = [discord.message(attachments=[fake_discord.FakeAttachment(model, f"{case.name}.3mf")])
                     for _ in range(count)]
            return await asyncio.gather(*(harness._handle(core, discord, drop) for drop in drops))
        return discord, asyncio.run(post()), None
    return drive


def _first_together():
    """A hook that holds each printer's first call until the other printer's first call has come too."""
    meeting, met = threading.Barrier(2), set()

    def hook(printer):
        if printer not in met:
            met.add(printer)
            meeting.wait(WAIT_S)
    return hook


def _post_for(printers, tmp_path, monkeypatch):
    """Post one cube once per entry of ``printers`` and pick that printer; both must overlap."""
    monkeypatch.setitem(u1_roster.HOSTS, "moonraker.test", AD5X)  # the corpus record's own address
    monkeypatch.setattr(u1_roster, "SimulatedPrinters", TwoPrinters)
    monkeypatch.setattr(u1_roster._PrintNowProcess, "_run", _run_print_now)
    monkeypatch.setattr(harness, "_run_standalone", _post_together(len(printers)))
    monkeypatch.setattr(sys, "argv", _Argv(sys.argv))
    monkeypatch.setattr(sys, "stdout", _Stdout(sys.stdout))
    monkeypatch.setenv("AD5X_SERIAL", "simulated")
    monkeypatch.setenv("AD5X_CHECK_CODE", "simulated")
    clicks = [InTurn("Which printer", [NAMES[printer] for printer in printers]),
              *(rule for rule in answers(*one_color(COLOR)) if rule["question"] != "Which printer")]

    def before(ctx):
        ctx.patch(orca_adapter.subprocess, "run",
                  slicer(orca_adapter.subprocess.run, _first_together()))
        ctx.printers.on_upload = _first_together()
    case = _case("cube", corpus_model("single-part")(tmp_path), clicks)
    run = u1_roster.run(case, tmp_path / "run", before_run=before)
    assert not run.adapter.unanswered, "\n".join(run.adapter.unanswered)
    assert not run.adapter.errors, run.adapter.errors
    run.printers.assert_contained()
    return run


def test_one_file_posted_twice_at_once_prints_once_on_each_printer(tmp_path, monkeypatch):
    run = _post_for((U1, AD5X), tmp_path, monkeypatch)
    receipts = [json.loads(path.read_text()) for path in run.receipts]
    assert [row["status"] for row in receipts] == ["STARTED"] * 2, harness._transcript(run)
    jobs = {job["printer_id"]: job for job in
            (json.loads(Path(row["job_json"]).read_text()) for row in receipts)}
    assert set(jobs) == set(PRINTERS)
    assert len({row["intake_id"] for row in receipts}) == len({row["job_json"] for row in receipts}) == 2
    for receipt in receipts:
        folder = Path(receipt["job_json"]).parent
        job = json.loads(Path(receipt["job_json"]).read_text())
        printer = job["printer_id"]
        (gcode,) = receipt["gcodes"]
        assert job["intake_id"] == receipt["intake_id"] and folder in Path(gcode).parents
        assert job["printer_model"] == MODELS[printer] == job["slice_recipe"]["recipe"]["printer_model"]
        assert job["filament_selection"]["slot"] == SLOTS[printer]
        assert receipt["gcode_sha256"] == {gcode: file_sha256(gcode)}
        (name,) = run.printers.printing(printer)
        assert file_sha256(gcode) in name, "the file printing is not the one approved for this printer"
        assert [what for where, what, _name in run.printers.sent if where == printer] == ["upload", "start"]
    assert _gcode_tools(Path(jobs[U1]["gcode"]).read_text()) == {SLOTS[U1] - 1}
    assert jobs[U1]["slice_recipe"]["sha256"] != jobs[AD5X]["slice_recipe"]["sha256"]
    said = _said(run)
    assert said.count("Print started:") == 2 and all(f"Printer: {name}" in said for name in NAMES.values())
