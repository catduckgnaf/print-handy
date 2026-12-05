"""Pause alert identity must be checked on the command service's preflight."""
from unittest.mock import Mock, patch

import pytest

from print_handy import printer_control
from print_handy.runtime import family_control, print_alert_buttons as alerts


@pytest.mark.parametrize("action", ["resume", "cancel"])
@pytest.mark.parametrize("family", [False, True])
@pytest.mark.parametrize("replacement", [False, True])
def test_pause_alert_command_preflight(action, family, replacement):
    old = {"klippy": "ready", "state": "paused", "filename": "same.gcode",
           "identity": "old", "print_duration": 100}
    before = {**old, "identity": "new"} if replacement else old
    after = {**old, "state": "printing" if action == "resume" else "complete"}
    alert = {"kind": "paused", "filename": "same.gcode", "identity": "old",
             "print_duration": 100}
    control = printer_control.PrinterControl()
    sender = Mock(return_value=True)
    if family:
        alert["connection"] = "octoprint"
        adapter = Mock()
        adapter.control = sender
        service = family_control.FamilyControl.__new__(family_control.FamilyControl)
        service.adapter, service.connection = adapter, "octoprint"
        service._status_fn = Mock(side_effect=[old, before, after])
        service._sleep = lambda _: None
        control._family["control"] = service
        patches = [patch.object(printer_control, "for_printer", return_value=control)]
    else:
        patches = [patch.object(printer_control, "for_printer", return_value=control),
                   patch("print_handy.runtime.print_control.status", side_effect=[old, before, after]),
                   patch("print_handy.runtime.print_stop.status", side_effect=[before, after]),
                   patch("print_handy.runtime.print_stop._lan_adapter", return_value=None),
                   patch("print_handy.runtime.print_stop._family", return_value=(None, None)),
                   patch("print_handy.runtime.print_control.head_filament_loaded", return_value=True),
                   patch("print_handy.runtime.print_control._send", sender),
                   patch("print_handy.runtime.print_stop._send", sender),
                   patch.object(control, "clear_pause_reason"),
                   patch("print_handy.runtime.print_stop.moonraker_heater_targets", return_value={})]
    from contextlib import ExitStack
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        result = alerts.handle_click(action, alert)
    if replacement:
        sender.assert_not_called()
        assert "earlier print" in result and "Nothing sent" in result
    else:
        sender.assert_called_once()
