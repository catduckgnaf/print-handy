"""The end-of-print charge goes to the slot or toolhead the job prints with, not the active spool (#2282).

A printer whose Moonraker has no Spoolman link is charged by Print Handy when the print ends
(#1570). The launch took the spool from the printer's active spool record, so a Snapmaker U1 job
on toolhead 2 was charged to toolhead 1's spool.

Each test drives a real launch (print_now, or print_mapped_native for a file with a slot map), then
the real record_start and the listener's end transition against a fake Spoolman. Nothing contacts a
printer.
"""
import json
import time
from unittest import mock
from urllib.error import HTTPError

import pytest

from print_handy import printers, settings
from print_handy.core import model_job, spoolman_client
from print_handy.jobs import common as jobs_common
from print_handy.jobs import store as jobs_store
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import moonraker_discord_announcements as announcements
from print_handy.runtime import print_records

from tests.bound_names import patch_bound
from tests.runtime.test_spool_usage_runaway_1374 import FILE, _drive

from .test_launch_state import make_job, mapped, printer  # noqa: F401  (fixtures)
from .test_start_path import MoonrakerScript, moonraker_status

U1, AD5X, KLIPPER = "snapmaker.u1", "flashforge.ad5x", "klipper.generic"
FIRST, SECOND = 11, 22  # the spools recorded in positions 1 and 2
# Bound before any fixture replaces them.
REAL_SYNC = launch_print_now._sync_active_spool
REAL_RECORD_START = launch_print_now.record_start


class Spools:
    """A Spoolman that answers for every spool and keeps Print Handy's own charges."""

    def __init__(self):
        self.charges = []

    def __call__(self, method, path, body=None, **kw):
        if method == "GET":
            return {"id": int(path.rsplit("/", 1)[1]), "used_weight": 5.0, "initial_weight": 1000.0,
                    "remaining_weight": 995.0, "archived": False,
                    "filament": {"name": "Any", "material": "PLA"}}
        if method == "PUT" and path.endswith("/use"):
            self.charges.append((int(path.split("/")[-2]), body["use_weight"]))
        return {}


def _state(active, slots):
    record = {"spoolman_id": active, "name": "Any", "material": "PLA", "diameter_mm": 1.75, "density": 1.24}
    return {"printer": "Test printer", "moonraker_url": "http://printer.invalid",
            "temps_c": {"nozzle": 220, "bed": 60}, "nozzle": {"diameter_mm": 0.4, "type": "brass"},
            "spool": record if active is not None else {},
            "filament_slots": {str(n): {"spoolman_id": sid, "material": "PLA", "hex": "#000000"}
                               for n, sid in slots.items()}}


def _model(monkeypatch, tmp_path, model):
    config = tmp_path / "one-printer.yaml"
    config.write_text(f"printers:\n  - id: bench\n    model: {model}\n    moonraker_url: http://printer.invalid\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))
    assert printers.current().key == model


def _write(jp, g, body, grams, **job_fields):
    g.write_text("; filament used [mm] = 216.00\n"
                 f"; filament_type = {';'.join('PLA' for _ in grams)}\n"
                 f"; filament used [g] = {', '.join(str(n) for n in grams)}\n"
                 f"; total filament used [g] = {sum(grams)}\n" + g.read_text() + body)
    if job_fields:
        jp.write_text(json.dumps({**json.loads(jp.read_text()), **job_fields}))


def _launch(printer, state, body, grams, **job_fields):  # noqa: F811
    """print_now on a printer whose Moonraker has no Spoolman component."""
    script = MoonrakerScript(printer, after=lambda r: moonraker_status(filename=r, state="printing"))

    def mr(st, path, data=None, timeout=30):
        if path == "/server/spoolman/spool_id":
            raise HTTPError("http://printer.invalid" + path, 404, "Not Found", None, None)
        if path == "/server/config":
            return {"result": {"config": {}}}
        return script.mr(st, path, data=data, timeout=timeout)
    printer.mr.side_effect = mr
    jp, g = make_job(printer.root, "a")
    _write(jp, g, body, grams, **job_fields)
    with mock.patch.object(model_job.printer_state, "load", return_value=state):
        assert launch_print_now.print_now(jp)["started"] is True
    assert script.posts == 1
    return jp, g


def _finish(monkeypatch, tmp_path, jp, g, state, spools):
    """record_start and the end of the print; returns the charges Print Handy made."""
    monkeypatch.setattr(print_records, "PRINTS_DIR", tmp_path / "Prints")
    started = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))
    with patch_bound(jobs_store, "_job_for_gcode", return_value=json.loads(jp.read_text())), \
         mock.patch.object(model_job.printer_state, "load", return_value=state), \
         patch_bound(jobs_store, "CONTEXT", tmp_path / "print_handy_context.json"):
        REAL_RECORD_START(str(g), FILE, started_at=stamp, print_number=113)
    _drive(monkeypatch, tmp_path, [], "complete", filament_used=216.0, fake=spools, active=None,
           history_start=started + 30)
    return spools.charges


