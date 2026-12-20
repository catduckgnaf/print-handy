"""#2039 criterion 2 & 3: repeat, next-plate, pause/resume/stop and alert buttons
keep exact job identity when two prints share a display name, and escape chat output.
"""
import asyncio
import hashlib
import json
import os
import time
from types import SimpleNamespace as S
from unittest import mock

from corpus import fake_discord
from print_handy.bot import runtime
from print_handy.bot.handlers import print_pause, print_resume, print_stop as stop_handler
from print_handy.bot.router import Router
from print_handy.core import launch_state, print_name, prompts
from print_handy.runtime import discord_print_summary as summary
from print_handy.runtime import print_alert_buttons as pab
from print_handy.runtime import print_control as pc
from print_handy.runtime import print_next, print_stop
from tests.handler_namespace import plugin as handler_plugin

SHA_A = "a" * 64
SHA_B = "b" * 64
FILE_A = f"3mf_print/Stand_plate_1_{SHA_A}.gcode"
FILE_B = f"3mf_print/Stand_plate_1_{SHA_B}.gcode"


def run(coro):
    return asyncio.run(coro)


class PickingAdapter:
    """Records sent text and questions, answering every prompt with its first choice."""

    def __init__(self):
        self.sent = []
        self.questions = []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(str(content))
        return S(success=True)

    async def send_clarify(self, chat_id, question, choices, clarify_id=None, session_key=None,
                           metadata=None):
        self.questions.append((question, list(choices)))
        prompts.resolve_gateway_clarify(clarify_id, list(choices)[0])
        return S(success=True)


class StandaloneGateway:
    """Minimal single-printer gateway for deterministic handler tests."""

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


def _event(text):
    source = runtime.make_source("200000000000000002", "100000000000000001", platform_name="discord")
    return runtime.make_event(source, text, "m1")


def _make_archived_job(archive, slug, title, body, age_s, *, plate_num=1):
    folder = archive / slug
    sliced = folder / "sliced" / "orca" / "run1"
    sliced.mkdir(parents=True)
    gcode = sliced / f"plate_{plate_num}.gcode"
    gcode.write_text(
        f"; {body}\n; estimated printing time (normal mode) = 1m 0s\n"
        "; total filament used [g] = 1.0\nG1 X1\n",
        encoding="utf-8",
    )
    job = {
        "title": title,
        "gcode": str(gcode),
        "derived_plates": [{"slot": 1, "plate_id": plate_num, "gcode": str(gcode)}],
    }
    (folder / "JOB.json").write_text(json.dumps(job), encoding="utf-8")
    rec = sliced / f"plate_{plate_num}.launch.json"
    rec.write_text(json.dumps({"file": f"{slug}.gcode"}), encoding="utf-8")
    ts = time.time() - age_s
    os.utime(rec, (ts, ts))
    os.utime(gcode, (ts - 60, ts - 60))  # sliced before it launched
    return folder, gcode, hashlib.sha256(gcode.read_bytes()).hexdigest()


