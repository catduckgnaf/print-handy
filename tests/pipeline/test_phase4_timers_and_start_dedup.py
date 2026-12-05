"""Phase 4 regressions: progress timers stop on terminal/cancel and no duplicate start post (#1947)."""
import asyncio
import contextlib
import json
import stat
import time
from types import SimpleNamespace as S

import pytest

from print_handy.core import prepared_intake
from print_handy.core.prompts import gateway as prompts_gateway
from print_handy.intake import fit_flow as intake_fit_flow
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import moonraker_event_listener as mel
from print_handy.runtime import print_next
from tests.pipeline.test_color_intake import state
from tests.pipeline.test_prepared_intake import Adapter, env  # noqa: F401


class _Clock:
    def __init__(self, start=100.0):
        self.now = start

    def __call__(self):
        return self.now


class _ProgressAdapter:
    """Adapter without scripted picks/clicks so _with_stop and FitStatus run real progress timers."""

    def __init__(self):
        self.clarifies = []
        self.prompt_edits = []
        self.message_edits = []
        self.sent = []
        self.retired = []
        self.prompt_edited_event = asyncio.Event()
        self.message_edited_event = asyncio.Event()
        self.sent_event = asyncio.Event()

    async def send_clarify(self, **kw):
        self.clarifies.append(kw)
        return S(success=True, message_id="stop-msg-1")

    async def edit_prompt(self, cid, content):
        self.prompt_edits.append((cid, content))
        self.prompt_edited_event.set()
        return True

    async def edit_message(self, chat_id, message_id, content, metadata=None):
        self.message_edits.append((chat_id, message_id, content))
        self.message_edited_event.set()
        return S(success=True, message_id=message_id)

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append((chat_id, content))
        self.sent_event.set()
        return S(success=True, message_id=f"sent-{len(self.sent)}")

    async def retire_prompt(self, cid):
        self.retired.append(cid)


@pytest.mark.parametrize("outcome", ["success", "cancel", "failure"])
def test_with_stop_ticker_stops_after_terminal_or_cancelled_outcome(monkeypatch, outcome):
    """_with_stop stops its step-progress ticker after completion, Stop cancellation, or failure."""
    monkeypatch.setattr(prepared_intake, "STEP_PROGRESS_TICK_S", 0.01)
    adapter = _ProgressAdapter()
    src = S(chat_id="c1", thread_id=None, user_id="u1")

    async def main():
        if outcome == "success":
            async def work():
                await asyncio.sleep(0.045)
                return "ok"

            got = await prepared_intake._with_stop(
                adapter, src, "k-succ", None, "Slicing. Press Stop to cancel.", work(), allow_stop=True
            )
            assert got == "ok"
            assert adapter.prompt_edits
            assert adapter.message_edits[-1][2].startswith("Slicing: done,")
        elif outcome == "cancel":
            async def work():
                await asyncio.Event().wait()

            async def trigger_stop():
                await adapter.prompt_edited_event.wait()
                prompts_gateway().resolve_gateway_clarify(
                    adapter.clarifies[0]["clarify_id"], prepared_intake.STOP_LABEL
                )

            stopper = asyncio.create_task(trigger_stop())
            with pytest.raises(prepared_intake.Stopped):
                await prepared_intake._with_stop(
                    adapter, src, "k-canc", None, "Slicing. Press Stop to cancel.", work(), allow_stop=True
                )
            await stopper
        else:
            async def work():
                await asyncio.sleep(0.035)
                raise RuntimeError("boom")

            with pytest.raises(RuntimeError, match="boom"):
                await prepared_intake._with_stop(
                    adapter, src, "k-fail", None, "Slicing. Press Stop to cancel.", work(), allow_stop=True
                )

        settled = (len(adapter.prompt_edits), len(adapter.message_edits), len(adapter.sent))
        await asyncio.sleep(0.06)
        assert (len(adapter.prompt_edits), len(adapter.message_edits), len(adapter.sent)) == settled

    asyncio.run(main())


def test_fit_status_heartbeat_stops_after_finish_or_cancel(monkeypatch):
    """FitStatus emits zero heartbeat edits or posts after finish() or task cancellation."""
    monkeypatch.setattr(intake_fit_flow, "FIT_HEARTBEAT_S", 0.01)
    monkeypatch.setattr(intake_fit_flow, "FIT_QUIET_S", 0.0)
    src = S(chat_id="c1", thread_id="t9")

    async def main():
        clock = _Clock()
        adapter = _ProgressAdapter()
        status = intake_fit_flow.FitStatus(adapter, src, {"thread_id": "t9"}, clock=clock)

        async def work():
            for _ in range(3):
                await asyncio.sleep(0.015)
                clock.now += 15
            return "fits"

        assert await status.run("checking layout", work()) == "fits"
        await status.finish("fits")
        assert adapter.sent
        assert adapter.message_edits[-1][2].startswith("Fit check done in ")
        settled = (len(adapter.message_edits), len(adapter.sent))
        await asyncio.sleep(0.06)
        assert (len(adapter.message_edits), len(adapter.sent)) == settled

        # Cancellation path
        adapter2 = _ProgressAdapter()
        status2 = intake_fit_flow.FitStatus(adapter2, src, {"thread_id": "t9"}, clock=_Clock())

        async def never():
            await asyncio.Event().wait()

        task = asyncio.create_task(status2.run("checking layout", never()))
        await adapter2.message_edited_event.wait()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        settled2 = (len(adapter2.message_edits), len(adapter2.sent))
        await asyncio.sleep(0.06)
        assert (len(adapter2.message_edits), len(adapter2.sent)) == settled2

    asyncio.run(main())


