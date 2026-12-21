"""#836: a claimed start that heats, then drops back to standby with cold heaters and never prints.

The start path now keeps such a start's lease uncertain, and the listener owns the follow-up:
after the printer has read standby/error with both heater targets at 0 for
``ABANDONED_START_COLD_S``, it edits the one start card once and releases the claim.
These tests drive the watch at its smallest seam, plus the card edit, the claim
release and the listener poll wiring.
"""
import asyncio
import json
import time

import pytest

from print_handy import instance

from print_handy.runtime import moonraker_event_listener as mel

FILE = "Replay-Part_plate_1_" + "ab" * 32 + ".gcode"


def cold(watch, filename=FILE, state="standby", now=1000.0):
    return watch.observe(filename, state, 0.0, 0.0, now=now)


def test_cold_standby_must_be_sustained_for_the_named_threshold():
    watch = mel.AbandonedStartWatch()
    assert mel.ABANDONED_START_COLD_S == 60.0
    assert cold(watch, now=1000.0) is False
    assert cold(watch, now=1000.0 + 59.9) is False
    assert cold(watch, now=1000.0 + 60.0) is True
    # Exactly once: later cold reads do not fire again for the same claimed start.
    assert cold(watch, now=1000.0 + 3600.0) is False


def test_error_state_with_cold_heaters_counts_as_abandoned():
    watch = mel.AbandonedStartWatch()
    assert watch.observe(FILE, "error", 0.0, 0.0, now=0.0) is False
    assert watch.observe(FILE, "error", 0.0, 0.0, now=61.0) is True


def test_any_heater_target_restarts_the_cold_window():
    watch = mel.AbandonedStartWatch()
    assert cold(watch, now=0.0) is False
    assert watch.observe(FILE, "standby", 200.0, 0.0, now=50.0) is False  # heating again: not abandoned
    assert cold(watch, now=60.0) is False   # the cold window restarted at the heating read
    assert cold(watch, now=120.0) is True


def test_printing_or_paused_never_reads_as_abandoned():
    watch = mel.AbandonedStartWatch()
    assert cold(watch, now=0.0) is False
    assert watch.observe(FILE, "printing", 0.0, 0.0, now=30.0) is False
    assert watch.observe(FILE, "paused", 0.0, 0.0, now=90.0) is False
    # The start took: the idle, cold printer after it is a finished print, never an abandoned
    # start (#1282), however long it stays that way.
    assert cold(watch, now=120.0) is False
    assert cold(watch, now=180.0) is False
    assert cold(watch, now=3600.0) is False


def test_a_reclaim_of_the_same_file_starts_a_fresh_window_after_a_print_took():
    watch = mel.AbandonedStartWatch()
    assert watch.observe(FILE, "printing", 220.0, 60.0, now=0.0, claimed_at=-10.0) is False
    assert watch.observe(FILE, "standby", 0.0, 0.0, now=100.0, claimed_at=-10.0) is False
    assert watch.observe(FILE, "standby", 0.0, 0.0, now=200.0, claimed_at=-10.0) is False
    # The same file claimed again (a reprint): its own start can be abandoned.
    assert watch.observe(FILE, "standby", 0.0, 0.0, now=300.0, claimed_at=290.0) is False
    assert watch.observe(FILE, "standby", 0.0, 0.0, now=360.0, claimed_at=290.0) is True


ZMOD_UPLOAD = "Tiny_plate_1_" + "ef" * 32 + ".gcode.3mf"


def test_issue_1282_a_zmod_print_that_completed_is_never_reported_as_abandoned(monkeypatch, tmp_path):
    """#1282 replay: print-now claims the uploaded X.gcode.3mf; the AD5X (ZMod) runs it as
    3mf_print/X.gcode, completes, then resets to standby with an empty filename and cold
    heaters. The old watch dropped the claim's window on the printing read and opened a fresh
    one on the first cold read after the print, so 60 s later the poll logged "claimed start
    never became a print", tried to edit the start card and released the launch lease."""
    claims = tmp_path / "claims.json"
    claimed_at = time.time() - 600
    claims.write_text(json.dumps({ZMOD_UPLOAD: claimed_at}))
    monkeypatch.setattr(mel, "START_CLAIMS", claims)
    listener = mel.Listener()
    reads = []
    monkeypatch.setattr(mel.print_control, "_call", lambda path: reads[-1])
    announced, released = [], []
    monkeypatch.setattr(mel, "announce_start_abandoned", lambda filename: announced.append(filename) or True)
    monkeypatch.setattr(mel, "release_start_claim", lambda filename: released.append(filename))
    monkeypatch.setattr(listener, "_release_abandoned_lease", lambda filename: released.append(filename))
    monkeypatch.setattr(mel, "log", lambda line: None); monkeypatch.setattr(mel, "warn", lambda line: None)

    def read(state, filename, extruder=0.0, bed=0.0):
        return {"result": {"status": {"print_stats": {"state": state, "filename": filename},
                                      "extruder": {"target": extruder}, "heater_bed": {"target": bed}}}}

    clock = [time.time()]
    monkeypatch.setattr(mel.time, "time", lambda: clock[0])
    for state, filename, extruder, bed in (
            ("printing", "3mf_print/" + ZMOD_UPLOAD[:-len(".3mf")], 220.0, 60.0),
            ("complete", "3mf_print/" + ZMOD_UPLOAD[:-len(".3mf")], 0.0, 0.0),
            ("standby", "", 0.0, 0.0), ("standby", "", 0.0, 0.0), ("standby", "", 0.0, 0.0)):
        reads.append(read(state, filename, extruder, bed))
        asyncio.run(listener.poll_abandoned_starts())
        clock[0] += 45.0
    assert announced == [] and released == []


