"""Hashing and copying whole files must not hold the event loop (every chat waits on it).

Two places did: ``prepared_intake._deliver``, which hashes each sliced file again before it sends or packages
it, and ``upload_collection.handle``, which hashes and copies every upload added to a project. The tests check
which thread does the work, and that messages arriving during a copy are answered as if it had been instant.
"""
import asyncio
import json
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.core import delivery, prepared_intake
from print_handy.core import upload_collection as uc
from print_handy.core.link_intake import PromptExpired
from .test_delivery import _job_with, config_for, use_config

GATE_S = 3  # only ever waited out when the event loop is blocked, which is the failure


# ----------------------------------------------------------------------------- sending the sliced files

def _deliver(tmp_path, monkeypatch, change=None):
    """One "Send the files here" for two plates; returns what was sent, the receipt and the hash threads."""
    job, gcodes, recorded = _job_with(tmp_path, "G1 X1\n", "G1 X2\n")
    jp = tmp_path / "JOB.json"
    jp.write_text(json.dumps(job))
    use_config(monkeypatch, config_for("sovol.sv06", ["printer", "discord"]))
    if change:
        change(gcodes)
    real, threads, sent = delivery.sha256, [], []

    def sha256(path):
        threads.append(threading.get_ident())
        return real(path)
    monkeypatch.setattr(delivery, "sha256", sha256)

    class Adapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            sent.append(content)
            return S(success=True)
    receipt = {"gcode_sha256": recorded}
    asyncio.run(prepared_intake._deliver(Adapter(), S(chat_id="c1", thread_id=None), None, "discord", receipt, jp,
                                         [str(g) for g in gcodes], ["discord"]))
    return sent, receipt, threads, gcodes


def test_sliced_files_are_hashed_off_the_loop_once_each_and_sent_in_order(tmp_path, monkeypatch):
    sent, receipt, threads, gcodes = _deliver(tmp_path, monkeypatch)
    assert len(threads) == 2 and threading.get_ident() not in threads
    assert [m.rsplit("MEDIA:", 1)[-1] for m in sent[:2]] == [str(g) for g in gcodes]
    assert sent[2] == "Sent 2 of 2 file(s) here. Nothing was uploaded to a printer or started."
    assert receipt["deliveries"][0]["complete"] is True


def test_a_changed_second_plate_still_refuses_the_whole_delivery(tmp_path, monkeypatch):
    sent, receipt, threads, _ = _deliver(tmp_path, monkeypatch, lambda gcodes: gcodes[1].write_text("G1 X9\n"))
    assert threading.get_ident() not in threads
    assert sent == ["The files were not sent here: plate_2.gcode changed after slicing; reslice before delivery. "
                    "Nothing was uploaded to a printer or started."]
    assert receipt["deliveries"][0]["complete"] is False


def test_a_stop_while_the_files_are_hashed_waits_and_sends_nothing(tmp_path, monkeypatch):
    job, gcodes, recorded = _job_with(tmp_path, "G1 X1\n")
    jp = tmp_path / "JOB.json"
    jp.write_text(json.dumps(job))
    use_config(monkeypatch, config_for("sovol.sv06", ["printer", "discord"]))
    real, started, release, ended, sent = delivery.sha256, threading.Event(), threading.Event(), [], []

    def sha256(path):
        started.set()
        ended.append(release.wait(GATE_S))
        return real(path)
    monkeypatch.setattr(delivery, "sha256", sha256)

    class Adapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            sent.append(content)
    receipt = {"gcode_sha256": recorded}

    async def main():
        task = asyncio.ensure_future(prepared_intake._deliver(
            Adapter(), S(chat_id="c1", thread_id=None), None, "discord", receipt, jp, [str(gcodes[0])], ["discord"]))
        await asyncio.to_thread(started.wait, GATE_S)
        task.cancel()
        for _ in range(20):
            await asyncio.sleep(0)
        waited = not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return waited
    assert asyncio.run(main()) and ended == [True]
    assert sent == [] and "deliveries" not in receipt


# ----------------------------------------------------------------------------- collecting uploads

@pytest.fixture
def store(tmp_path, monkeypatch):
    state = tmp_path / "state" / uc.STATE_NAME
    monkeypatch.setattr(uc, "_state_path", lambda: state)
    return state


@pytest.fixture
def held_copy(monkeypatch):
    """The copy of a file named first.stl stops halfway until the event loop releases it."""
    real = shutil.copy2
    gate = S(started=threading.Event(), release=threading.Event(), released=[], threads=[], fail=False)

    def copy2(src, dst, **kwargs):
        gate.threads.append(threading.get_ident())
        if Path(dst).name == "first.stl":
            Path(dst).write_bytes(Path(src).read_bytes()[:2])
            gate.started.set()
            gate.released.append(gate.release.wait(GATE_S))
            if gate.fail:
                raise OSError("disk full")
        return real(src, dst, **kwargs)
    monkeypatch.setattr(uc.shutil, "copy2", copy2)
    return gate


