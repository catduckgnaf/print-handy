"""#2230 P28 / P29: a printer drops out or the service dies, with an AD5X and a U1 both working.

Each case hits one printer during approval, an uncertain submission or execution, then checks
that only that printer's work is recovered, that the other printer is not held up or credited,
and that no start is ever sent twice. Both jobs carry the same title and G-code, so both
printers know them by one file name. print_next.start and print-now are the real ones.
"""
import asyncio
import json
import time
import urllib.error
from datetime import datetime

import pytest

from corpus import fake_discord
from print_handy.bot import prompt_ledger, runtime
from print_handy.core import intake_retry, launch_state, prepared_intake, prompts
from print_handy.runtime import moonraker_discord_announcements as announcer
from print_handy.runtime import print_next
from tests.two_printers_2230 import (AD5X, NAME, PAIRS, U1, Killed, listener_process, make_job, start,
                                     two as two)

both_ways = pytest.mark.parametrize("hit, other", PAIRS, ids=["ad5x", "u1"])


def _starts(two, pid):
    return [name for where, name in two.fleet.starts if where == pid]


def _uploads(two, pid):
    return [name for where, name in two.fleet.uploads if where == pid]


# ---------------------------------------------------------------- during approval

@both_ways
def test_a_printer_that_drops_out_before_its_start_keeps_its_approval_and_holds_up_nobody(two, hit, other):
    jobs = {pid: make_job(two.archive, pid) for pid in (hit, other)}
    two.fleet[hit].offline = True
    ok, detail = start(two.fleet, two.disk, jobs[hit])
    assert not ok and print_next.explicit_refusal(detail) and "offline" in detail
    ok, detail = start(two.fleet, two.disk, jobs[other])
    assert ok, detail
    assert (len(_starts(two, hit)), len(_starts(two, other))) == (0, 1)
    assert _uploads(two, hit) == []  # nothing for it went anywhere, the other printer included
    two.fleet[hit].offline = False
    ok, detail = start(two.fleet, two.disk, jobs[hit])  # nothing was consumed by the refusal
    assert ok, detail
    assert (len(_starts(two, hit)), len(_starts(two, other))) == (1, 1)


def test_a_restart_during_both_approvals_starts_neither_and_both_can_be_asked_again(two):
    jobs = {pid: make_job(two.archive, pid) for pid in (AD5X, U1)}
    receipts = two.state / "model-link-intakes"
    receipts.mkdir(parents=True)
    for pid in jobs:
        (receipts / f"intake{pid.replace('-', '')}.json").write_text(json.dumps({"status": "SLICED"}))
        prompts.register(f"start-{pid}", f"model-link:{pid}", f"Is the bed clear on {NAME[pid]}?",
                         [print_next.START_LABEL, print_next.CANCEL_LABEL])
    two.disk.restart()
    for pid in jobs:
        assert not prompts.resolve_gateway_clarify(f"start-{pid}", print_next.START_LABEL)
        assert prompt_ledger.saved_job_state(f"intake{pid.replace('-', '')}") == "other"  # not started
    assert two.fleet.uploads == [] and two.fleet.starts == [] and launch_state.pending() == []
    for pid in jobs:
        ok, detail = start(two.fleet, two.disk, jobs[pid])
        assert ok, detail
    assert (len(_starts(two, AD5X)), len(_starts(two, U1))) == (1, 1)


# ---------------------------------------------------------------- during an uncertain submission

def _lose(two, pid, reached, killed):
    """The start request to ``pid`` goes out and the answer never comes back."""
    def lost(name):
        if reached:
            two.fleet.begin(pid, name)
        if killed:
            two.disk.kill()
        two.fleet[pid].offline = True  # the readback cannot reach it either
        raise urllib.error.URLError(ConnectionResetError("connection reset"))
    two.fleet.on_start[pid] = lost


def _interrupt(two, job, reached, killed):
    pid = job["printer_id"]
    _lose(two, pid, reached, killed)
    if killed:
        with pytest.raises(Killed):
            start(two.fleet, two.disk, job)
    else:
        ok, detail = start(two.fleet, two.disk, job)
        read = prepared_intake.classify_start(ok, detail)
        assert read.status == "START_PENDING" and read.started is None, detail
    two.disk.restart()
    two.fleet[pid].offline = False


def _see_file(two, pid, filename):
    """What ``pid``'s own listener does the moment its printer reports running ``filename``."""
    with listener_process(two, pid) as mel:
        listener = mel.Listener()
        listener.filename = filename
        listener._settle_launch_lease()


def _go_cold(two, pid):
    """``pid``'s own listener finds the printer idle and cold for the second time in two minutes."""
    with listener_process(two, pid) as mel, pytest.MonkeyPatch.context() as patch:
        patch.setattr(mel, "announce_start_abandoned", lambda filename: True)
        listener = mel.Listener()
        for name in mel.claimed_start_filenames():
            listener.abandoned_watch.observe(name, "standby", 0.0, 0.0, now=time.time() - 120,
                                             claimed_at=mel.start_claim_time(name))
        lease = launch_state.held(pid)
        if lease:
            leased = datetime.strptime(lease["updated_at"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
            listener.orphan_lease_watch.observe(f"lease:{lease['remote']}", "standby", 0.0, 0.0,
                                                now=time.time() - 120, claimed_at=leased)
        asyncio.run(listener.poll_abandoned_starts())


def _age_lease(pid):
    then = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - 3600))
    with launch_state.transaction(pid) as con:
        con.execute("UPDATE leases SET leased_at=?, updated_at=?", (then, then))