def test_start_progress_watcher_stops_after_completion_or_cancel(tmp_path, monkeypatch):
    """_with_start_progress cancels its TIMING.jsonl watcher cleanly on completion or cancellation."""
    monkeypatch.setattr(prepared_intake, "START_PROGRESS_POLL_S", 0.01)
    monkeypatch.setattr(prepared_intake, "START_PROGRESS", [("upload", 0.0, "Uploading to printer.")])
    monkeypatch.setattr(prepared_intake, "START_PROGRESS_VOICE", {})
    job_path = tmp_path / "JOB.json"
    job_path.write_text("{}")
    timing_path = tmp_path / "TIMING.jsonl"
    src = S(chat_id="c1", thread_id=None, user_id="u1")

    async def main():
        adapter = _ProgressAdapter()
        timing_path.write_text("")

        async def work():
            await asyncio.sleep(0.005)
            timing_path.write_text(json.dumps({"stage": "upload"}) + "\n")
            await asyncio.sleep(0.03)
            return "started"

        assert await prepared_intake._with_start_progress(
            adapter, src, None, job_path, work(), clock=_Clock()
        ) == "started"
        assert adapter.sent == [("c1", "Uploading to printer.")]
        settled = (len(adapter.message_edits), len(adapter.sent))
        await asyncio.sleep(0.06)
        assert (len(adapter.message_edits), len(adapter.sent)) == settled

        adapter2 = _ProgressAdapter()
        timing_path.write_text("")

        async def slow_work():
            await asyncio.sleep(0.005)
            timing_path.write_text(json.dumps({"stage": "upload"}) + "\n")
            await asyncio.Event().wait()

        task = asyncio.create_task(
            prepared_intake._with_start_progress(adapter2, src, None, job_path, slow_work(), clock=_Clock())
        )
        await adapter2.sent_event.wait()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        settled2 = (len(adapter2.message_edits), len(adapter2.sent))
        await asyncio.sleep(0.06)
        assert (len(adapter2.message_edits), len(adapter2.sent)) == settled2

    asyncio.run(main())


def test_replayed_start_claim_does_not_relaunch_and_listener_posts_once(env, tmp_path, monkeypatch):  # noqa: F811
    """One confirmed start launches once, refuses a replayed claim, and yields at most one start post."""
    # 1. Replace env's print-now-stub with a logging stub so any real subprocess launch is recorded.
    stub = env.tmp / "print-now-stub"
    launch_log = tmp_path / "launch.log"
    stub.write_text(f'#!/bin/sh\necho "launched:$2" >> "{launch_log}"\necho "started $2"\n')
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)

    # Prepared intake starts once on confirmation (calling the logging stub once).
    event = S(
        source=S(chat_id="c1", thread_id=None, user_id="u"),
        message_id="m-dedup",
        text="https://www.printables.com/model/1-ghost",
    )
    adapter = Adapter([2, 0, 0])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert len(env.starts) == 1
    assert len(launch_log.read_text(encoding="utf-8").splitlines()) == 1

    # 2. Replayed start claim / reconnect re-delivery of the same confirmed artifact is refused without relaunch.
    ok2, detail2 = asyncio.run(print_next.start(env.starts[0]))
    assert ok2 is False and "already started" in detail2
    assert len(launch_log.read_text(encoding="utf-8").splitlines()) == 1

    # 3. Listener suppresses start_message when print-now start claim is active and deduplicates reconnects.
    claims_file = tmp_path / "start_claims.json"
    notif_file = tmp_path / "notif_state.json"
    posted = []
    monkeypatch.setattr(launch_print_now, "START_CLAIMS", claims_file)
    monkeypatch.setattr(mel, "START_CLAIMS", claims_file)
    monkeypatch.setattr(mel, "NOTIFICATION_STATE", notif_file)
    monkeypatch.setattr(mel, "post", lambda msg: posted.append(msg) or True)
    monkeypatch.setattr(mel, "run_announcer", lambda reason: None)
    monkeypatch.setattr(mel, "announce_warmup_done", lambda filename: None)
    monkeypatch.setattr(mel, "post_exclude_objects", lambda filename: None)
    monkeypatch.setattr(mel, "start_message", lambda filename: f"PRINTING {filename}")
    monkeypatch.setattr(mel, "log", lambda line: None)
    monkeypatch.setattr(mel, "warn", lambda line: None)

    remote_claimed = "plate_1_" + "a" * 64 + ".gcode"
    launch_print_now.claim_start_announcement(remote_claimed, now=time.time())
    listener1 = mel.Listener()

    async def drive_claimed():
        await listener1.on_status({"state": "standby", "filename": ""}, "test")
        await listener1.on_status({"state": "printing", "filename": remote_claimed}, "test")
        await asyncio.gather(*listener1.background_tasks)

    asyncio.run(drive_claimed())
    assert [p for p in posted if "PRINTING " in p] == []

    # 4. Unclaimed reconnect / duplicate start transition for the same identity posts start_message once.
    remote_unclaimed = "plate_1_" + "b" * 64 + ".gcode"
    posted.clear()

    async def drive_twice():
        for _ in range(2):
            listener = mel.Listener()
            await listener.on_status({"state": "standby", "filename": ""}, "test")
            await listener.on_status(
                {"state": "printing", "filename": remote_unclaimed, "job_id": "job-dedup-1"}, "test"
            )
            await asyncio.gather(*listener.background_tasks)

    asyncio.run(drive_twice())
    assert [p for p in posted if "PRINTING " in p] == [f"PRINTING {remote_unclaimed}"]