def test_an_unreadable_target_is_not_evidence_of_anything():
    watch = mel.AbandonedStartWatch()
    assert cold(watch, now=0.0) is False
    assert watch.observe(FILE, "standby", None, 0.0, now=3600.0) is False
    assert cold(watch, now=3600.0) is False
    assert cold(watch, now=3660.0) is True


def test_a_new_claimed_file_gets_its_own_window():
    watch = mel.AbandonedStartWatch()
    assert cold(watch, now=0.0) is False
    other = "Other_plate_1_" + "cd" * 32 + ".gcode"
    assert cold(watch, filename=other, now=3600.0) is False
    assert cold(watch, filename=other, now=3660.0) is True


def _claimed_card(monkeypatch, tmp_path, message_id="777"):
    """A recorded start message for FILE, with the Discord edit captured."""
    edits = []
    from print_handy.runtime import print_alert_buttons as pab
    from print_handy.runtime import print_next
    monkeypatch.setattr(print_next, "peek_start_message_target",
                        lambda filename, now=None, printer_id=None:
                        (message_id, "chan-1", 1.0) if message_id else (None, None, None))
    monkeypatch.setattr(print_next, "consume_start_message", lambda *a, **k: True)
    monkeypatch.setattr(pab, "edit_message",
                        lambda token, channel, mid, text: edits.append((mid, channel, text)) or True)
    monkeypatch.setattr(mel, "_bot_token", lambda: "token")
    monkeypatch.setattr(mel, "_objects_line", lambda filename: "")
    monkeypatch.setattr(mel.print_summary, "format_event",
                        lambda event, filename, **kw: f"{mel.print_summary.VERBS[event]}: {filename}")
    monkeypatch.setattr(mel, "log", lambda line: None); monkeypatch.setattr(mel, "warn", lambda line: None)
    return edits


def test_announce_start_abandoned_edits_the_start_card_once_with_the_audit_wording(monkeypatch, tmp_path):
    edits = _claimed_card(monkeypatch, tmp_path)
    assert mel.announce_start_abandoned(FILE) is True
    assert len(edits) == 1 and edits[0][0] == "777" and edits[0][1] == "chan-1"
    assert edits[0][2].endswith(
        "The printer stopped preparing this job without printing. Check the IFS slot / HelixScreen.")


def test_announce_start_abandoned_without_a_recorded_card_posts_nothing(monkeypatch, tmp_path):
    edits = _claimed_card(monkeypatch, tmp_path, message_id=None)
    assert mel.announce_start_abandoned(FILE) is False
    assert edits == []  # no second post: the intake's card is the only start card there is


def test_release_start_claim_removes_only_the_matching_claim(tmp_path, monkeypatch):
    claims = tmp_path / "claims.json"
    claims.write_text(json.dumps({FILE: 1000.0, "other.gcode": 1000.0}))
    monkeypatch.setattr(mel, "START_CLAIMS", claims)
    mel.release_start_claim("3mf_print/" + FILE[:-len(".gcode")] + ".gcode")  # the printer's reported path
    assert json.loads(claims.read_text()) == {"other.gcode": 1000.0}
    mel.release_start_claim("never-claimed.gcode")  # no-op, no error
    assert json.loads(claims.read_text()) == {"other.gcode": 1000.0}


def test_poll_announces_and_releases_once_the_cold_window_is_met(monkeypatch):
    listener = mel.Listener()
    listener.abandoned_watch.observe(FILE, "standby", 0.0, 0.0, now=time.time() - 120)
    announced, released = [], []
    monkeypatch.setattr(mel, "claimed_start_filenames", lambda now=None: [FILE])
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})
    monkeypatch.setattr(mel, "announce_start_abandoned", lambda filename: announced.append(filename) or True)
    monkeypatch.setattr(mel, "release_start_claim", lambda filename: released.append(filename))
    monkeypatch.setattr(mel, "log", lambda line: None); monkeypatch.setattr(mel, "warn", lambda line: None)
    asyncio.run(listener.poll_abandoned_starts())
    assert announced == [FILE] and released == [FILE]
    asyncio.run(listener.poll_abandoned_starts())  # the claim is gone: nothing fires twice
    assert announced == [FILE] and released == [FILE]


OTHER = "Other_plate_1_" + "cd" * 32 + ".gcode"


def test_two_claims_each_keep_their_own_cold_window():
    """Codex P2 on #848: the poll feeds every outstanding claim the same empty-filename cold
    read, alternating filenames. A shared watch resets its window on every filename change, so
    neither claim ever reached 60 s; per-claim watches each fire at their own 60 s."""
    watch = mel.AbandonedStartWatch()
    for filename in (FILE, OTHER):
        assert cold(watch, filename=filename, now=1000.0) is False
    for filename in (FILE, OTHER):
        assert cold(watch, filename=filename, now=1030.0) is False
    assert cold(watch, filename=FILE, now=1060.0) is True    # FILE's own window, met
    assert cold(watch, filename=OTHER, now=1060.0) is True   # OTHER's own window, met
    assert cold(watch, filename=FILE, now=2000.0) is False   # still exactly once each
    assert cold(watch, filename=OTHER, now=2000.0) is False