class Chat:
    """Sends messages to one collection scope; every question expires unless an answer is given."""

    def __init__(self, tmp_path):
        self.tmp_path, self.questions, self.sent, self.intakes = tmp_path, [], [], []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)

    def message(self, text, *names, user="u1", answer=None):
        files = []
        for name in names:
            path = self.tmp_path / "cache" / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"bytes of " + name.encode())
            files.append(path)

        async def ask(question, choices):
            self.questions.append((question, list(choices)))
            await asyncio.sleep(0)  # a person answers later, never within the same step of the loop
            if answer in choices:
                return choices.index(answer)
            raise PromptExpired("x")

        async def run_intake(paths, row):
            self.intakes.append([Path(p).name for p in paths])
            return {"action": "skip", "reason": "intake ran"}
        source = S(platform=S(value="discord"), chat_id="c1", thread_id=None, user_id=user)
        return uc.handle(S(source=source, text=text, message_id=names[0] if names else "m"), self,
                         printer_id=None, files=files, run_intake=run_intake, ask=ask)


def _names(user="u1"):
    row = uc.current(uc.scope_key(S(platform=S(value="discord"), chat_id="c1", thread_id=None, user_id=user)))
    return row and [f["name"] for f in row["files"]]


async def _during_the_copy(gate, first, *later):
    """Start `later` while `first` is halfway through its copy, then let the copy finish."""
    tasks = [asyncio.ensure_future(first)]
    await asyncio.to_thread(gate.started.wait, GATE_S)
    tasks += [asyncio.ensure_future(m) for m in later]
    for _ in range(20):  # each later message runs as far as it can
        await asyncio.sleep(0)
    gate.release.set()
    return await asyncio.gather(*tasks, return_exceptions=True)


def test_uploads_are_hashed_and_copied_off_the_loop(store, tmp_path, monkeypatch, held_copy):
    held_copy.release.set()
    real, hashed = uc._sha256, []

    def sha(path):
        hashed.append(threading.get_ident())
        return real(path)
    monkeypatch.setattr(uc, "_sha256", sha)
    asyncio.run(Chat(tmp_path).message("add to project", "a.stl", "b.stl"))
    assert len(hashed) == len(held_copy.threads) == 2
    assert threading.get_ident() not in hashed + held_copy.threads
    assert _names() == ["a.stl", "b.stl"]


def test_messages_during_a_copy_wait_their_turn_without_stopping_the_loop(store, tmp_path, held_copy):
    chat = Chat(tmp_path)
    results = asyncio.run(_during_the_copy(
        held_copy, chat.message("add to project", "first.stl"),
        chat.message("add to project", "second.stl"),
        chat.message("", "third.stl", answer=uc.ADD_LABEL),  # asked, because the project is open by then
        chat.message("", "other.stl", user="u2"),  # somebody else's ordinary upload
        chat.message("add to project", "fourth.stl")))
    assert held_copy.released == [True]  # the loop ran during the copy, so it could release it
    assert _names() == ["first.stl", "second.stl", "fourth.stl", "third.stl"]  # third.stl answered a question first
    [join] = [q for q, choices in chat.questions if uc.ADD_LABEL in choices]
    assert "(2 so far)" in join
    assert results[3] is None and _names("u2") is None


def test_done_during_a_copy_takes_that_file_and_not_a_later_one(store, tmp_path, held_copy):
    chat = Chat(tmp_path)
    asyncio.run(_during_the_copy(
        held_copy, chat.message("add to project", "first.stl"),
        chat.message("done adding"), chat.message("add to project", "later.stl")))
    assert held_copy.released == [True]
    assert chat.intakes == [["first.stl"]]
    assert _names() == ["later.stl"]


def test_a_stop_during_a_copy_waits_for_the_whole_file(store, tmp_path, held_copy):
    chat = Chat(tmp_path)

    async def main():
        task = asyncio.ensure_future(chat.message("add to project", "first.stl"))
        await asyncio.to_thread(held_copy.started.wait, GATE_S)
        task.cancel()
        for _ in range(20):
            await asyncio.sleep(0)
        waited = not task.done()
        held_copy.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return waited
    assert asyncio.run(main())
    [entry] = uc.current(uc.scope_key(S(platform=S(value="discord"), chat_id="c1", thread_id=None,
                                        user_id="u1")))["files"]
    assert Path(entry["path"]).read_bytes() == b"bytes of first.stl" and chat.questions == []


def test_a_failed_copy_counts_nothing_and_lets_the_next_message_in(store, tmp_path, held_copy):
    held_copy.fail = True
    chat = Chat(tmp_path)
    results = asyncio.run(_during_the_copy(held_copy, chat.message("add to project", "first.stl"),
                                           chat.message("add to project", "second.stl")))
    assert held_copy.released == [True]
    assert isinstance(results[0], OSError) and _names() == ["second.stl"]
