from datetime import datetime, timezone
import json

from print_handy.runtime import maintenance
def test_checklist_step_persists_in_session_shape():
    session = {"steps": [None] * 4}
    maintenance.checklist_step(session, 2, "problem")
    assert session["steps"] == [None, None, "problem", None]


def test_pending_checklist_roundtrips_for_resume(tmp_path):
    path = tmp_path / "maintenance.json"
    state = maintenance.load(path)
    session = maintenance.begin_session("full", state, path=path)
    maintenance.checklist_step(session, 0, "done")
    maintenance.save_session(session, state, path=path)
    assert maintenance.load(path)["pending"]["steps"][0] == "done"


def test_append_run_persists_profile_and_vault(tmp_path):
    profile = tmp_path / "state.json"
    vault = tmp_path / "vault" / "maintenance.jsonl"
    maintenance.append_run({"kind": "full", "steps": ["done"]}, state_path=profile, vault_path=vault)
    assert maintenance.load(profile)["runs"][0]["kind"] == "full"
    lines = vault.read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["kind"] == "full"


def test_hours_due_thresholds(monkeypatch):
    monkeypatch.setattr(maintenance, "QUICK_HOURS", 25)
    monkeypatch.setattr(maintenance, "FULL_HOURS", 75)
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    runs = [
        {"kind": "full", "hours_total": 0, "at": now.isoformat()},
        {"kind": "quick", "hours_total": 10, "at": now.isoformat()},
    ]
    result = maintenance.due(35, runs, now=now)
    assert result["quick_due"] is True
    assert result["full_due"] is False
    assert result["quick_hours_since"] == 25


def test_reminders_suppressed_when_not_idle():
    assert maintenance.reminder_text({"runs": []}, 100, idle=False) is None


def test_full_clean_due_after_days(monkeypatch):
    monkeypatch.setattr(maintenance, 'FULL_DAYS', 10)
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    old = datetime(2026, 10, 1, tzinfo=timezone.utc).isoformat()
    status = maintenance.due(1, [{"kind": "full", "hours_total": 0, "at": old}], now=now)
    assert status["full_due"] is True


def test_stored_full_clean_status_without_history():
    now = datetime(2026, 10, 12, tzinfo=timezone.utc)
    old = datetime(2026, 10, 10, tzinfo=timezone.utc).isoformat()
    text = maintenance.status_text(
        12.0,
        [{"kind": "full", "hours_total": 12.0, "at": old}],
        now=now,
    )
    assert text == "Maintenance: last full clean 2 days / 0.0 h ago."


def test_listener_history_totals_are_hours_not_seconds(monkeypatch):
    # Moonraker's /server/history/totals reports total_time/print_time in
    # SECONDS; maintenance records and thresholds are in HOURS, so the
    # listener's totals must be converted before reminder_text sees them.
    from print_handy.runtime import moonraker_event_listener as mel

    monkeypatch.setattr(mel.print_control, "_call",
                        lambda path: {"result": {"total_time": 7200.0, "print_time": 7000.0}})
    assert mel._maintenance_history_totals() == 2.0
    monkeypatch.setattr(mel.print_control, "_call",
                        lambda path: {"result": {"print_time": 1800.0}})
    assert mel._maintenance_history_totals() == 0.5
    # A run recorded at 2.0 total hours with 0.5 h printed since must not
    # read as thousands of hours and retrigger the reminder at once. The run
    # is dated now: a fixed date became due by the day limit (FULL_DAYS) on
    # 2026-11-11 and failed every CI run from then on (#1206).
    state = {"runs": [{"kind": "full", "hours_total": 2.0,
                       "at": datetime.now(timezone.utc).isoformat()}]}
    assert maintenance.reminder_text(state, mel._maintenance_history_totals(), idle=True) is None


def test_listener_reminder_reads_and_writes_its_own_printers_record(monkeypatch):
    # Each listener posts maintenance reminders for its own printer. Before,
    # maintenance_reminder_tick called load()/save() with no printer, so a
    # second printer's listener read and wrote the default printer's record.
    import asyncio
    from print_handy import listeners
    from print_handy.runtime import moonraker_event_listener as mel

    calls = []
    monkeypatch.setattr(listeners, "instance_printer_id", lambda: "snapmaker-u1")
    monkeypatch.setattr(mel.print_control, "status", lambda: {"state": "standby"})
    monkeypatch.setattr(mel, "_maintenance_history_totals", lambda: 500.0)
    monkeypatch.setattr(mel, "post", lambda message: True)
    monkeypatch.setattr(maintenance, "load", lambda *a, **k: calls.append(("load", k)) or {"runs": []})
    monkeypatch.setattr(maintenance, "save", lambda state, *a, **k: calls.append(("save", k)))
    monkeypatch.setattr(maintenance, "reminder_text", lambda state, hours, idle: "Maintenance due (500 h)")
    asyncio.run(mel.maintenance_reminder_tick(None))
    assert calls == [("load", {"printer_id": "snapmaker-u1"}), ("save", {"printer_id": "snapmaker-u1"})]


def test_listener_reminder_without_a_roster_id_keeps_the_default_record(monkeypatch):
    import asyncio
    from print_handy import listeners
    from print_handy.runtime import moonraker_event_listener as mel

    calls = []
    monkeypatch.setattr(listeners, "instance_printer_id", lambda: None)
    monkeypatch.setattr(mel.print_control, "status", lambda: {"state": "standby"})
    monkeypatch.setattr(mel, "_maintenance_history_totals", lambda: 1.0)
    monkeypatch.setattr(maintenance, "load", lambda *a, **k: calls.append(k) or {"runs": []})
    monkeypatch.setattr(maintenance, "reminder_text", lambda state, hours, idle: None)
    asyncio.run(mel.maintenance_reminder_tick(None))
    assert calls == [{}]


def test_start_post_maintenance_line_reads_the_printing_printers_record(monkeypatch):
    from print_handy.launch import print_now

    seen = []

    class Maintenance:
        @staticmethod
        def load(**kwargs):
            seen.append(kwargs)
            return {"runs": []}

    class Control:
        @staticmethod
        def _call(path):
            return {"print_hours": 1.0}

    monkeypatch.setattr(print_now._external, "load",
                        lambda name: Maintenance if name == "maintenance" else Control)
    print_now._maintenance_detail_line("snapmaker-u1")
    print_now._maintenance_detail_line()
    assert seen == [{"printer_id": "snapmaker-u1"}, {}]


def test_a_printer_with_no_maintenance_record_is_not_overdue_at_once(monkeypatch):
    # A new or never-logged printer has an empty record. It used to read as
    # overdue on the first idle tick ("full clean (0.0 print hours since last
    # full clean)") because a missing clean counted as past the day limit.
    monkeypatch.setattr(maintenance, "FULL_HOURS", 75)
    monkeypatch.setattr(maintenance, "QUICK_HOURS", 25)
    assert maintenance.reminder_text({"runs": []}, 0.0, idle=True) is None
    assert maintenance.reminder_text({"runs": []}, 10.0, idle=True) is None


def test_no_record_is_still_due_by_print_hours_and_says_so(monkeypatch):
    monkeypatch.setattr(maintenance, "FULL_HOURS", 75)
    monkeypatch.setattr(maintenance, "QUICK_HOURS", 25)
    text = maintenance.reminder_text({"runs": []}, 80.0, idle=True)
    assert text == "Maintenance due: full clean (80.0 print hours, no full clean recorded yet)."
    text = maintenance.reminder_text({"runs": []}, 30.0, idle=True)
    assert text == "Maintenance due: quick check (30.0 print hours, no quick check recorded yet)."