def test_a_completed_claim_does_not_starve_the_next_claims_window():
    """Two claims: FILE's start completes (a printing read), OTHER's is abandoned. The poll
    keeps feeding both claims the idle cold reads, and OTHER must still be reported after its
    own sustained 60 s — the completed claim's interleaved reads must not reset it."""
    watch = mel.AbandonedStartWatch()
    assert watch.observe(FILE, "printing", 220.0, 60.0, now=0.0) is False  # FILE's start took
    assert cold(watch, filename=OTHER, now=10.0) is False                  # OTHER goes cold
    assert cold(watch, filename=FILE, now=20.0) is False                   # printer idle again
    assert cold(watch, filename=OTHER, now=40.0) is False
    assert cold(watch, filename=FILE, now=50.0) is False
    assert cold(watch, filename=OTHER, now=70.0) is True                   # OTHER's own 60 s


def test_a_retired_claim_gets_a_fresh_window_when_the_file_is_claimed_again():
    watch = mel.AbandonedStartWatch()
    assert cold(watch, now=0.0) is False
    assert cold(watch, now=60.0) is True
    watch.retire(FILE)  # the poll released the claim after firing
    assert cold(watch, now=120.0) is False  # a reprint of the same file starts a new window
    assert cold(watch, now=180.0) is True


def test_poll_reports_two_outstanding_claims_from_the_same_cold_reads(monkeypatch):
    """Poll level: two unexpired claims, the printer reports an empty filename, standby, cold.
    Both watches were seeded cold 120 s ago; one poll must announce and release both, not just
    whichever claim the shared watch happened to be tracking."""
    listener = mel.Listener()
    for filename in (FILE, OTHER):
        listener.abandoned_watch.observe(filename, "standby", 0.0, 0.0, now=time.time() - 120)
    announced, released = [], []
    monkeypatch.setattr(mel, "claimed_start_filenames", lambda now=None: [FILE, OTHER])
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})
    monkeypatch.setattr(mel, "announce_start_abandoned", lambda filename: announced.append(filename) or True)
    monkeypatch.setattr(mel, "release_start_claim", lambda filename: released.append(filename))
    monkeypatch.setattr(mel, "log", lambda line: None); monkeypatch.setattr(mel, "warn", lambda line: None)
    asyncio.run(listener.poll_abandoned_starts())
    assert announced == [FILE, OTHER] and released == [FILE, OTHER]


def test_poll_stays_quiet_while_the_claimed_start_is_heating(monkeypatch):
    listener = mel.Listener()
    announced = []
    monkeypatch.setattr(mel, "claimed_start_filenames", lambda now=None: [FILE])
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 220.0}, "heater_bed": {"target": 60.0}}}})
    monkeypatch.setattr(mel, "announce_start_abandoned", lambda filename: announced.append(filename) or True)
    monkeypatch.setattr(mel, "log", lambda line: None); monkeypatch.setattr(mel, "warn", lambda line: None)
    asyncio.run(listener.poll_abandoned_starts())
    assert announced == []


def test_an_abandoned_start_releases_its_launch_lease_for_the_next_print(monkeypatch):
    # #848 review: the start path keeps a preparing start's lease uncertain. When the printer
    # gives up on it, nothing else ever settled that lease, so every later print was refused
    # until someone ran reconcile-launch, which a chat user cannot.
    from print_handy.core import launch_state
    key = "flashforge-ad5x"
    lease = launch_state.acquire(key, job_json="/archive/a/JOB.json", gcode_sha256="a" * 64, remote=FILE)
    lease.submitting()
    lease.uncertain("preparing, never printed")
    listener = mel.Listener()
    listener.abandoned_watch.observe(FILE, "standby", 0.0, 0.0, now=time.time() - 120)
    monkeypatch.setattr(mel, "claimed_start_filenames", lambda now=None: [FILE])
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})
    monkeypatch.setattr(mel, "announce_start_abandoned", lambda filename: True)
    monkeypatch.setattr(mel, "release_start_claim", lambda filename: None)
    monkeypatch.setattr(mel, "log", lambda line: None); monkeypatch.setattr(mel, "warn", lambda line: None)
    from print_handy import listeners
    monkeypatch.setattr(listeners, "instance_printer_id", lambda: key)
    monkeypatch.setattr(mel.settings, "default_printer_id", lambda: key)
    asyncio.run(listener.poll_abandoned_starts())
    assert launch_state.pending(key) == []
    launch_state.acquire(key, job_json="/archive/b/JOB.json", gcode_sha256="b" * 64,
                         remote="Next.gcode").release()


def test_only_the_owning_listener_can_abandon_a_discord_start(monkeypatch, tmp_path):
    from print_handy import listeners
    from print_handy.runtime import start_claims

    claims = tmp_path / "claims.json"
    now = time.time()
    claims.write_text(json.dumps({FILE: now - 125, start_claims.PRINTERS_KEY: {FILE: "flashforge-ad5x"}}))
    monkeypatch.setattr(mel, "START_CLAIMS", claims)
    monkeypatch.setattr(mel, "START_CLAIM_TTL_S", 600)
    printer = "snapmaker-u1"
    monkeypatch.setattr(listeners, "instance_printer_id", lambda: printer)
    announced = []
    monkeypatch.setattr(mel, "announce_start_abandoned", announced.append)
    monkeypatch.setattr(mel.Listener, "_release_abandoned_lease", lambda *_: None)
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})

    def poll():
        listener = mel.Listener()
        listener.abandoned_watch.observe(FILE, "standby", 0.0, 0.0, now=now - 120, claimed_at=now - 125)
        asyncio.run(listener.poll_abandoned_starts())

    poll()
    assert announced == []
    assert json.loads(claims.read_text())[FILE] == now - 125
    printer = "flashforge-ad5x"
    poll()
    assert announced == [FILE]
    assert FILE not in json.loads(claims.read_text())


