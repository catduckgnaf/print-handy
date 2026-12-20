"""A cancel of a print the printer had paused reads as a cancel, not a printer error.

Seen live: a filament jam paused a Klipper print, the operator cancelled it
from another client, and the cancel post led with "Stopped by a printer
error." The fault paused the print; the cancel ended it.
"""
import asyncio
from unittest import mock

from print_handy.runtime import klipper_report as kr
from print_handy.runtime import moonraker_event_listener as mel

NOW = 1792070000.0
JAM = "Filament jam detected (IFS)"
CANCELLED = {"webhooks": {"state": "ready"},
             "print_stats": {"state": "cancelled", "print_duration": 1200, "total_duration": 1500,
                             "filament_used": 800.0}}
JOB = {"filename": "f.gcode", "status": "cancelled", "start_time": NOW - 1500}
STORE = [{"message": "!! " + JAM, "time": NOW - 300}]


def test_cancel_after_printer_pause_leads_with_cancelled_and_names_the_pause():
    out = kr.build("f.gcode", CANCELLED, STORE, "", by_bot=False, now=NOW, job=JOB, paused_first=True)
    assert out.startswith("**Print cancelled from the printer screen or another client.")
    assert "Stopped by a printer error" not in out
    assert "**Paused earlier by the printer:** " + JAM in out
    assert "**Stop reason:** " + JAM not in out


def test_console_error_without_a_pause_still_reads_as_printer_error():
    out = kr.build("f.gcode", CANCELLED, STORE, "", by_bot=False, now=NOW, job=JOB)
    assert out.startswith("**Stopped by a printer error.")
    assert "Paused earlier" not in out


def test_post_cancel_report_passes_the_pause_to_the_report():
    with mock.patch.object(kr, "report", return_value="**Print cancelled from x.** report") as report, \
            mock.patch.object(kr, "cancelled_by_bot", return_value=False), \
            mock.patch.object(mel, "post", return_value=True):
        mel.post_cancel_report("f.gcode", reason="", operator_cancel=True, paused_first=True)
    report.assert_called_once_with("f.gcode", "", paused_first=True)


def test_listener_cancel_from_paused_reports_paused_first():
    lis = mel.Listener()
    lis.state, lis.filename = "paused", "a.gcode"
    with mock.patch.object(mel, "post"), mock.patch.object(mel, "run_announcer"), \
            mock.patch.object(mel, "capture_stop", return_value=""), \
            mock.patch.object(mel, "maintenance_cancel_reminder", new=lambda: asyncio.sleep(0)), \
            mock.patch.object(mel, "post_cancel_report") as report, \
            mock.patch.object(lis, "start_screen_cancel_reboot"), \
            mock.patch.object(lis, "after_print", new=lambda state: asyncio.sleep(0)):
        async def exercise():
            await lis.on_status({"state": "cancelled"}, "event")
            await asyncio.gather(*list(lis.background_tasks))
        asyncio.run(exercise())
    report.assert_called_once_with("a.gcode", mock.ANY, operator_cancel=True, identity=mock.ANY,
                                   paused_first=True)
