"""U1 start records and Moonraker print-hour totals.

A per-slot printer (the Snapmaker U1) keeps no printer-wide ``temps_c``, so
``printer_state.summary`` raised KeyError and every U1 start lost its start
record. Separately, every reader of ``/server/history/totals`` looked one
level above Moonraker's ``job_totals``: the start post's maintenance line
asked for a path named "status" instead, maintenance logging raised, and the
reminder loop read 0 hours.
"""
import types

import pytest

from print_handy.core import printer_state
from print_handy.launch import print_now
from print_handy.runtime import print_control


U1_STATE = {
    "printer": "Snapmaker U1",
    "nozzle": {"diameter_mm": 0.4, "type": "hardened_steel"},
    "spool": {"spoolman_id": 26, "name": "Black PLA", "material": "PLA"},
    "filament_slots": [],
    "moonraker_url": "http://u1",
}


def _screen(monkeypatch, native):
    monkeypatch.setattr(printer_state.printers, "current",
                        lambda *a, **k: types.SimpleNamespace(has_native_screen=native))


@pytest.mark.parametrize("native", [False, True])
def test_summary_of_a_printer_without_temps_c_does_not_raise(monkeypatch, native):
    _screen(monkeypatch, native)
    text = printer_state.summary(dict(U1_STATE))
    assert "Spoolman #26 Black PLA (PLA)" in text
    # The temperature part only: the native-screen layout also prints the
    # record's z offsets, which this U1 record does not carry.
    expected = "PLA, temperatures resolved per slice" if not native else "(PLA), temperatures per slice"
    assert text.endswith(expected)


def test_summary_with_temps_c_is_unchanged(monkeypatch):
    _screen(monkeypatch, False)
    st = {**U1_STATE, "temps_c": {"nozzle": 210, "bed": 60},
          "temperature_resolution": {"source": "spool"}}
    assert printer_state.summary(st).endswith("PLA nozzle 210°C, bed 60°C (spool)")
    _screen(monkeypatch, True)
    assert printer_state.summary(st).endswith("Black PLA (PLA), 210/60 C")


def test_summary_with_one_missing_target_names_it_unknown(monkeypatch):
    _screen(monkeypatch, False)
    st = {**U1_STATE, "temps_c": {"nozzle": 220}}
    assert "nozzle 220°C, bed unknown" in printer_state.summary(st)


MOONRAKER_TOTALS = {"result": {"job_totals": {
    "total_jobs": 185.0, "total_time": 9000.0, "total_print_time": 7200.0,
    "total_filament_used": 1.0, "longest_job": 1.0, "longest_print": 1.0},
    "auxiliary_totals": []}}


def test_print_hours_reads_moonrakers_job_totals(monkeypatch):
    paths = []
    monkeypatch.setattr(print_control, "_call", lambda path, **k: paths.append(path) or MOONRAKER_TOTALS)
    assert print_control.print_hours() == 2.0
    assert paths == ["/server/history/totals"]


def test_print_hours_asks_the_named_printer(monkeypatch):
    seen = []
    monkeypatch.setattr(print_control, "_send",
                        lambda path, printer_id=None, **k: seen.append((path, printer_id)) or MOONRAKER_TOTALS)
    assert print_control.print_hours("snapmaker-u1") == 2.0
    assert seen == [("/server/history/totals", "snapmaker-u1")]


def test_print_hours_without_any_total_raises_instead_of_reading_zero(monkeypatch):
    monkeypatch.setattr(print_control, "_call", lambda path, **k: {"result": {"job_totals": {}}})
    with pytest.raises(RuntimeError):
        print_control.print_hours()


def test_maintenance_hours_helpers_read_the_real_payload(monkeypatch):
    from print_handy.bot.handlers import common
    from print_handy.runtime import moonraker_event_listener as mel

    monkeypatch.setattr(print_control, "_call", lambda path, **k: MOONRAKER_TOTALS)
    monkeypatch.setattr(print_control, "_send", lambda path, printer_id=None, **k: MOONRAKER_TOTALS)
    assert common._maintenance_hours_now() == 2.0
    assert common._maintenance_hours_now("snapmaker-u1") == 2.0
    assert mel._maintenance_history_totals() == 2.0


def test_start_post_maintenance_line_uses_the_printing_printers_hours(monkeypatch):
    asked = []

    class Maintenance:
        @staticmethod
        def load(**kwargs):
            return {"runs": [{"kind": "full", "hours_total": 0.5,
                              "at": "2026-12-19T00:00:00+00:00"}]}

    class Control:
        @staticmethod
        def print_hours(printer_id=None):
            asked.append(printer_id)
            return 2.0

        @staticmethod
        def _call(path, *a, **k):
            raise AssertionError(f"bare Moonraker call to {path!r}")

    monkeypatch.setattr(print_now._external, "load",
                        lambda name: Maintenance if name == "maintenance" else Control)
    line = print_now._maintenance_detail_line("snapmaker-u1")
    assert asked == ["snapmaker-u1"]
    assert "1.5 h ago" in line
    assert "unavailable" not in line