def test_release_abandoned_touches_only_that_files_sent_lease():
    from print_handy.core import launch_state
    key = "flashforge-ad5x"
    lease = launch_state.acquire(key, job_json="/archive/a/JOB.json", gcode_sha256="a" * 64, remote=FILE)
    assert launch_state.release_abandoned(key, FILE) is None  # leased: nothing was sent yet
    lease.submitting()
    assert launch_state.release_abandoned(key, FILE) is None  # its live owner is still deciding
    lease.uncertain("preparing")
    assert launch_state.release_abandoned(key, OTHER) is None
    assert launch_state.release_abandoned(key, "") is None
    assert launch_state.pending(key)[0]["phase"] == "uncertain"
    released = launch_state.release_abandoned(key, "3mf_print/" + FILE)
    assert released is None or released["reconciled"] == "not_started"
    if released is None:  # FILE is plain gcode: the printer reports it bare or under gcodes/
        released = launch_state.release_abandoned(key, "gcodes/" + FILE)
    assert released["reconciled"] == "not_started" and launch_state.pending(key) == []


def test_an_idle_sibling_never_abandons_a_claim_with_no_recorded_printer(monkeypatch, tmp_path):
    """An unnamed claim is the default printer's (#2082, #2083): a secondary listener
    reading an idle, cold printer leaves it and its start card alone."""
    from print_handy import listeners

    claims = tmp_path / "claims.json"
    now = time.time()
    claims.write_text(json.dumps({FILE: now - 125}))
    monkeypatch.setattr(mel, "START_CLAIMS", claims)
    monkeypatch.setattr(mel, "START_CLAIM_TTL_S", 600)
    monkeypatch.setattr(mel.settings, "default_printer_id", lambda: "flashforge-ad5x")
    printer = "snapmaker-u1"
    monkeypatch.setattr(listeners, "instance_printer_id", lambda: printer)
    announced = []
    monkeypatch.setattr(mel, "announce_start_abandoned", announced.append)
    monkeypatch.setattr(mel.Listener, "_release_abandoned_lease", lambda *_: None)
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})

    def poll():
        listener = mel.Listener()
        listener.abandoned_watch.observe(FILE, "standby", 0.0, 0.0, now=now - 120, claimed_at=now - 125)
        asyncio.run(listener.poll_abandoned_starts())

    poll()
    assert announced == []
    assert json.loads(claims.read_text())[FILE] == now - 125
    printer = "flashforge-ad5x"
    poll()
    assert announced == [FILE]


AD5X, U1 = "flashforge-ad5x", "snapmaker-u1"


@pytest.mark.parametrize("owner,sibling", [(AD5X, U1), (U1, AD5X)])
def test_only_owner_settles_uncertain_start_when_it_reports_printing(
        monkeypatch, tmp_path, owner, sibling):
    """An idle sibling cannot abandon or settle the owner's uncertain launch and card."""
    from print_handy import instance
    from print_handy.core import launch_state
    from print_handy.runtime import print_alert_buttons as pab
    from print_handy.runtime import print_next, start_claims

    now = time.time()
    claims = tmp_path / "claims.json"
    claims.write_text(json.dumps({FILE: now - 125, start_claims.PRINTERS_KEY: {FILE: owner}}))
    monkeypatch.setattr(mel, "START_CLAIMS", claims)
    monkeypatch.setattr(start_claims, "START_CLAIMS", claims)
    monkeypatch.setattr(mel, "START_CLAIM_TTL_S", 600)
    monkeypatch.setattr(print_next, "START_MESSAGES", tmp_path / "start_messages.json")
    print_next.record_start_message(FILE, "owner-card", chat_id="chan-1", printer_id=owner)
    monkeypatch.setattr(mel.settings, "default_printer_id", lambda: AD5X)
    lease = launch_state.acquire(owner, job_json="/archive/a/JOB.json", gcode_sha256="a" * 64, remote=FILE)
    lease.submitting()
    lease.uncertain("start response was lost; the printer is heating for this job")
    edits = []
    monkeypatch.setattr(pab, "edit_message", lambda token, channel, mid, text: edits.append((mid, text)) or True)
    monkeypatch.setattr(mel, "_bot_token", lambda: "token")
    monkeypatch.setattr(mel, "_objects_line", lambda filename: "")
    monkeypatch.setattr(mel.print_summary, "find_job", lambda *a, **k: (None, None))
    monkeypatch.setattr(mel, "log", lambda line: None); monkeypatch.setattr(mel, "warn", lambda line: None)
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})

    monkeypatch.setattr(instance, "_printer_id", sibling)
    other = mel.Listener()
    other.abandoned_watch.observe(FILE, "standby", 0.0, 0.0, now=now - 120, claimed_at=now - 125)
    asyncio.run(other.poll_abandoned_starts())
    assert not mel.start_claimed(FILE)
    assert mel.announce_warmup_done(FILE) is False
    other.filename = FILE
    other._settle_launch_lease()
    assert edits == []
    assert launch_state.pending(owner)[0]["phase"] == "uncertain"

    monkeypatch.setattr(instance, "_printer_id", owner)
    assert mel.start_claimed(FILE)
    owning_listener = mel.Listener()
    owning_listener.filename = FILE
    owning_listener._settle_launch_lease()
    assert mel.announce_warmup_done(FILE) is True
    assert launch_state.pending(owner) == []
    assert [mid for mid, _text in edits] == ["owner-card"]
    assert edits[0][1].startswith("Print started: ")


