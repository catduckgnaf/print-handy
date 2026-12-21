"""A print's terminal post pings whoever started THAT print.

JOB.json's ``started_by`` was stamped only at intake, so an exact reprint
("print N", /print-again) by someone else, or a start from the server
command line, still pinged the person whose link made the job. Each start
now names its own starter: the chat start hands the user who asked for it
through print_next.start to ``print-now --started-by``, which records it on
JOB.json as the print starts; a start with no chat user behind it records
none, so it pings nobody. These tests run the real chain (chat handler,
print_next.start's argv, the print-now command line, record_start, the
starter pings classifier) with only the printer and the subprocess faked.
"""
import asyncio
import hashlib
import json
from types import SimpleNamespace as S
from unittest import mock

import pytest

from print_handy.bot import runtime
from print_handy.bot.handlers import print_again as print_again_handler
from print_handy.core import model_job, prepared_intake, prompts
from print_handy.jobs import cli as jobs_cli
from print_handy.jobs import common as jobs_common
from print_handy.jobs import store as jobs_store
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import discord_print_summary as summary
from print_handy.runtime import print_control as pc
from print_handy.runtime import print_next, print_records, starter_pings
from tests.bound_names import setattr_bound

REQUESTER = "300000000000000003"  # sent the model link: the intake requester
OPERATOR = "200000000000000002"   # asked for the exact reprint later
CHAT = "100000000000000001"


@pytest.fixture
def job(tmp_path, monkeypatch):
    """One archived job stamped at intake with the requester, and the state paths a start writes."""
    archive = tmp_path / "archive"
    folder = archive / "ghost--abc"
    folder.mkdir(parents=True)
    gcode = folder / "plate.gcode"
    gcode.write_text("; estimated printing time (normal mode) = 1h 0m\n; total filament used [g] = 12\nG28\n")
    record = {"title": "Ghost", "gcode": str(gcode)}
    prepared_intake.stamp_started_by(
        record, S(user_id=REQUESTER, platform=S(value="discord"), display_name="Requester"))
    (folder / "JOB.json").write_text(json.dumps(record))
    context = tmp_path / "print_handy_context.json"
    setattr_bound(monkeypatch, jobs_common, "ARCHIVE", archive)
    setattr_bound(monkeypatch, jobs_store, "CONTEXT", context)
    monkeypatch.setattr(print_records, "write_start_record", lambda ctx: str(tmp_path / "start.md"))
    monkeypatch.setattr(summary, "ARCHIVE", archive)
    monkeypatch.setattr(summary, "CONTEXT_PATH", context)
    monkeypatch.setattr(starter_pings, "STATE", tmp_path / "starter_pings.json")
    monkeypatch.setattr(print_next, "CLAIMS_DIR", tmp_path / "claims")
    monkeypatch.setattr(print_next, "live_idle_check", lambda *a, **k: None)
    return S(folder=folder, gcode=gcode, job_json=folder / "JOB.json", context=context,
             sha=hashlib.sha256(gcode.read_bytes()).hexdigest())


@pytest.fixture
def print_now_argv(monkeypatch):
    """print_next.start's print-now subprocess, faked: the argv it was given, accepted."""
    seen = []

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"START REQUEST ACCEPTED\n", None

    async def fake_exec(*argv, **kwargs):
        seen.append(list(argv))
        return Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return seen


@pytest.fixture
def launched(monkeypatch):
    """print-now's launch body, faked: the printer took the start and record_start ran, as on a real start."""
    def fake_body(target, **kwargs):
        launch_print_now.record_start(target, "plate.gcode")
        return {"started": True}

    monkeypatch.setattr(launch_print_now, "_print_now_starter", fake_body)


def run_print_now_command(monkeypatch, args):
    """``python -m print_handy.core.model_job print-now ...``, as the server runs it."""
    monkeypatch.setattr(model_job.sys, "argv", ["model_job", *args])
    jobs_cli._main()


def child_args(argv):
    """The print-now command line print_next.start spawned, without the interpreter."""
    return argv[argv.index("print-now"):]


def completion_ping():
    return starter_pings.ping_for("complete", job_key="plate.gcode")


def target_for(job):
    return {"plan_id": "again-ghost", "part_id": "plate", "copy": 1, "quantity": 1, "reprint": True,
            "job_json": str(job.job_json), "gcode": str(job.gcode), "gcode_sha256": job.sha,
            "title": "Ghost", "label": "Ghost", "index": 7}


class PickingAdapter:
    """Answers every question with its first choice (the Start button)."""

    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(str(content))
        return S(success=True)

    async def send_clarify(self, chat_id, question, choices, clarify_id=None, session_key=None,
                           metadata=None):
        prompts.resolve_gateway_clarify(clarify_id, list(choices)[0])
        return S(success=True)


class Gateway:
    def __init__(self, adapter):
        self._adapter = adapter

    def _is_user_authorized_for_source(self, source):
        return True

    def _delivery_adapter_for(self, source):
        return self._adapter

    def _session_key_for_source(self, source):
        return f"{source.chat_id}:{source.user_id}"

    def printer_id_for(self, source):
        return None

    def shared_printer_ids_for(self, source):
        return None


