"""A Moonraker without the Spoolman component does not refuse a launch.

Found Dec 17 2026 while tracing a Discord U1 attempt: the Snapmaker U1's stock Moonraker
loads no ``spoolman`` component, so ``GET /server/spoolman/spool_id`` is a 404. The launch's
active-spool sync treated any read failure as "Moonraker active spool read failed; nothing
uploaded or started", so every single-toolhead U1 print would be refused after slicing, and
the multi-slot clear refused multi-color ones the same way.

A 404 there means "no pointer to move", not "Moonraker is down": the hardware record still
moves to the slot's spool, and the result carries no live spool id so the launch records the
spool to charge at the end (#1570). Any other read failure still refuses. Faked transport;
no printer is contacted.
"""
import urllib.error
from unittest import mock

import pytest

from print_handy.core import model_job
from print_handy.jobs import common as jobs_common
from print_handy.launch import print_now as launch_print_now
from tests.bound_names import patch_bound
from tests.pipeline.test_spoolman_best_effort import _sync_state

U1 = "http://u1.invalid:7125"
NOT_FOUND = urllib.error.HTTPError(U1 + "/server/spoolman/spool_id", 404, "Not Found", {}, None)


def _no_spoolman_transport(*, error=NOT_FOUND):
    calls = []

    def reply(st, path, data=None, **kwargs):
        calls.append((path, data))
        raise error

    return reply, calls


def test_single_slot_sync_records_the_spool_without_a_pointer(monkeypatch, capsys):
    st = _sync_state()
    reply, calls = _no_spoolman_transport()
    saved = {}
    spool = {"archived": False, "filament": {"material": st["filament_slots"]["2"]["material"]}}
    with patch_bound(jobs_common, "_mr", side_effect=reply), \
         mock.patch.object(model_job.spoolman_client, "get_spool", return_value=spool), \
         mock.patch.object(model_job.printer_state, "load", return_value=_sync_state()), \
         mock.patch.object(model_job.printer_state, "save",
                           side_effect=lambda fresh, printer_id=None: saved.update(fresh)):
        result = launch_print_now._sync_active_spool(st, 2)  # must not raise
    sid = st["filament_slots"]["2"]["spoolman_id"]
    assert result["spool_id"] is None  # nothing on the printer charges: charge at the end
    assert result["recorded_spool_id"] == sid
    assert result["moonraker_unlinked"] is True
    assert saved["spool"]["spoolman_id"] == sid
    assert st["spool"]["spoolman_id"] == sid
    assert all(data is None for _path, data in calls)  # one read, no pointer write
    assert "no Spoolman component" in capsys.readouterr().out


def test_single_slot_sync_still_refuses_a_real_moonraker_failure():
    st = _sync_state()
    reply, _calls = _no_spoolman_transport(error=urllib.error.URLError(OSError(111, "refused")))
    with patch_bound(jobs_common, "_mr", side_effect=reply):
        with pytest.raises(RuntimeError, match="active spool read failed"):
            launch_print_now._sync_active_spool(st, 2)


@pytest.mark.parametrize("code", [500, 502])
def test_single_slot_sync_still_refuses_other_http_errors(code):
    st = _sync_state()
    error = urllib.error.HTTPError(U1, code, "boom", {}, None)
    reply, _calls = _no_spoolman_transport(error=error)
    with patch_bound(jobs_common, "_mr", side_effect=reply):
        with pytest.raises(RuntimeError, match="active spool read failed"):
            launch_print_now._sync_active_spool(st, 2)


def test_multi_slot_clear_has_nothing_to_clear_without_spoolman():
    reply, calls = _no_spoolman_transport()
    with patch_bound(jobs_common, "_mr", side_effect=reply):
        result = launch_print_now._clear_active_spool(_sync_state())  # must not raise
    assert result == {"spool_id": None, "previous": None, "changed": False, "moonraker_unlinked": True}
    assert all(data is None for _path, data in calls)