@pytest.mark.parametrize("owner,sibling,owner_name", [
    (AD5X, U1, "Flashforge AD5X"), (U1, AD5X, "Snapmaker U1"),
])
def test_only_owner_reports_a_genuinely_abandoned_start(monkeypatch, tmp_path, owner, sibling, owner_name):
    """Real claim, card and uncertain lease survive a sibling's cold polls, then settle on owner."""
    from print_handy import instance, notify
    from print_handy.core import launch_state
    from print_handy.launch import print_now
    from print_handy.runtime import print_alert_buttons as pab
    from print_handy.runtime import print_next, start_claims

    clock = [time.time()]
    monkeypatch.setattr(mel.time, "time", lambda: clock[0])
    claims = tmp_path / "claims.json"
    monkeypatch.setattr(mel, "START_CLAIMS", claims)
    monkeypatch.setattr(print_now, "START_CLAIMS", claims)
    monkeypatch.setattr(mel, "START_CLAIM_TTL_S", 600)
    print_now.claim_start_announcement(FILE, printer_id=owner)
    monkeypatch.setattr(print_next, "START_MESSAGES", tmp_path / "start_messages.json")
    print_next.record_start_message(FILE, "owner-card", chat_id="chan-1", printer_id=owner)
    lease = launch_state.acquire(owner, job_json="/archive/a/JOB.json", gcode_sha256="a" * 64, remote=FILE)
    lease.submitting()
    lease.uncertain("preparing, never printed")
    edits, emitted = [], []
    monkeypatch.setattr(pab, "edit_message", lambda token, channel, mid, text: edits.append((channel, mid, text)) or True)
    monkeypatch.setattr(notify, "emit_queued", lambda name, text: emitted.append(name))
    monkeypatch.setattr(mel, "_bot_token", lambda: "token")
    monkeypatch.setattr(mel, "_objects_line", lambda filename: "")
    monkeypatch.setattr(mel.print_summary, "find_job",
                        lambda *a, **k: ({"printer_id": owner, "title": "Bracket", "derived_plates": []}, None))
    monkeypatch.setattr(mel.print_summary._config, "cfg", lambda: {"printers": [
        {"id": AD5X, "name": "Flashforge AD5X"}, {"id": U1, "name": "Snapmaker U1"}]})
    monkeypatch.setattr(mel.settings, "default_printer_id", lambda: AD5X)
    monkeypatch.setattr(mel, "log", lambda line: None)
    monkeypatch.setattr(mel, "warn", lambda line: None)
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})

    monkeypatch.setattr(instance, "_printer_id", sibling)
    other = mel.Listener()
    asyncio.run(other.poll_abandoned_starts())
    clock[0] += mel.ABANDONED_START_COLD_S + 1
    asyncio.run(other.poll_abandoned_starts())
    assert edits == []
    assert start_claims.claimed_start_filenames(path=claims, printer_id=owner) == [FILE]
    assert launch_state.pending(owner)[0]["phase"] == "uncertain"

    monkeypatch.setattr(instance, "_printer_id", owner)
    listener = mel.Listener()
    asyncio.run(listener.poll_abandoned_starts())
    clock[0] += mel.ABANDONED_START_COLD_S - 1
    asyncio.run(listener.poll_abandoned_starts())
    assert edits == []
    assert launch_state.pending(owner)[0]["phase"] == "uncertain"
    clock[0] += 1
    asyncio.run(listener.poll_abandoned_starts())
    assert start_claims.claimed_start_filenames(path=claims, printer_id=owner) == []
    assert launch_state.pending(owner) == []
    assert len(edits) == 1
    channel, message, text = edits[0]
    assert (channel, message) == ("chan-1", "owner-card")
    assert text.startswith("Print did not start: ")
    assert "Print started" not in text
    assert f"Printer: {owner_name}" in text.splitlines()
    assert text.endswith(mel.ABANDONED_START_MESSAGE)
    assert emitted == []
    asyncio.run(listener.poll_abandoned_starts())
    assert len(edits) == 1


def test_an_abandoned_card_never_says_print_started_and_names_the_owning_printer(monkeypatch, tmp_path):
    """#2082: the AD5X prepared its start and dropped it. Its card is edited once to say the
    print did not start, on the AD5X, and no print_started event is published for it."""
    from print_handy import notify

    real_format_event = mel.print_summary.format_event
    edits = _claimed_card(monkeypatch, tmp_path)
    monkeypatch.setattr(mel.print_summary, "format_event", real_format_event)
    monkeypatch.setattr(mel.print_summary, "find_job",
                        lambda *a, **k: ({"printer_id": AD5X, "title": "Bracket", "derived_plates": []}, None))
    monkeypatch.setattr(mel.print_summary._config, "cfg", lambda: {"printers": [
        {"id": AD5X, "name": "Flashforge AD5X"}, {"id": U1, "name": "Snapmaker U1"}]})
    emitted = []
    monkeypatch.setattr(notify, "emit_queued", lambda name, text: emitted.append(name))
    assert mel.announce_start_abandoned(FILE) is True
    ((_mid, _channel, text),) = edits
    assert text.startswith("Print did not start: ")
    assert "Print started" not in text
    assert "Printer: Flashforge AD5X" in text.splitlines()
    assert text.endswith(mel.ABANDONED_START_MESSAGE)
    assert emitted == []


# ---- #2082: a failed abandonment edit is retried against its own card -------------------

def _real_store(monkeypatch, tmp_path):
    """The real start-message store in tmp_path, Discord edit scripted per call."""
    from print_handy.runtime import print_alert_buttons as pab, print_next
    monkeypatch.setattr(print_next, "START_MESSAGES", tmp_path / "start_messages.json")
    calls = []
    outcomes = []

    def edit(token, channel, mid, text):
        calls.append((mid, channel, text))
        # The store lock is never held across the network call.
        assert not print_next.state_file._held_counts(), "store lock held during Discord edit"
        result = outcomes.pop(0) if outcomes else True
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(pab, "edit_message", edit)
    monkeypatch.setattr(mel, "_bot_token", lambda: "token")
    monkeypatch.setattr(mel, "_objects_line", lambda filename: "")
    monkeypatch.setattr(mel, "log", lambda line: None); monkeypatch.setattr(mel, "warn", lambda line: None)
    return print_next, calls, outcomes