def test_repeat_distinguishes_two_same_named_jobs_and_escapes_chat_output(cfg, tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    monkeypatch.setattr(pc, "ARCHIVE", archive)
    monkeypatch.setattr(summary, "ARCHIVE", archive)
    monkeypatch.setattr(pc, "PRINT_NUMBERS", tmp_path / "print_numbers.json")
    monkeypatch.setattr(pc, "REPRINT_RUNS", tmp_path / "reprint_runs.json")
    monkeypatch.setenv("REPRINT_QUEUE_STATE", str(tmp_path / "reprint_queue.json"))

    job_a, gcode_a, sha_a = _make_archived_job(archive, "job-a--1", "Desk Stand", "job-a", 300)
    job_b, gcode_b, sha_b = _make_archived_job(archive, "job-b--2", "Desk Stand", "job-b", 200)
    _job_c, gcode_c, sha_c = _make_archived_job(
        archive, "job-c--3", "/srv/private/vault/@everyone_Bracket_v2.3mf", "job-c", 100
    )
    assert sha_a != sha_b
    from tests.print_number_fixtures import fingerprint_launches
    fingerprint_launches()  # launched through Print Handy, so each repeats exactly

    started_targets = []

    async def fake_start(target):
        started_targets.append(dict(target))
        return True, "START REQUEST ACCEPTED"

    def send_command(text, confirm_choice=pc.AGAIN_LABEL):
        discord = fake_discord.FakeDiscord(
            auto=False, chat_id=int(cfg["discord"]["chat_id"]),
            operator_id=int(cfg["discord"]["allowed_user_ids"]),
        )
        core = runtime.BotCore(discord.client, cfg, router=Router())
        confirm = mock.AsyncMock(return_value=confirm_choice)
        with mock.patch.object(handler_plugin, "_confirm", confirm), \
                mock.patch.object(print_next, "start", side_effect=fake_start), \
                mock.patch.object(summary, "_print_number", return_value=9):
            run(core.handle_message(discord.message(text)))
        return discord, confirm

    list_discord, _ = send_command("/print-again list")
    list_text = list_discord.sent[-1]
    assert "1. Desk Stand" in list_text and "2. Desk Stand" in list_text
    assert "3. @\u200beveryone Bracket v2" in list_text
    assert "@everyone" not in list_text and "/srv/private" not in list_text

    ambig_discord, ambig_confirm = send_command("/print-again Desk Stand")
    ambig_confirm.assert_not_awaited()
    assert started_targets == []
    assert "matches 2 printed jobs" in ambig_discord.sent[-1]
    assert "1. Desk Stand" in ambig_discord.sent[-1] and "2. Desk Stand" in ambig_discord.sent[-1]

    send_command("/print-again 1")
    send_command("/print-again 2")
    assert len(started_targets) == 2
    assert started_targets[0]["job_json"] == str((job_a / "JOB.json").resolve())
    assert started_targets[0]["gcode"] == str(gcode_a.resolve())
    assert started_targets[0]["gcode_sha256"] == sha_a
    assert started_targets[1]["job_json"] == str((job_b / "JOB.json").resolve())
    assert started_targets[1]["gcode"] == str(gcode_b.resolve())
    assert started_targets[1]["gcode_sha256"] == sha_b

    hostile_discord, hostile_confirm = send_command("/print-again 3")
    assert len(started_targets) == 3
    assert started_targets[2]["gcode"] == str(gcode_c.resolve())
    assert started_targets[2]["gcode_sha256"] == sha_c
    shown = "\n".join([hostile_confirm.await_args.args[4]] + hostile_discord.sent)
    assert "@\u200beveryone Bracket v2" in shown
    assert "@everyone" not in shown and "/srv/private" not in shown


def test_next_plate_distinguishes_two_same_named_projects_and_escapes_chat_output(tmp_path, monkeypatch):
    archive = tmp_path / "archive"
    plans = tmp_path / "Plans"
    plans.mkdir()
    monkeypatch.setattr(print_next, "ARCHIVE", archive)
    monkeypatch.setattr(print_next, "START_MESSAGES", tmp_path / "start_messages.json")

    job_a, gcode_a, sha_a = _make_archived_job(archive, "proj-a--1", "Desk Stand", "proj-a", 300, plate_num=2)
    job_b, gcode_b, sha_b = _make_archived_job(archive, "proj-b--2", "Desk Stand", "proj-b", 200, plate_num=2)
    job_h, gcode_h, sha_h = _make_archived_job(
        archive, "proj-h--3", "/srv/private/vault/@everyone_Bracket_v2.3mf", "proj-h", 100, plate_num=2
    )

    for plan_id, title, folder, gcode in (
        ("plan-a", "Desk Stand", job_a, gcode_a),
        ("plan-b", "Desk Stand", job_b, gcode_b),
        ("plan-hostile", "/srv/private/vault/@everyone_Bracket_v2.3mf", job_h, gcode_h),
    ):
        plan = {
            "plan_id": plan_id,
            "title": title,
            "parts": [
                {"id": "p1", "label": "Plate 1", "status": "completed", "quantity": 1,
                 "completed_quantity": 1, "run_id": 1, "plate_id": 1, "gcode_file": "plate_1.gcode"},
                {"id": "p2", "label": "Plate 2", "quantity": 1, "completed_quantity": 0,
                 "run_id": 1, "plate_id": 2, "gcode_file": "plate_2.gcode",
                 "job_json": str(folder / "JOB.json"), "gcode_path": str(gcode)},
            ],
        }
        (plans / f"{plan_id}.json").write_text(json.dumps(plan), encoding="utf-8")

    started_targets = []

    async def fake_start(target):
        started_targets.append(dict(target))
        return True, "START REQUEST ACCEPTED"

    real_load, real_resolve = print_next.load_plan, print_next.resolve_next
    adapter = PickingAdapter()
    gateway = StandaloneGateway(adapter)
    with mock.patch.object(print_next, "load_plan", lambda pid: real_load(pid, plans)), \
            mock.patch.object(print_next, "resolve_next", lambda plan, part_id=None: real_resolve(plan, archive, part_id=part_id)), \
            mock.patch.object(print_next, "start", side_effect=fake_start), \
            mock.patch.object(summary, "_print_number", return_value=12):
        run(handler_plugin.print_next_dispatch(_event("/print-next plan-a"), gateway))
        run(handler_plugin.print_next_dispatch(_event("/print-next plan-b"), gateway))
        run(handler_plugin.print_next_dispatch(_event("/print-next plan-hostile"), gateway))

    assert len(started_targets) == 3
    assert started_targets[0]["job_json"] == str((job_a / "JOB.json").resolve())
    assert started_targets[0]["gcode"] == str(gcode_a.resolve())
    assert started_targets[0]["gcode_sha256"] == sha_a
    assert started_targets[1]["job_json"] == str((job_b / "JOB.json").resolve())
    assert started_targets[1]["gcode"] == str(gcode_b.resolve())
    assert started_targets[1]["gcode_sha256"] == sha_b
    assert started_targets[2]["gcode"] == str(gcode_h.resolve())
    assert started_targets[2]["gcode_sha256"] == sha_h

    hostile_q = adapter.questions[2][0]
    assert "Next plate for @\u200beveryone Bracket v2:" in hostile_q
    assert "@everyone" not in hostile_q and "/srv/private" not in hostile_q


def test_pause_resume_stop_and_alert_buttons_use_exact_identity_when_labels_collide(tmp_path, monkeypatch):
    assert print_name.label(None, FILE_A) == print_name.label(None, FILE_B) == "Stand · Plate 1"

    adapter = PickingAdapter()
    gateway = StandaloneGateway(adapter)
    control_calls = []

    class FakeControl:
        def is_bambu_lan(self):
            return True

        def pause(self, filename, **kw):
            control_calls.append(("pause", filename))
            return True, "Paused. Printer now reports paused."

        def resume(self, filename, **kw):
            control_calls.append(("resume", filename))
            return True, "Resumed. Printer now reports printing."

        def cancel(self, filename, **kw):
            control_calls.append(("cancel", filename))
            return True, "Stopped. Printer now reports cancelled."

    cam = tmp_path / "cam.jpg"
    cam.write_bytes(b"jpg")

    with mock.patch("print_handy.printer_control.for_printer", return_value=FakeControl()):
        with mock.patch.object(print_stop, "status", return_value={"state": "printing", "filename": FILE_A}):
            run(print_pause.print_pause_dispatch(_event("/print-pause"), gateway))
        with mock.patch.object(pc, "status", return_value={
            "state": "paused", "klippy": "ready", "filename": FILE_A, "layer": 1, "total_layer": 10,
        }):
            run(print_resume.print_resume_dispatch(_event("/print-resume"), gateway))
        with mock.patch.object(print_stop, "status", return_value={
            "state": "printing", "filename": FILE_B, "layer": 2, "total_layer": 10,
            "camera_image_path": str(cam),
        }):
            run(stop_handler.print_stop_dispatch(_event("/print-stop"), gateway))

    assert control_calls == [("pause", FILE_A), ("resume", FILE_A), ("cancel", FILE_B)]
    shown = "\n".join(adapter.sent + [q for q, _ in adapter.questions])
    assert "Resume Stand · Plate 1" in shown
    assert "Stop Stand · Plate 1" in shown
    assert f"Camera now — Stand · Plate 1:\nMEDIA:{cam}" in adapter.sent
    assert SHA_A not in shown and SHA_B not in shown and "3mf_print/" not in shown

    # Direct runtime resume/cancel refuse when the printer holds a different exact
    # file that resolves to the exact same display name.
    send_mock = mock.Mock(side_effect=AssertionError("printer command sent on mismatched file"))
    with mock.patch.object(pc, "status", return_value={"state": "paused", "klippy": "ready", "filename": FILE_B}), \
            mock.patch.object(pc, "_call", send_mock):
        ok_res, msg_res = pc.resume(FILE_A)
    assert not ok_res and "different print" in msg_res and "Nothing sent" in msg_res

    with mock.patch.object(print_stop, "status", return_value={"state": "printing", "klippy": "ready", "filename": FILE_B}), \
            mock.patch.object(print_stop, "_send", send_mock):
        ok_can, msg_can = print_stop.cancel(FILE_A)
    assert not ok_can and "different print" in msg_can and "Nothing sent" in msg_can

    # Alert buttons refuse pause/resume/cancel when live filename != alert filename
    # despite identical display names.
    fake_btn_ctrl = mock.Mock()
    fake_btn_ctrl.is_bambu_lan.return_value = False
    with mock.patch("print_handy.printer_control.for_printer", return_value=fake_btn_ctrl), \
            mock.patch.object(pc, "status", return_value={"klippy": "ready", "state": "printing", "filename": FILE_B}):
        out_pause = pab.handle_click("pause", {"kind": "visual", "filename": FILE_A})
    assert "different print" in out_pause and "Nothing sent" in out_pause
    fake_btn_ctrl.send_pause.assert_not_called()

    with mock.patch("print_handy.printer_control.for_printer", return_value=fake_btn_ctrl), \
            mock.patch.object(pc, "status", return_value={
                "klippy": "ready", "state": "paused", "filename": FILE_B,
                "identity": "job-1", "print_duration": 100,
            }):
        out_resume = pab.handle_click("resume", {
            "kind": "paused", "filename": FILE_A, "identity": "job-1", "print_duration": 100,
        })
        out_cancel = pab.handle_click("cancel", {
            "kind": "paused", "filename": FILE_A, "identity": "job-1", "print_duration": 100,
        })
    assert "different print" in out_resume and "Nothing sent" in out_resume
    assert "different print" in out_cancel and "Nothing sent" in out_cancel
    fake_btn_ctrl.resume.assert_not_called()
    fake_btn_ctrl.cancel.assert_not_called()


def test_pending_launch_notice_hides_paths_hashes_and_mentions(cfg, monkeypatch):
    hostile_remote = f"3mf_print/@everyone_plate_2_{SHA_A}.gcode"
    discord = fake_discord.FakeDiscord(
        auto=False, chat_id=int(cfg["discord"]["chat_id"]),
        operator_id=int(cfg["discord"]["allowed_user_ids"]),
    )
    core = runtime.BotCore(discord.client, cfg)
    lease = launch_state.acquire("printer-a", remote=hostile_remote)
    lease.submitting()
    try:
        run(core.announce_pending_launch())
    finally:
        lease.release()
        launch_state.reset_submitted()

    assert len(discord.sent) == 1
    assert "@\u200beveryone · Plate 2" in discord.sent[0]
    assert "@everyone" not in discord.sent[0]
    assert SHA_A not in discord.sent[0]
    assert "3mf_print/" not in discord.sent[0]

    discord2 = fake_discord.FakeDiscord(
        auto=False, chat_id=int(cfg["discord"]["chat_id"]),
        operator_id=int(cfg["discord"]["allowed_user_ids"]),
    )
    core2 = runtime.BotCore(discord2.client, cfg)
    monkeypatch.setattr(launch_state, "pending",
                        lambda *a, **k: [{"printer": "printer-a", "phase": "submitting",
                                          "remote": "",
                                          "job_json": "/srv/private/vault/Secret_Job_v2.json"}])
    run(core2.announce_pending_launch())
    assert "Secret Job v2" in discord2.sent[0]
    assert "/srv/private" not in discord2.sent[0] and ".json" not in discord2.sent[0]


def test_plate_question_escapes_plan_supplied_plate_labels_2039():
    plan = {
        "plan_id": "plan-labels",
        "title": "Desk Stand",
        "parts": [
            {"id": "p1", "label": "@everyone lid", "quantity": 1, "completed_quantity": 0,
             "run_id": 1, "plate_id": 1, "gcode_file": "plate_1.gcode",
             "job_json": "/x/JOB.json", "gcode_path": "/x/plate_1.gcode"},
            {"id": "p2", "label": "@here base", "quantity": 1, "completed_quantity": 0,
             "run_id": 1, "plate_id": 2, "gcode_file": "plate_2.gcode",
             "job_json": "/x/JOB.json", "gcode_path": "/x/plate_2.gcode"},
        ],
    }
    question, labels, ids = print_next.plate_question(plan)
    shown = "\n".join([question, *labels])
    assert "@everyone" not in shown and "@here" not in shown
    assert any("@\u200beveryone lid" in label for label in labels)
    assert any("@\u200bhere base" in label for label in labels)
    assert ids == ["p1", "p2"]


def test_plate_question_escaped_labels_stay_unique_and_within_limit_2039():
    def part(pid, label):
        return {"id": pid, "label": label, "quantity": 1, "completed_quantity": 0,
                "run_id": 1, "plate_id": int(pid[1:]), "gcode_file": f"plate_{pid}.gcode",
                "job_json": "/x/JOB.json", "gcode_path": f"/x/plate_{pid}.gcode"}

    plan = {"plan_id": "plan-dupes", "title": "Desk Stand",
            "parts": [part("p1", "@here base"), part("p2", "@here base"),
                      part("p3", "@everyone " + "x" * 80)]}
    question, labels, ids = print_next.plate_question(plan)
    picks = labels[:-1]
    assert len(set(picks)) == len(picks)
    assert ids[picks.index(picks[1])] == "p2"
    assert all(len(label) <= print_next.PLATE_LABEL_LIMIT for label in labels)
    assert not any("@here" in label or "@everyone" in label for label in labels)


def test_plate_question_id_suffix_never_collides_with_an_earlier_label_2039(monkeypatch):
    def part(pid):
        return {"id": pid, "label": pid, "quantity": 1, "completed_quantity": 0,
                "run_id": 1, "plate_id": 1, "gcode_file": f"{pid}.gcode",
                "job_json": "/x/JOB.json", "gcode_path": f"/x/{pid}.gcode"}

    titles = {"pa": "Plate", "pb": "Plate (p2)", "p2": "Plate"}
    monkeypatch.setattr(print_next, "plate_choice_label", lambda p, number=None: titles[p["id"]])
    plan = {"plan_id": "plan-suffix", "title": "Desk Stand",
            "parts": [part("pa"), part("pb"), part("p2")]}
    question, labels, ids = print_next.plate_question(plan)
    picks = labels[:-1]
    assert ids == ["pa", "pb", "p2"]
    assert len(set(picks)) == len(picks)
    assert all(ids[picks.index(label)] == pid for label, pid in zip(picks, ids, strict=True))


def test_print_again_failed_start_uses_sanitized_title_2039(cfg, tmp_path, monkeypatch):
    # #2039 criterion 4: a failed /print-again start must not post the raw
    # target['title'] (a private path plus an @mention), only the chat-safe
    # label shown in the preparation notice above it (#2101 review finding).
    archive = tmp_path / "archive"
    monkeypatch.setattr(pc, "ARCHIVE", archive)
    monkeypatch.setattr(summary, "ARCHIVE", archive)
    monkeypatch.setattr(pc, "PRINT_NUMBERS", tmp_path / "print_numbers.json")
    monkeypatch.setattr(pc, "REPRINT_RUNS", tmp_path / "reprint_runs.json")
    monkeypatch.setenv("REPRINT_QUEUE_STATE", str(tmp_path / "reprint_queue.json"))

    hostile = "/srv/private/vault/@everyone_Bracket_v2.3mf"
    _job, gcode, sha = _make_archived_job(archive, "hostile--1", hostile, "hostile", 100)
    assert sha != SHA_A
    from tests.print_number_fixtures import fingerprint_launches
    fingerprint_launches()

    started_targets = []

    async def fake_start(target):
        started_targets.append(dict(target))
        return False, ""  # ok=False -> the failed-start message branch

    def send_command(text):
        discord = fake_discord.FakeDiscord(
            auto=False, chat_id=int(cfg["discord"]["chat_id"]),
            operator_id=int(cfg["discord"]["allowed_user_ids"]),
        )
        core = runtime.BotCore(discord.client, cfg, router=Router())
        confirm = mock.AsyncMock(return_value=pc.AGAIN_LABEL)
        with mock.patch.object(handler_plugin, "_confirm", confirm), \
                mock.patch.object(print_next, "start", side_effect=fake_start), \
                mock.patch.object(summary, "_print_number", return_value=9):
            run(core.handle_message(discord.message(text)))
        return discord

    disc = send_command("/print-again 1")
    all_text = "\n".join(disc.sent)
    assert len(started_targets) == 1
    expected = print_name.chat_label(hostile, print_number=None)
    assert expected in all_text
    assert "Did not start" in all_text
    assert "/srv/private" not in all_text
    assert "@everyone" not in all_text
    assert "Bracket" in all_text


def test_plate_question_duplicate_suffix_escapes_the_plan_supplied_id_2039():
    def part(pid, label):
        return {"id": pid, "label": label, "quantity": 1, "completed_quantity": 0,
                "run_id": 1, "plate_id": 1, "gcode_file": "p.gcode",
                "job_json": "/x/JOB.json", "gcode_path": "/x/p.gcode"}

    hostile = "@everyone\nINJECT " + "z" * 80
    plan = {"plan_id": "plan-id-escape", "title": "Desk Stand",
            "parts": [part("p1", "lid"), part(hostile, "lid")]}
    question, labels, ids = print_next.plate_question(plan)
    picks = labels[:-1]
    assert len(set(picks)) == len(picks)
    assert ids == ["p1", hostile]
    assert "@everyone" not in "\n".join(picks) and "\n" not in "".join(picks)
    assert all(len(label) <= print_next.PLATE_LABEL_LIMIT for label in labels)