def reprint_from_chat(job, user_id):
    """``print 7`` typed by ``user_id``: the real print-again handler and print_next.start."""
    async def no_announce(*args, **kwargs):
        return None

    adapter = PickingAdapter()
    source = runtime.make_source(user_id, CHAT, platform_name="discord")
    event = runtime.make_event(source, "/print-again ghost", "m1")
    with mock.patch.object(pc, "resolve_print", lambda query: target_for(job)), \
            mock.patch.object(pc, "again_question", lambda given: "Print Ghost again?"), \
            mock.patch.object(pc, "target_project_info", lambda given: None), \
            mock.patch.object(pc, "arm_reprint_run", lambda given: None), \
            mock.patch.object(pc, "disarm_reprint_run", lambda given: None), \
            mock.patch.object(pc, "queue_copies", lambda given, **kw: None), \
            mock.patch.object(pc, "start_estimate_text", lambda *a, **k: "estimate"), \
            mock.patch.object(summary, "gcode_metadata", lambda path: (60, 1.0)), \
            mock.patch.object(print_again_handler, "_job_owner_pid", lambda path: None), \
            mock.patch.object(print_again_handler, "_announce_command_start", no_announce):
        asyncio.run(print_again_handler.print_again_dispatch(event, Gateway(adapter)))
    return adapter


def test_an_exact_reprint_pings_the_user_who_asked_for_it(job, print_now_argv, launched, monkeypatch):
    reprint_from_chat(job, OPERATOR)
    assert len(print_now_argv) == 1
    args = child_args(print_now_argv[0])
    starter = json.loads(args[args.index("--started-by") + 1])
    assert starter == {"platform": "discord", "user_id": OPERATOR}
    run_print_now_command(monkeypatch, args)
    assert json.loads(job.job_json.read_text())["started_by"]["user_id"] == OPERATOR
    assert completion_ping() == OPERATOR


def test_a_server_command_line_start_pings_nobody(job, launched, monkeypatch):
    assert completion_ping() == REQUESTER  # the intake stamp, before any start
    run_print_now_command(monkeypatch, ["print-now", str(job.gcode), "--bed-clear-sha256", job.sha])
    assert "started_by" not in json.loads(job.job_json.read_text())
    assert completion_ping() == ""
    side = json.loads(job.context.read_text())
    assert not side["jobs"]["plate.gcode"].get("started_by")


def test_the_first_print_from_a_link_still_pings_the_intake_requester(job, print_now_argv, launched,
                                                                       monkeypatch):
    intake_source = S(user_id=REQUESTER, platform=S(value="discord"), display_name="Requester")
    ok, _detail = asyncio.run(print_next.start(prepared_intake.with_starter(target_for(job), intake_source),
                                               idle_check=lambda: None))
    assert ok
    run_print_now_command(monkeypatch, child_args(print_now_argv[0]))
    assert completion_ping() == REQUESTER
    side = json.loads(job.context.read_text())
    assert side["jobs"]["plate.gcode"]["started_by"]["user_id"] == REQUESTER


def test_a_stored_button_target_never_carries_an_old_starter():
    stale = {"gcode": "x.gcode", "started_by": {"platform": "discord", "user_id": REQUESTER}}
    assert "started_by" not in prepared_intake.with_starter(stale, None)
    assert "started_by" not in prepared_intake.with_starter(stale, S(user_id="", platform=None))
    tapped = prepared_intake.with_starter(stale, S(user_id=OPERATOR, platform=None, display_name=None))
    assert tapped["started_by"] == {"platform": "discord", "user_id": OPERATOR}
    assert stale["started_by"]["user_id"] == REQUESTER  # the stored target itself is unchanged


def test_an_unreadable_starter_names_nobody_and_never_refuses():
    assert launch_print_now.launch_starter(None) is None
    assert launch_print_now.launch_starter("not json") is None
    assert launch_print_now.launch_starter(json.dumps({"platform": "discord"})) is None
    assert launch_print_now.launch_starter(json.dumps({"user_id": OPERATOR, "display_name": " Op "})) == {
        "platform": "discord", "user_id": OPERATOR, "display_name": "Op"}


def test_update_job_holds_the_lock_so_no_write_lands_between_its_read_and_write(tmp_path, monkeypatch):
    """Review of #2250: stamping the starter is a locked read-modify-write; a concurrent
    write_job waits for it instead of landing in between and being discarded."""
    import threading
    import time as _time
    from print_handy import settings
    from print_handy.jobs import store
    monkeypatch.setattr(settings, "state_dir", lambda: tmp_path / "state")
    folder = tmp_path / "job"
    folder.mkdir()
    store.write_job(folder, {"title": "Shelf", "kept": True})
    other = threading.Thread(target=store.write_job, args=(folder, {"title": "Shelf", "kept": True, "late": 1}))
    seen = {}

    def stamp(job):
        other.start()
        _time.sleep(0.3)
        seen["writer_waited"] = other.is_alive()
        job["started_by"] = {"platform": "discord", "user_id": "2"}

    written = store.update_job(folder, stamp)
    other.join(5)
    assert seen["writer_waited"] is True
    assert written["kept"] is True and written["started_by"]["user_id"] == "2"
    final = json.loads((folder / "JOB.json").read_text())
    assert final["late"] == 1  # the waiting write landed after, not lost in between
    assert not list(folder.glob("*.lock"))  # the lock never lives in the job folder


def test_update_job_writes_nothing_when_the_lock_cannot_be_taken(tmp_path, monkeypatch):
    """Review of #2250: no unlocked read-modify-write; the starter stays unrecorded instead."""
    from print_handy import settings
    from print_handy.jobs import store
    blocker = tmp_path / "state-is-a-file"
    blocker.write_text("not a folder")
    monkeypatch.setattr(settings, "state_dir", lambda: blocker)
    folder = tmp_path / "job"
    folder.mkdir()
    (folder / "JOB.json").write_text(json.dumps({"title": "Shelf"}))
    if store._fcntl is None:
        pytest.skip("process lock is POSIX only")
    with pytest.raises(OSError):
        store.update_job(folder, lambda job: job.update(started_by={"platform": "discord", "user_id": "2"}))
    assert json.loads((folder / "JOB.json").read_text()) == {"title": "Shelf"}