def test_failed_abandonment_edit_is_kept_and_retried_with_the_same_target(monkeypatch, tmp_path):
    print_next, calls, outcomes = _real_store(monkeypatch, tmp_path)
    print_next.record_start_message(FILE, "111", now=time.time(), chat_id="chan-A", printer_id=AD5X_ID)
    monkeypatch.setattr(instance, "printer_id", lambda: AD5X_ID)
    outcomes.extend([False, RuntimeError("discord 500"), True])
    assert mel.announce_start_abandoned(FILE) is False        # refused: card stays recorded
    mel.retry_abandoned_cards()                               # raised: still kept
    assert print_next.peek_start_message_target(FILE)[0] == "111"
    mel.retry_abandoned_cards(now=time.time() + 60)              # lands
    assert [(mid, ch) for mid, ch, _t in calls] == [("111", "chan-A")] * 3
    assert print_next.peek_start_message_target(FILE) == (None, None, None)
    assert print_next.pending_abandoned_cards(AD5X_ID) == []
    mel.retry_abandoned_cards()
    assert len(calls) == 3                                    # settled: nothing edits twice


def test_retry_never_consumes_or_edits_a_newer_launchs_card(monkeypatch, tmp_path):
    print_next, calls, outcomes = _real_store(monkeypatch, tmp_path)
    monkeypatch.setattr(instance, "printer_id", lambda: AD5X_ID)
    now = time.time()
    print_next.record_start_message(FILE, "111", now=now - 30, chat_id="chan-A", printer_id=AD5X_ID)
    outcomes.append(False)
    assert mel.announce_start_abandoned(FILE) is False
    # A newer launch of the same file records its own card before the retry runs.
    print_next.record_start_message(FILE, "222", now=now, chat_id="chan-B", printer_id=AD5X_ID)
    mel.retry_abandoned_cards()
    assert len(calls) == 1                                    # the stale retry made no edit
    assert print_next.pending_abandoned_cards(AD5X_ID) == []                    # and gave up
    assert print_next.peek_start_message_target(FILE)[:2] == ("222", "chan-B")  # newer card intact


def test_edit_in_flight_cannot_consume_a_card_recorded_during_the_edit(monkeypatch, tmp_path):
    """The newer claim lands between the edit and the consume: identity check keeps it."""
    print_next, calls, outcomes = _real_store(monkeypatch, tmp_path)
    monkeypatch.setattr(instance, "printer_id", lambda: AD5X_ID)
    now = time.time()
    print_next.record_start_message(FILE, "111", now=now - 30, chat_id="chan-A", printer_id=AD5X_ID)
    from print_handy.runtime import print_alert_buttons as pab
    real_edit = pab.edit_message

    def edit_then_newer_launch(token, channel, mid, text):
        ok = real_edit(token, channel, mid, text)
        print_next.record_start_message(FILE, "222", now=now, chat_id="chan-B", printer_id=AD5X_ID)
        return ok

    monkeypatch.setattr(pab, "edit_message", edit_then_newer_launch)
    assert mel.announce_start_abandoned(FILE) is True
    assert print_next.peek_start_message_target(FILE)[:2] == ("222", "chan-B")


def test_consume_failure_after_a_landed_edit_keeps_the_retry(monkeypatch, tmp_path):
    """The edit landed but the store write failed: the card is still recorded, so retry."""
    print_next, calls, _outcomes = _real_store(monkeypatch, tmp_path)
    print_next.record_start_message(FILE, "111", now=time.time(), chat_id="chan-A", printer_id=AD5X_ID)
    monkeypatch.setattr(instance, "printer_id", lambda: AD5X_ID)
    real_consume = print_next.consume_start_message
    failures = [OSError("disk full")]

    def flaky(*args, **kwargs):
        if failures:
            raise failures.pop(0)
        return real_consume(*args, **kwargs)

    monkeypatch.setattr(print_next, "consume_start_message", flaky)
    assert mel.announce_start_abandoned(FILE) is False
    assert print_next.peek_start_message_target(FILE)[0] == "111"
    assert [f for f, *_ in print_next.pending_abandoned_cards(AD5X_ID)] == [FILE]          # retry kept, target preserved
    mel.retry_abandoned_cards()
    assert print_next.peek_start_message_target(FILE) == (None, None, None)
    assert print_next.pending_abandoned_cards(AD5X_ID) == []
    assert [(m, c) for m, c, _t in calls] == [("111", "chan-A")] * 2


def test_sibling_printer_poll_never_edits_or_consumes_another_printers_retry(monkeypatch, tmp_path):
    """The AD5X's failed edit stays queued untouched when the U1 polls; the AD5X retries it."""
    print_next, calls, outcomes = _real_store(monkeypatch, tmp_path)
    print_next.record_start_message(FILE, "111", now=time.time(), chat_id="chan-A", printer_id=AD5X_ID)
    monkeypatch.setattr(instance, "printer_id", lambda: AD5X_ID)
    outcomes.append(False)
    assert mel.announce_start_abandoned(FILE) is False
    assert [f for f, *_ in print_next.pending_abandoned_cards(AD5X_ID)] == [FILE]
    n = len(calls)
    monkeypatch.setattr(instance, "printer_id", lambda: U1_ID)    # the sibling polls first
    mel.retry_abandoned_cards()
    assert len(calls) == n                                         # no Discord edit for the sibling
    assert [f for f, *_ in print_next.pending_abandoned_cards(AD5X_ID)] == [FILE]
    assert print_next.peek_start_message_target(FILE, printer_id=AD5X_ID)[0] == "111"
    monkeypatch.setattr(instance, "printer_id", lambda: AD5X_ID)  # the owner polls
    mel.retry_abandoned_cards()
    assert len(calls) == n + 1 and print_next.pending_abandoned_cards(AD5X_ID) == []
    assert print_next.peek_start_message_target(FILE, printer_id=AD5X_ID) == (None, None, None)