@pytest.fixture
def spools(monkeypatch):
    fake = Spools()
    monkeypatch.setattr(spoolman_client, "request", fake)
    return fake


def _run(printer, monkeypatch, tmp_path, spools, model, state, body, grams, **job_fields):  # noqa: F811
    _model(monkeypatch, tmp_path, model)
    jp, g = _launch(printer, state, body, grams, **job_fields)
    return jp, g, _finish(monkeypatch, tmp_path, jp, g, state, spools)


def test_a_u1_job_on_toolhead_2_charges_toolhead_2s_spool(printer, monkeypatch, tmp_path, spools):  # noqa: F811
    state = _state(FIRST, {1: FIRST, 2: SECOND})
    *_, charges = _run(printer, monkeypatch, tmp_path, spools, U1, state, "T1\nG1 X1 E1\n", [0.0, 0.65])
    assert charges == [(SECOND, 0.65)]


def test_a_u1_job_needs_no_active_spool_to_be_charged(printer, monkeypatch, tmp_path, spools):  # noqa: F811
    state = _state(None, {1: FIRST, 2: SECOND})
    *_, charges = _run(printer, monkeypatch, tmp_path, spools, U1, state, "T1\nG1 X1 E1\n", [0.0, 0.65])
    assert charges == [(SECOND, 0.65)]


def test_a_u1_job_on_a_toolhead_with_no_spool_charges_none_and_says_so(printer, monkeypatch, tmp_path,  # noqa: F811
                                                                      spools, capsys):
    state = _state(FIRST, {1: FIRST})
    *_, charges = _run(printer, monkeypatch, tmp_path, spools, U1, state, "T1\nG1 X1 E1\n", [0.0, 0.65])
    assert charges == []
    out = capsys.readouterr().out
    assert "Print Handy will not charge this print" in out and "SPOOL CHARGE AT END" not in out


def test_a_u1_job_on_two_toolheads_charges_each_its_own_grams(printer, monkeypatch, tmp_path, spools):  # noqa: F811
    state = _state(FIRST, {1: FIRST, 2: SECOND})
    *_, charges = _run(printer, monkeypatch, tmp_path, spools, U1, state,
                       "T0\nG1 X1 E1\nT1\nG1 X2 E1\n", [0.4, 0.25])
    assert sorted(charges) == [(FIRST, 0.4), (SECOND, 0.25)]


def test_a_u1_toolhead_with_no_spool_is_named_and_the_other_is_charged(printer, monkeypatch, tmp_path,  # noqa: F811
                                                                      spools, capsys):
    state = _state(FIRST, {1: FIRST})
    *_, charges = _run(printer, monkeypatch, tmp_path, spools, U1, state,
                       "T0\nG1 X1 E1\nT1\nG1 X2 E1\n", [0.4, 0.25])
    assert charges == [(FIRST, 0.4)]
    assert "position 2" in capsys.readouterr().out


