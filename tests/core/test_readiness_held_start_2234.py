"""Readiness names a sent-but-unconfirmed start that holds a printer (#2234 release hold).

On 2026-12-20 an AD5X refused every start for 11 days: a launch lease from 2026-12-09 was left
``uncertain`` after its start claim expired, and nothing on any surface said so. Readiness now
reads the launch database (read-only) and reports the held start with the command that settles it.

Everything runs on temporary files and a roster loaded from a temp config. No printer, Moonraker
or production service is contacted. These are simulated results, not physical observations.
"""
import json
import sqlite3
import time

import pytest

from print_handy import settings
from print_handy.bot import guided
from print_handy.core import launch_state, printer_state, readiness_levels as rl
from print_handy.webui import printers_page

AD5X = "flashforge-ad5x"
U1 = "snapmaker-u1"
FILE = "Mini-Bag-Clip_plate_1_0a1b2c3d.gcode.3mf"
RECONCILE = "python3 -m print_handy.core.model_job reconcile-launch --printer flashforge-ad5x"
COMPLETE = {"nozzle": {"diameter_mm": 0.4, "type": "hardened_steel"}, "bed_mm": [220, 220],
            "max_print_height_mm": 220, "moonraker_url": "http://ad5x.test:7125",
            "axis_limits_mm": {"x": [-110, 110], "y": [-110, 110], "z": [0, 220]},
            "filament_slots": {"1": {"spoolman_id": 11, "name": "White PLA", "material": "PLA",
                                     "hex": "FFFFFF"}}}


@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    return tmp_path / "state"


@pytest.fixture(autouse=True)
def roster(tmp_path, monkeypatch):
    config = tmp_path / "roster.yaml"
    config.write_text("printers:\n"
                      f"  - id: {AD5X}\n    model: flashforge.ad5x\n"
                      f"  - id: {U1}\n    model: snapmaker.u1\n    moonraker_url: http://u1.test:7125\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))


def _record(printer_id=AD5X):
    path = printer_state.state_path(printer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(COMPLETE))


def _hold(printer_id=AD5X, *, age_s, phase="uncertain", remote=FILE):
    """A lease in ``phase`` whose row was last written ``age_s`` seconds ago."""
    lease = launch_state.acquire(printer_id, job_json="/archive/a/JOB.json", gcode_sha256="a" * 64,
                                 remote=remote)
    if phase in ("submitting", "uncertain"):
        lease.submitting()
    if phase == "uncertain":
        lease.uncertain("submitted, awaiting confirmation")
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - age_s))
    with launch_state.transaction(printer_id) as con:
        con.execute("UPDATE leases SET leased_at=?, updated_at=? WHERE printer=?",
                    (stamp, stamp, printer_id))
    return stamp


def _level(rep, key="live_start"):
    return next(level for level in rep["levels"] if level["key"] == key)


def _ttl():
    return float(settings.current()["listener"]["start_claim_ttl_s"])


# ------------------------------------------------------------------ the level


def test_a_start_held_past_its_claim_is_reported_with_the_command_that_settles_it():
    _record()
    stamp = _hold(age_s=11 * 86400)
    rep = rl.report(AD5X)
    level = _level(rep)
    assert level["status"] == rl.MISSING
    assert FILE in level["detail"] and stamp in level["detail"] and "11 days ago" in level["detail"]
    assert "every new start is refused" in level["detail"]
    assert f"`{RECONCILE} --started`" in level["recovery"]
    assert f"`{RECONCILE} --not-started`" in level["recovery"]
    assert level["recovery"].startswith("check the printer")
    assert rep["held_start"] == {"file": FILE, "phase": "uncertain", "since": stamp,
                                 "age_s": pytest.approx(11 * 86400, abs=5), "stale": True}
    # Slicing is a different question: the record is complete, so it still reads as able to slice.
    assert rep["slice_ready"] is True and _level(rep, "slice")["status"] == rl.OK


def test_the_staleness_line_is_the_listeners_claim_window():
    _record()
    _hold(age_s=_ttl() + 5)
    assert _level(rl.report(AD5X))["status"] == rl.MISSING


def test_a_fresh_held_start_is_reported_as_waiting_not_as_a_fault():
    _record()
    _hold(age_s=90)
    rep = rl.report(AD5X)
    level = _level(rep)
    assert level["status"] == rl.UNKNOWN and level["recovery"] is None
    assert FILE in level["detail"] and "waiting for the printer to confirm" in level["detail"]
    assert rep["held_start"]["stale"] is False


def test_a_submitting_row_past_the_window_is_reported_too():
    _record()
    _hold(age_s=_ttl() + 60, phase="submitting")
    rep = rl.report(AD5X)
    assert _level(rep)["status"] == rl.MISSING and rep["held_start"]["phase"] == "submitting"


def test_a_launch_still_deciding_is_not_reported():
    # A ``leased`` row is checks and upload: nothing was sent, and launch_state expires it itself.
    _record()
    _hold(age_s=_ttl() + 60, phase="leased")
    rep = rl.report(AD5X)
    assert rep["held_start"] is None
    assert _level(rep)["status"] == rl.UNKNOWN and "not checked here" in _level(rep)["detail"]


def test_no_launch_database_reads_as_not_checked():
    _record()
    rep = rl.report(AD5X)
    assert rep["held_start"] is None and _level(rep)["status"] == rl.UNKNOWN
    assert _level(rep)["detail"] == "not checked here; the start gates decide when a print is launched"