def test_consume_start_message_requires_the_same_card(monkeypatch, tmp_path):
    print_next, _calls, _outcomes = _real_store(monkeypatch, tmp_path)
    print_next.record_start_message(FILE, "111", now=500.0, printer_id=AD5X_ID)
    assert print_next.consume_start_message(FILE, "999", 500.0, printer_id=AD5X_ID) is False
    assert print_next.consume_start_message(FILE, "111", 501.0, printer_id=AD5X_ID) is False
    assert print_next.consume_start_message(FILE, "111", 500.0, printer_id=U1_ID) is False
    assert print_next.consume_start_message(FILE, "111", 500.0, printer_id=AD5X_ID) is True
    assert print_next.consume_start_message(FILE, "111", 500.0, printer_id=AD5X_ID) is False


def test_real_abandonment_poll_retries_a_failed_edit_for_the_owning_printer(monkeypatch, tmp_path):
    """Owner-scoped end to end: the U1 listener never touches the AD5X card, the AD5X retries it."""
    print_next, calls, outcomes = _real_store(monkeypatch, tmp_path)
    now = time.time()
    now_claim = now - 120
    print_next.record_start_message(FILE, "111", now=now, chat_id="chan-A", printer_id=AD5X_ID)
    monkeypatch.setattr(instance, "printer_id", lambda: AD5X_ID)
    outcomes.append(False)
    listener = mel.Listener()
    listener.abandoned_watch.observe(FILE, "standby", 0.0, 0.0, now=now - 120, claimed_at=now_claim)
    monkeypatch.setattr(mel, "_claim_scope", lambda: None)
    monkeypatch.setattr(mel, "claimed_start_filenames", lambda now=None: [FILE])
    monkeypatch.setattr(mel, "start_claim_time", lambda filename, now=None: now_claim)
    monkeypatch.setattr(mel, "release_start_claim", lambda filename: None)
    monkeypatch.setattr(mel.Listener, "_release_abandoned_lease", lambda self, filename: None)
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": "standby", "filename": ""},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})
    monkeypatch.setattr(mel.print_summary, "format_event", lambda *a, **k: "Print did not start: x")
    asyncio.run(listener.poll_abandoned_starts())             # edit refused; claim released
    assert len(calls) == 1 and print_next.peek_start_message_target(FILE)[0] == "111"
    asyncio.run(listener.poll_abandoned_starts())             # the next poll retries it
    assert len(calls) == 2 and print_next.peek_start_message_target(FILE)[0] is None
    assert all(mid == "111" and ch == "chan-A" for mid, ch, _t in calls)


def test_refused_abandonment_edit_survives_a_listener_restart(monkeypatch, tmp_path):
    """The retry is flagged in the store, not in memory: nothing but the file carries it over."""
    print_next, calls, outcomes = _real_store(monkeypatch, tmp_path)
    print_next.record_start_message(FILE, "111", now=time.time(), chat_id="chan-A", printer_id=AD5X_ID)
    monkeypatch.setattr(instance, "printer_id", lambda: AD5X_ID)
    outcomes.append(False)
    assert mel.announce_start_abandoned(FILE) is False
    assert not hasattr(mel, "_ABANDONED_CARD_RETRY")                 # no process-local queue
    stored = json.loads((tmp_path / "start_messages.json").read_text())
    assert stored["_by_printer"][AD5X_ID][FILE]["abandoned"] is True
    # A restarted listener has only the file: it still finds the card and its saved target.
    assert [(f, m, c) for f, m, c, _t in print_next.pending_abandoned_cards(AD5X_ID)] == [(FILE, "111", "chan-A")]
    assert print_next.pending_abandoned_cards(U1_ID) == []            # a sibling never sees it
    mel.retry_abandoned_cards()
    assert [(m, c) for m, c, _t in calls] == [("111", "chan-A")] * 2
    assert print_next.peek_start_message_target(FILE, printer_id=AD5X_ID) == (None, None, None)


def test_mark_abandoned_never_flags_a_newer_launchs_card(monkeypatch, tmp_path):
    print_next, _calls, _outcomes = _real_store(monkeypatch, tmp_path)
    print_next.record_start_message(FILE, "111", now=500.0, printer_id=AD5X_ID)
    print_next.record_start_message(FILE, "222", now=600.0, printer_id=AD5X_ID)
    assert print_next.mark_start_message_abandoned(FILE, "111", 500.0, printer_id=AD5X_ID) is False
    assert print_next.pending_abandoned_cards(AD5X_ID, now=601.0) == []


AD5X_ID = "ad5x"
U1_ID = "u1"


