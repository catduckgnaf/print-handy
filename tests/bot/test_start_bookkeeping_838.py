"""#838 item 8: a launch lease left by a hard kill gets one startup notice
naming the file and the reconcile command. Offline: fake Discord, isolated
launch database (the root conftest points PRINT_HANDY_LAUNCH_DB at tmp).
"""
import asyncio

from corpus import fake_discord
from print_handy import settings
from print_handy.bot import runtime
from print_handy.core import launch_state

OPERATOR = "200000000000000002"


def run(coro):
    return asyncio.run(coro)


def make(cfg):
    discord = fake_discord.FakeDiscord(auto=False, chat_id=int(cfg["discord"]["chat_id"]),
                                       operator_id=int(OPERATOR))
    return discord, runtime.BotCore(discord.client, cfg)


def test_pending_launch_posts_one_notice_naming_file_and_command(cfg):
    discord, core = make(cfg)
    lease = launch_state.acquire("printer-a", remote="widget_abc123.gcode")
    lease.submitting()  # the hard-kill window: submitted, never settled
    try:
        run(core.announce_pending_launch())
        run(core.announce_pending_launch())  # a second startup pass in one process stays at one post
    finally:
        lease.release()
        launch_state.reset_submitted()  # submitting() sets a process global; do not leak it
    notices = [text for text in discord.sent if "widget abc123" in text]
    assert len(notices) == 1
    assert ".gcode" not in notices[0]
    assert "New prints wait until it is settled" in notices[0]
    assert "reconcile-launch" not in notices[0] and "python3 -m" not in notices[0]  # chat users have no shell


def test_no_pending_launch_posts_nothing(cfg):
    discord, core = make(cfg)
    run(core.announce_pending_launch())
    assert discord.sent == []


def test_a_removed_printers_held_start_is_left_out_of_the_notice(cfg, tmp_path, monkeypatch):
    """#2036: a lease a removed printer left behind blocks no roster printer, so the notice
    that says new prints wait names only the roster printer's held start."""
    monkeypatch.delenv("PRINT_HANDY_LAUNCH_DB")
    monkeypatch.setattr(settings, "state_dir", lambda data=None: tmp_path)
    base = cfg["printers"][0]
    cfg["printers"] = [{**base, "id": pid} for pid in ("front-ad5x", "back-ad5x", "garage-ad5x")]
    monkeypatch.setattr(settings, "current", lambda: cfg)
    for pid in ("back-ad5x", "garage-ad5x"):
        lease = launch_state.acquire(pid, remote=f"{pid}_part.gcode")
        lease.submitting()
        lease.uncertain("never confirmed")
    launch_state.reset_submitted()
    cfg["printers"] = [entry for entry in cfg["printers"] if entry["id"] != "back-ad5x"]
    assert {row["printer"] for row in launch_state.pending()} == {"back-ad5x", "garage-ad5x"}
    discord, core = make(cfg)
    run(core.announce_pending_launch())
    [notice] = discord.sent
    assert "garage-ad5x part" in notice and "back-ad5x part" not in notice and ".gcode" not in notice
    assert "launches are held" not in notice


def test_a_leased_row_that_never_submitted_posts_nothing(cfg):
    discord, core = make(cfg)
    lease = launch_state.acquire("printer-a", remote="widget_abc123.gcode")  # killed before submitting
    try:
        run(core.announce_pending_launch())
    finally:
        lease.release()
    assert discord.sent == []