def test_an_ad5x_file_without_a_slot_map_charges_the_selected_slot(printer, monkeypatch, tmp_path, spools):  # noqa: F811
    state = _state(FIRST, {1: FIRST, 2: SECOND})
    *_, charges = _run(printer, monkeypatch, tmp_path, spools, AD5X, state, "G1 X1 E1\n", [0.65],
                       filament_selection={"slot": 2, "material": "PLA"})
    assert charges == [(SECOND, 0.65)]


@pytest.mark.parametrize(("model", "body", "fields"), [
    (U1, "T0\nG1 X1 E1\n", {}),
    (AD5X, "G1 X1 E1\n", {"filament_selection": {"slot": 1, "material": "PLA"}}),
    (KLIPPER, "G1 X1 E1\n", {}),
])
def test_a_job_on_the_active_spool_is_charged_as_before(printer, monkeypatch, tmp_path, spools,  # noqa: F811
                                                       model, body, fields):
    state = _state(FIRST, {1: FIRST, 2: SECOND} if model != KLIPPER else {})
    jp, _g, charges = _run(printer, monkeypatch, tmp_path, spools, model, state, body, [0.65], **fields)
    assert charges == [(FIRST, 0.65)]
    assert json.loads(jp.read_text())["spool_charge_at_end"]["spool_id"] == FIRST


def test_a_spool_swapped_in_the_jobs_toolhead_before_the_start_is_not_charged(printer, monkeypatch,  # noqa: F811
                                                                             tmp_path, spools):
    _model(monkeypatch, tmp_path, U1)
    jp, g = _launch(printer, _state(FIRST, {1: FIRST, 2: SECOND}), "T1\nG1 X1 E1\n", [0.0, 0.65])
    swapped = _state(FIRST, {1: FIRST, 2: 33})
    assert _finish(monkeypatch, tmp_path, jp, g, swapped, spools) == []


def test_a_relaunch_on_one_toolhead_drops_the_plan_of_an_earlier_two_toolhead_launch(printer, monkeypatch,  # noqa: F811
                                                                                    tmp_path, spools):
    state = _state(FIRST, {1: FIRST, 2: SECOND})
    jp, _g, charges = _run(printer, monkeypatch, tmp_path, spools, U1, state, "T1\nG1 X1 E1\n", [0.0, 0.65],
                       toolhead_charge_plan={"0": 1, "1": 2})
    assert charges == [(SECOND, 0.65)]
    assert "toolhead_charge_plan" not in json.loads(jp.read_text())


def test_an_ad5x_mapped_job_on_a_slot_that_is_not_active_charges_that_slot(mapped, monkeypatch, tmp_path,  # noqa: F811
                                                                          spools):
    """The mapped launch moves the active spool to the job's slot first, so it was already right."""
    state = _state(SECOND, {1: FIRST, 2: SECOND})
    inner = jobs_common._mr.side_effect

    def mr(st, path, data=None, timeout=30):
        if path == "/server/spoolman/spool_id":
            raise HTTPError("http://printer.invalid" + path, 404, "Not Found", None, None)
        if path == "/server/config":
            return {"result": {"config": {}}}
        return inner(st, path, data=data, timeout=timeout)
    monkeypatch.setattr(jobs_common._mr, "side_effect", mr)
    launch_print_now._sync_active_spool.side_effect = REAL_SYNC
    jp, g = make_job(mapped.root, "a")
    _write(jp, g, "T0\nG1 X1 E1\n", [0.65])
    saved = []
    with mock.patch.object(model_job.printer_state, "load", return_value=state), \
         mock.patch.object(model_job.printer_state, "save", lambda fresh, *a, **k: saved.append(fresh)), \
         mock.patch.object(launch_print_now, "_wait_printing", lambda *a, **k: "printing"):
        out = launch_print_now.print_mapped_native(g, state, {"display_off": 1}, {"0": 1},
                                                   json.loads(jp.read_text()), jp, 0, False)
    assert out["started"] is True and saved[-1]["spool"]["spoolman_id"] == FIRST
    native = mock.Mock()
    native.embedded_mapping = lambda text, st: {"0": 1}
    with mock.patch.object(model_job.printers, "current",
                           return_value=mock.Mock(multi_slot=True, native_or_none=native)):
        assert _finish(monkeypatch, tmp_path, jp, g, saved[-1], spools) == [(FIRST, 0.65)]