def test_deleted_discord_card_is_consumed_not_retried_every_poll(monkeypatch, tmp_path):
    import urllib.error
    import urllib.request
    from print_handy.runtime import print_next

    monkeypatch.setattr(print_next, "START_MESSAGES", tmp_path / "start_messages.json")
    monkeypatch.setattr(instance, "printer_id", lambda: AD5X_ID)
    monkeypatch.setattr(mel, "_bot_token", lambda: "token")
    monkeypatch.setattr(mel, "_objects_line", lambda filename: "")
    monkeypatch.setattr(mel, "log", lambda line: None)
    monkeypatch.setattr(mel, "warn", lambda line: None)

    http_calls = []

    def gone(req, timeout=15):
        http_calls.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", gone)

    # Initial abandonment hitting 404 consumes the deleted card immediately instead of queuing retries.
    print_next.record_start_message(FILE, "111", now=time.time(), chat_id="chan-A", printer_id=AD5X_ID)
    assert mel.announce_start_abandoned(FILE) is False
    assert len(http_calls) == 1
    assert print_next.pending_abandoned_cards(AD5X_ID) == []
    assert print_next.peek_start_message_target(FILE, printer_id=AD5X_ID) == (None, None, None)
    mel.retry_abandoned_cards()
    assert len(http_calls) == 1

    # A previously queued abandoned card hitting 404 on retry is consumed and never retried again.
    now = time.time()
    print_next.record_start_message(FILE, "222", now=now, chat_id="chan-A", printer_id=AD5X_ID)
    assert print_next.mark_start_message_abandoned(FILE, "222", now, printer_id=AD5X_ID) is True
    mel.retry_abandoned_cards(now=now + 1)
    assert len(http_calls) == 2
    assert print_next.pending_abandoned_cards(AD5X_ID, now=now + 100) == []
    assert print_next.peek_start_message_target(FILE, now=now + 100, printer_id=AD5X_ID) == (None, None, None)
    mel.retry_abandoned_cards(now=now + 100)
    assert len(http_calls) == 2


def test_transient_abandoned_card_retries_back_off_and_cap(monkeypatch, tmp_path):
    print_next, calls, outcomes = _real_store(monkeypatch, tmp_path)
    monkeypatch.setattr(instance, "printer_id", lambda: AD5X_ID)
    t0 = time.time()
    print_next.record_start_message(FILE, "111", now=t0, chat_id="chan-A", printer_id=AD5X_ID)
    outcomes.extend([False] * (print_next.ABANDONED_RETRY_MAX + 2))
    assert mel.announce_start_abandoned(FILE) is False
    assert len(calls) == 1

    now = t0 + 1.0
    mel.retry_abandoned_cards(now=now)
    assert len(calls) == 2
    # Before the backoff window expires, idle polls make zero Discord calls.
    mel.retry_abandoned_cards(now=now + 5.0)
    assert len(calls) == 2

    for attempt in range(1, print_next.ABANDONED_RETRY_MAX):
        delay = min(print_next.ABANDONED_RETRY_BASE_S * (2 ** (attempt - 1)),
                    print_next.ABANDONED_RETRY_MAX_BACKOFF_S)
        now += delay + 1.0
        mel.retry_abandoned_cards(now=now)

    assert len(calls) == 1 + print_next.ABANDONED_RETRY_MAX
    assert print_next.pending_abandoned_cards(AD5X_ID, now=now + 100.0) == []
    assert print_next.peek_start_message_target(FILE, printer_id=AD5X_ID, now=now + 100.0) == (None, None, None)
    mel.retry_abandoned_cards(now=now + 100.0)
    assert len(calls) == 1 + print_next.ABANDONED_RETRY_MAX


def _orphan_listener(monkeypatch, *, leased_ago, state="standby", reported="", claims=()):
    listener = mel.Listener()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - leased_ago))
    row = {"phase": "uncertain", "remote": FILE, "leased_at": stamp, "updated_at": stamp}
    released = []
    monkeypatch.setattr(mel, "claimed_start_filenames", lambda now=None: list(claims))
    monkeypatch.setattr(mel.launch_state, "held", lambda printer: row)
    monkeypatch.setattr(mel.print_control, "_call", lambda path: {"result": {"status": {
        "print_stats": {"state": state, "filename": reported},
        "extruder": {"target": 0.0}, "heater_bed": {"target": 0.0}}}})
    monkeypatch.setattr(listener, "_release_abandoned_lease", lambda filename: released.append(filename))
    monkeypatch.setattr(mel, "log", lambda line: None); monkeypatch.setattr(mel, "warn", lambda line: None)
    return listener, released


def _two_polls(listener, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(mel.time, "time", lambda: clock[0])
    asyncio.run(listener.poll_abandoned_starts())
    clock[0] += mel.ABANDONED_START_COLD_S + 1
    asyncio.run(listener.poll_abandoned_starts())


def test_an_uncertain_lease_whose_claim_expired_is_released_on_a_cold_idle_printer(monkeypatch):
    # The AD5X held a Dec 9 lease for 11 days: the claim expired and nothing watched the lease.
    listener, released = _orphan_listener(monkeypatch, leased_ago=11 * 86400)
    _two_polls(listener, monkeypatch)
    assert released == [FILE]


def test_a_young_lease_without_a_claim_is_left_alone(monkeypatch):
    listener, released = _orphan_listener(monkeypatch, leased_ago=60)
    _two_polls(listener, monkeypatch)
    assert released == []


def test_an_orphaned_lease_is_kept_while_the_printer_is_printing(monkeypatch):
    listener, released = _orphan_listener(monkeypatch, leased_ago=11 * 86400, state="printing", reported="other.gcode")
    _two_polls(listener, monkeypatch)
    assert released == []


def test_a_lease_with_a_live_claim_is_left_to_the_claim_watch(monkeypatch):
    listener, released = _orphan_listener(monkeypatch, leased_ago=11 * 86400, claims=[FILE])
    monkeypatch.setattr(mel, "announce_start_abandoned", lambda filename: True)
    monkeypatch.setattr(mel, "release_start_claim", lambda filename: None)
    asyncio.run(listener.poll_abandoned_starts())
    assert released == []