@pytest.mark.parametrize("killed", [True, False], ids=["service-killed", "printer-dropped"])
@pytest.mark.parametrize("reached", [True, False], ids=["reached", "never-reached"])
@both_ways
def test_a_lost_start_is_never_sent_again_and_only_its_own_printer_settles_it(two, hit, other, reached, killed):
    lost = make_job(two.archive, hit)
    _interrupt(two, lost, reached, killed)
    assert [row["printer"] for row in launch_state.pending()] == [hit]

    # The same approval pressed again, and the same model sent again as a new job.
    # Klipper can report standby and no file while a print's start macro still heats, so here only
    # Print Handy's own record can refuse.
    two.fleet[hit].state, two.fleet[hit].filename = "standby", ""
    ok, detail = start(two.fleet, two.disk, lost)
    assert not ok and "already started" in detail
    again = make_job(two.archive, hit, name="sent-again")
    ok, detail = start(two.fleet, two.disk, again)
    assert not ok and "uncertain" in detail and "Nothing uploaded or started" in detail, detail
    assert len(_starts(two, hit)) == 1

    # The other printer takes its own print of the same file, and running it proves nothing here.
    ok, detail = start(two.fleet, two.disk, make_job(two.archive, other))
    assert ok, detail
    remote, = set(_starts(two, hit) + _starts(two, other))  # one file name on both printers
    _see_file(two, other, remote)
    _go_cold(two, other)
    assert launch_state.held(hit)["remote"] == remote

    if reached:
        two.fleet.begin(hit, remote)
        _see_file(two, hit, remote)
    else:
        if not killed:
            # The failed readback already gave up the start claim, so the lease alone is watched,
            # and only once it is older than any claim.
            _go_cold(two, hit)
            assert launch_state.held(hit)
            _age_lease(hit)
        _go_cold(two, hit)
    assert launch_state.pending() == []
    assert (len(_starts(two, hit)), len(_starts(two, other))) == (1, 1)
    if not reached:
        ok, detail = start(two.fleet, two.disk, again)
        assert ok, detail
        assert (len(_starts(two, hit)), len(_starts(two, other))) == (2, 1)


def test_a_restart_names_every_held_start_with_its_own_printer(two):
    for pid in (AD5X, U1):
        _interrupt(two, make_job(two.archive, pid, title=f"Part for {pid[:5]}"), True, False)
    chat = fake_discord.FakeDiscord(auto=False, chat_id=111, operator_id=5)
    two.data["paths"]["cache"] = two.root / "cache"
    asyncio.run(runtime.BotCore(chat.client, two.data).announce_pending_launch())
    notice, = chat.sent
    for pid in (AD5X, U1):
        assert f"{pid[:5]}" in notice and f"on {NAME[pid]}" in notice, notice
    assert "New prints on those printers wait until it is settled" in notice


@both_ways
def test_a_restart_notice_does_not_hold_up_the_other_printer(two, hit, other):
    _interrupt(two, make_job(two.archive, hit), True, True)
    chat = fake_discord.FakeDiscord(auto=False, chat_id=111, operator_id=5)
    asyncio.run(runtime.BotCore(chat.client, two.data).announce_pending_launch())
    notice, = chat.sent
    assert f"on {NAME[hit]}" in notice and NAME[other] not in notice
    assert "New prints on that printer wait" in notice


def test_a_retry_cut_off_by_a_restart_is_pending_not_unstarted(two):
    """The receipt says RETRYING from before the start request: it may have reached the printer."""
    receipts = two.state / "model-link-intakes"
    receipts.mkdir(parents=True)
    path = receipts / f"{'a' * 64}.json"
    refusal = "REFUSED: printer is offline/unreachable. Nothing uploaded or started."
    path.write_text(json.dumps({
        "intake_id": path.stem, "status": "START_REFUSED", "uploaded": False, "started": False,
        "start_refusal_detail": refusal, "retry_target": make_job(two.archive, U1)}))
    receipt, target = intake_retry.claim(path, path.stem)
    assert target["printer_id"] == U1
    two.disk.restart()
    assert prompt_ledger.saved_job_state(path.stem) == "pending"
    notice = prompt_ledger.stale_notice(True, True, "pending", retired=True)
    assert "no print was started" not in notice and "Do not resend the model yet" in notice
    assert intake_retry.claim(path, path.stem)[1] is None  # and it is never replayed


# ---------------------------------------------------------------- during execution

@both_ways
def test_a_restart_while_both_print_starts_nothing_again_and_each_listener_finds_its_own_print(
        two, hit, other, capsys):
    jobs = {pid: make_job(two.archive, pid) for pid in (hit, other)}
    for job in jobs.values():
        ok, detail = start(two.fleet, two.disk, job)
        assert ok, detail
    remote, = set(_starts(two, hit))
    with listener_process(two, hit):
        announcer.main()
    two.fleet[hit].offline = True  # it drops off the network while the service restarts
    two.disk.restart()
    for pid, job in jobs.items():
        assert not start(two.fleet, two.disk, job)[0]
        assert launch_state.held(pid) is None
    with listener_process(two, hit):
        announcer.main()  # an unreadable printer changes nothing
        assert announcer.load_state()["printing"] is True
        assert announcer.load_state()["job_key"] == remote
    with listener_process(two, other) as mel:
        assert mel.start_claimed(remote)  # its start card is posted: no second "Print started"
    two.fleet[hit].offline = False
    with listener_process(two, hit) as mel:
        announcer.main()
        assert mel.start_claimed(remote)
        assert announcer.pending_completion_message(announcer.load_state()) is None
    assert (len(_starts(two, hit)), len(_starts(two, other))) == (1, 1)
    assert "complete" not in capsys.readouterr().out.casefold()