# ------------------------------------------------ the print's record names the same spool

def _record(monkeypatch, tmp_path):
    """The completed print's record, written as the announcer writes it on a printer with no Spoolman link."""
    def get_json(path, *a, **kw):
        raise HTTPError("http://printer.invalid" + path, 404, "Not Found", None, None)
    monkeypatch.setattr(announcements, "get_json", get_json)
    context = print_records.load_context(FILE, path=tmp_path / "print_handy_context.json")
    monkeypatch.setattr(announcements, "load_context", lambda key: dict(context))
    written = []
    monkeypatch.setattr(announcements, "write_completed_record", lambda data: written.append(data) or {})
    announcements.record_completion(FILE, FILE, {"state": "complete", "filament_used": 216.0,
                                                 "print_duration": 60.0})
    return written[0]


@pytest.mark.parametrize(("slots", "spool", "material"), [
    ({1: FIRST, 2: SECOND}, SECOND, "PETG"),
    ({1: FIRST}, None, None),  # toolhead 2 has no spool recorded: none is named, not toolhead 1's
])
def test_a_u1_print_on_toolhead_2_is_recorded_on_its_spool(printer, monkeypatch, tmp_path, spools,  # noqa: F811
                                                           slots, spool, material):
    state = _state(FIRST, slots)
    if 2 in slots:
        state["filament_slots"]["2"].update(material="PETG", name="Blue")
    _run(printer, monkeypatch, tmp_path, spools, U1, state, "T1\nG1 X1 E1\n", [0.0, 0.65])
    record = _record(monkeypatch, tmp_path)
    assert (record["spoolman_spool_id"], record["filament_material"]) == (spool, material)
    assert record["filament_color"] == ("Blue" if spool else None)


def test_two_spools_without_a_spoolman_id_are_not_taken_for_the_same_one(printer, monkeypatch, tmp_path,  # noqa: F811
                                                                        spools):
    state = _state(FIRST, {1: None, 2: None})
    state["spool"].update(spoolman_id=None, name="Black")
    state["filament_slots"]["2"].update(material="PETG", name="Blue")
    _run(printer, monkeypatch, tmp_path, spools, U1, state, "T1\nG1 X1 E1\n", [0.0, 0.65])
    record = _record(monkeypatch, tmp_path)
    assert (record["spoolman_spool_id"], record["filament_material"], record["filament_color"]) == (
        None, "PETG", "Blue")


def test_a_u1_print_on_two_toolheads_is_recorded_on_neither_spool_alone(printer, monkeypatch, tmp_path,  # noqa: F811
                                                                       spools):
    state = _state(FIRST, {1: FIRST, 2: SECOND})
    _run(printer, monkeypatch, tmp_path, spools, U1, state, "T0\nG1 X1 E1\nT1\nG1 X2 E1\n", [0.4, 0.25])
    record = _record(monkeypatch, tmp_path)
    assert (record["spoolman_spool_id"], record["filament_material"]) == (None, "PLA")


@pytest.mark.parametrize(("model", "body", "fields", "spool"), [
    (U1, "T0\nG1 X1 E1\n", {}, FIRST),
    (AD5X, "G1 X1 E1\n", {"filament_selection": {"slot": 2, "material": "PLA"}}, SECOND),
    (KLIPPER, "G1 X1 E1\n", {"filament_selection": {"slot": 1, "material": "PLA"}}, FIRST),
])
def test_other_one_spool_prints_are_recorded_on_the_spool_they_use(printer, monkeypatch, tmp_path,  # noqa: F811
                                                                  spools, model, body, fields, spool):
    state = _state(FIRST, {1: FIRST, 2: SECOND} if model != KLIPPER else {})
    _run(printer, monkeypatch, tmp_path, spools, model, state, body, [0.65], **fields)
    assert _record(monkeypatch, tmp_path)["spoolman_spool_id"] == spool