def test_one_printers_held_start_is_not_another_printers():
    _record(AD5X)
    _record(U1)
    _hold(AD5X, age_s=3 * 86400)
    assert _level(rl.report(AD5X))["status"] == rl.MISSING
    assert rl.report(U1)["held_start"] is None and _level(rl.report(U1))["status"] == rl.UNKNOWN


def test_an_unreadable_stamp_is_treated_as_stale():
    _record()
    _hold(age_s=10)
    with launch_state.transaction(AD5X) as con:
        con.execute("UPDATE leases SET leased_at='not a time', updated_at=NULL WHERE printer=?", (AD5X,))
    rep = rl.report(AD5X)
    assert rep["held_start"]["stale"] is True and rep["held_start"]["age_s"] is None
    assert _level(rep)["status"] == rl.MISSING and "not a time" in _level(rep)["detail"]


def test_an_unregistered_printer_carries_no_held_start():
    assert rl.report("nope")["held_start"] is None


# ------------------------------------------------------------------ read-only


def test_reading_readiness_leaves_the_launch_database_untouched(tmp_path):
    _record()
    _hold(age_s=3 * 86400)
    db = launch_state.db_path(AD5X)
    before = db.read_bytes()
    listing = sorted(p.name for p in tmp_path.rglob("*"))
    rl.for_roster()
    rl.reply("")
    assert db.read_bytes() == before
    assert sorted(p.name for p in tmp_path.rglob("*")) == listing
    assert launch_state.pending(AD5X)[0]["phase"] == "uncertain"


def test_reading_readiness_creates_no_launch_database(tmp_path):
    _record()
    rl.for_roster()
    assert not launch_state.db_path(AD5X).exists()


def test_peek_does_not_wait_for_a_launch_that_holds_the_write_lock():
    _hold(age_s=3 * 86400)
    writer = sqlite3.connect(launch_state.db_path(AD5X), timeout=1, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        row = launch_state.peek(AD5X)
        assert time.monotonic() - started < 2
        assert row["phase"] == "uncertain" and row["remote"] == FILE
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_peek_answers_none_for_a_database_with_no_lease_table(tmp_path):
    sqlite3.connect(launch_state.db_path(AD5X)).close()
    launch_state.db_path(AD5X).write_bytes(b"")
    assert launch_state.peek(AD5X) is None
    assert rl.report(AD5X)["held_start"] is None


def test_peek_answers_none_for_a_file_that_is_not_a_database():
    launch_state.db_path(AD5X).write_bytes(b"this is not sqlite" * 64)
    assert launch_state.peek(AD5X) is None
    assert _level(rl.report(AD5X))["status"] == rl.UNKNOWN


def test_lease_age_reads_the_newest_stamp_and_refuses_a_bad_one():
    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now - 100))
    older = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now - 5000))
    assert launch_state.lease_age_s({"leased_at": older, "updated_at": stamp}, now) == pytest.approx(100, abs=2)
    assert launch_state.lease_age_s({"leased_at": older, "updated_at": None}, now) == pytest.approx(5000, abs=2)
    assert launch_state.lease_age_s({"leased_at": "junk", "updated_at": None}, now) is None
    assert launch_state.lease_age_s({}, now) is None


# ------------------------------------------------------------------ chat, terminal, Web UI


def test_chat_readiness_names_the_held_start_and_both_commands(tmp_path):
    _record()
    _hold(age_s=11 * 86400)
    reply = guided.handle_text("k", "/print-handy readiness flashforge-ad5x",
                               store=guided.SetupStore(tmp_path / "g.json"), report=lambda: "REPORT")
    assert "✗ Live start ready: a start of " + FILE in reply
    assert f"`{RECONCILE} --started`" in reply and f"`{RECONCILE} --not-started`" in reply


def test_terminal_readiness_prints_the_held_start_and_keeps_its_exit_code(capsys):
    # The exit code answers "can every printer shown slice", which a held start does not change.
    _record()
    _hold(age_s=11 * 86400)
    assert rl.main(["--printer", AD5X]) == 0
    out = capsys.readouterr().out
    assert "✗ Live start ready" in out and f"{RECONCILE} --not-started" in out


def _page(rep):
    roster = [{"id": rep["printer_id"], "name": rep["name"], "model": rep["model"]}]
    return printers_page.render(roster, form_token="tok", readiness_by_id={rep["printer_id"]: rep})


def test_the_printers_page_opens_the_block_and_says_so_on_its_closed_line():
    _record()
    _hold(age_s=11 * 86400)
    page = _page(rl.report(AD5X))
    assert "Readiness: can slice, and a held start is blocking new prints" in page
    assert f'id="readiness-{AD5X}" data-component="disclosure" open' in page
    assert "Needs attention" in page and FILE in page
    assert f"{RECONCILE} --not-started" in page


def test_the_printers_page_stays_collapsed_for_a_start_still_inside_its_window():
    _record()
    _hold(age_s=90)
    page = _page(rl.report(AD5X))
    assert "Readiness: can slice" in page and "blocking new prints" not in page
    assert f'id="readiness-{AD5X}" data-component="disclosure" open' not in page


def test_the_held_start_file_name_is_escaped_on_the_page():
    _record()
    _hold(age_s=11 * 86400, remote='<img src=x onerror="1">.gcode')
    page = _page(rl.report(AD5X))
    assert "<img src=x" not in page and "&lt;img src=x" in page


def test_a_report_without_the_held_start_key_still_renders():
    # Older callers and saved reports carry no ``held_start``; the page must not need it.
    _record()
    rep = rl.report(AD5X)
    rep.pop("held_start")
    assert "Readiness: can slice" in printers_page.render_readiness(rep)
