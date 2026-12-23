"""Changing a roster (#2230 section 7): add, rename, reorder, move, remove, re-add, restart and repair.

A printer is its id. Nothing recorded for one printer (an approval, a held start, calibration, a queued
job) may end up on another, and one broken printer must not take its neighbors with it. Offline: temp
settings files through the real loader and writers; the printers' transport is simulated.
"""
import json
import urllib.request
from unittest import mock

import pytest
import yaml

from print_handy import healthcheck, printers, roster_write, settings
from print_handy.bot import guided
from print_handy.core import hardware_repair, launch_state, model_job, printer_state, readiness_levels
from print_handy.jobs import common as jobs_common
from print_handy.launch import print_now as launch_print_now
from print_handy.webui import config as webui_config
from print_handy.webui import printers_page, status
from tests import roster_2230 as rosters
from tests.test_per_printer_state import _make_job, moonraker as moonraker

LOAD_RECORD = printer_state.load
PAIR = ("u1", "ad5x")
SHA = "a" * 64


@pytest.fixture
def pair(tmp_path, monkeypatch):
    """A U1 (default) and an AD5X, installed and seeded."""
    data = rosters.install(monkeypatch, tmp_path, rosters.entries(PAIR))
    for pid in ("p1", "p2"):
        printer_state.seed_hardware_record(pid)
    return data


def _file(tmp_path, roster, **extra):
    path = tmp_path / "local.yaml"
    path.write_text(yaml.safe_dump({"paths": {"state_home": str(tmp_path / "home")},
                                    "discord": {"chat_id": "100"}, "printers": roster, **extra}))
    return path


def _entry(pid, model="flashforge.ad5x", **keys):
    return {"id": pid, "name": f"Printer {pid}", "model": model, "moonraker_url": rosters.url(pid), **keys}


def _add(path, entry):
    return roster_write.add_printer(entry, config_path=path, home=settings.HOME, environ={})


def _leave_state(state_dir, pid):
    """What a removed printer leaves behind: its record, calibration and a consumed approval."""
    folder = state_dir / "printers" / pid
    folder.mkdir(parents=True)
    (folder / "printer_hardware.json").write_text(json.dumps({"z_offset_mm": -0.2, "spool": {"spoolman_id": 7}}))
    (folder / "calibration_records.json").write_text("[]")
    return folder


# ------------------------------------------------------------------ rename, reorder, move

def test_a_renamed_printer_keeps_its_state(pair, tmp_path, monkeypatch):
    printer_state.update(lambda state: state.__setitem__("marker", "mine"), "p2")
    entries = rosters.entries(PAIR)
    entries[1]["name"] = "Another Name"
    rosters.install(monkeypatch, tmp_path, entries)
    assert printer_state.load("p2")["marker"] == "mine"
    assert "marker" not in printer_state.load("p1")


def test_reordering_the_roster_moves_the_default_and_nothing_else(pair, tmp_path, monkeypatch):
    with launch_state.transaction("p1") as con:
        launch_state.record_consumed(con, "/jobs/a/JOB.json", SHA, "bed_clear", "2026-01-01T00:00:00+0000")
    lease = launch_state.acquire("p2", remote=rosters.FILENAME)
    lease.submitting()
    data = rosters.install(monkeypatch, tmp_path, list(reversed(rosters.entries(PAIR))))
    assert settings.default_printer_id(data) == "p2"
    with launch_state.transaction("p1") as con:
        assert len(launch_state.consumed(con, "/jobs/a/JOB.json", SHA)) == 1
    with launch_state.transaction("p2") as con:
        assert launch_state.consumed(con, "/jobs/a/JOB.json", SHA) == []
    assert launch_state.held("p1") is None and launch_state.held("p2")["remote"] == rosters.FILENAME
    assert {pid: printer_state.load(pid)["moonraker_url"] for pid in ("p1", "p2")} == \
        {"p1": rosters.url("p1"), "p2": rosters.url("p2")}


def test_a_job_stays_on_its_printer_when_the_default_changes(pair, tmp_path, monkeypatch, moonraker):
    path, _gcode, job = _make_job(moonraker, "cube", "p1")
    rosters.install(monkeypatch, tmp_path, list(reversed(rosters.entries(PAIR))))
    run = model_job.subprocess.run
    with mock.patch.object(model_job.printer_state, "load", LOAD_RECORD):
        assert launch_print_now.print_now(path)["started"] is True
    uploads = [call for call in run.call_args_list if len(call.args[0]) >= 2 and call.args[0][1] == "upload"]
    assert {call.kwargs["env"]["MOONRAKER_URL"] for call in uploads} == {rosters.url("p1")}


def test_a_start_after_an_address_change_goes_to_the_new_address(pair, tmp_path, monkeypatch, moonraker):
    """The record kept the address it was seeded with, so the upload and start went to the old one."""
    stored = json.loads(printer_state.state_path("p1").read_text())
    assert stored["moonraker_url"] == rosters.url("p1")
    path, _gcode, _job = _make_job(moonraker, "cube", "p1")
    entries = rosters.entries(PAIR)
    entries[0]["moonraker_url"], entries[1]["moonraker_url"] = rosters.url("p2"), rosters.url("p1")  # swapped
    rosters.install(monkeypatch, tmp_path, entries)
    run, mr = model_job.subprocess.run, jobs_common._mr
    with mock.patch.object(model_job.printer_state, "load", LOAD_RECORD):
        assert launch_print_now.print_now(path)["started"] is True
    uploads = [call for call in run.call_args_list if len(call.args[0]) >= 2 and call.args[0][1] == "upload"]
    assert {call.kwargs["env"]["MOONRAKER_URL"] for call in uploads} == {rosters.url("p2")}
    assert {call.args[0]["moonraker_url"] for call in mr.call_args_list} == {rosters.url("p2")}


# ------------------------------------------------------------------ add, remove, re-add

def test_a_duplicate_id_is_refused_on_load_and_on_add(tmp_path):
    with pytest.raises(settings.SettingsError, match="duplicate printer id 'p1'"):
        rosters.load(tmp_path, [rosters.entries(PAIR)[0]] * 2)
    path = _file(tmp_path, [_entry("p1")])
    before = path.read_text()
    with pytest.raises(roster_write.RosterWriteError) as refused:
        _add(path, _entry("p1", name="Other", moonraker_url="http://other.test:7125"))
    assert refused.value.outcome == "duplicate_id" and path.read_text() == before


@pytest.mark.parametrize("address", ["http://p1.test:7125", "http://P1.test:7125/", " http://p1.test:7125 "])
def test_a_second_entry_for_one_machine_is_refused(tmp_path, address):
    path = _file(tmp_path, [_entry("p1")])
    before = path.read_text()
    with pytest.raises(roster_write.RosterWriteError, match="'p1' already uses that address") as refused:
        _add(path, _entry("p2", moonraker_url=address))
    assert refused.value.outcome == "duplicate_address" and path.read_text() == before
    _add(path, _entry("p2", moonraker_url="http://p1.test:7126"))  # another port is another machine


def test_an_edit_cannot_point_a_printer_at_another_ones_machine(tmp_path):
    path = _file(tmp_path, [_entry("p1"), _entry("p2")])
    before = path.read_text()
    with pytest.raises(webui_config.WebUIConfigError, match="'p1' already uses that address"):
        webui_config.write_printer_entry("p2", {"moonraker_url": rosters.url("p1")}, config_path=path,
                                         home=settings.HOME, environ={})
    assert path.read_text() == before
    webui_config.write_printer_entry("p2", {"moonraker_url": "http://moved.test:7125"}, config_path=path,
                                     home=settings.HOME, environ={})
    assert yaml.safe_load(path.read_text())["printers"][1]["moonraker_url"] == "http://moved.test:7125"


def test_one_port_is_one_machine_whatever_the_scheme():
    """Two servers cannot listen on one host and port, so http and https there are one printer."""
    first = _entry("p1", moonraker_url="http://p1.test:7125")
    assert settings.shared_destination(_entry("p2", moonraker_url="https://p1.test:7125"), [first]) == "p1"
    plain = _entry("p1", moonraker_url="http://p1.test")
    assert settings.shared_destination(_entry("p2", moonraker_url="https://p1.test"), [plain]) is None
    assert settings.shared_destination(_entry("p2", moonraker_url="https://p1.test:80"), [plain]) == "p1"


def test_addresses_are_compared_per_connection():
    octo = {"id": "o", "model": "octoprint.marlin", "octoprint_url": "http://pi.test"}
    klipper = {"id": "k", "model": "klipper.generic", "moonraker_url": "http://pi.test"}
    bambu = {"id": "b", "model": "bambulab.a1", "lan_host": "a1.test"}
    assert settings.shared_destination(octo, [klipper, bambu]) is None  # one host, two printers
    assert settings.shared_destination({**octo, "id": "x", "octoprint_url": "http://pi.test:80/"}, [octo]) == "o"
    assert settings.shared_destination({**bambu, "id": "x", "lan_host": "A1.test"}, [bambu]) == "b"
    for no_address in ({"id": "x", "model": "klipper.generic"}, {"id": "x", "model": "bambulab.a1"}):
        assert settings.shared_destination(no_address, [no_address | {"id": "y"}]) is None


def test_a_new_printer_does_not_take_over_a_removed_printers_state(tmp_path):
    path = _file(tmp_path, [_entry("p1")])
    folder = _leave_state(tmp_path / "home" / "state", "p2")
    before = path.read_text()
    with pytest.raises(roster_write.RosterWriteError, match="on this install before") as refused:
        _add(path, _entry("p2"))
    assert refused.value.outcome == "leftover_state" and path.read_text() == before
    assert json.loads((folder / "printer_hardware.json").read_text())["z_offset_mm"] == -0.2
    _add(path, _entry("p3"))


def test_a_lock_file_alone_is_not_a_former_printer(tmp_path):
    path = _file(tmp_path, [_entry("p1")])
    folder = tmp_path / "home" / "state" / "printers" / "p2"
    folder.mkdir(parents=True)
    (folder / "printer_hardware.json.lock").write_text("")
    assert roster_write.former_ids(rosters.load(tmp_path, [_entry("p1")])) == set()
    _add(path, _entry("p2"))


def test_the_web_form_gives_a_re_added_printer_a_fresh_id(tmp_path):
    path = _file(tmp_path, [_entry("p1")])
    _leave_state(tmp_path / "home" / "state", "garage-ad5x")
    environ = {"PRINT_HANDY_CONFIG": str(path), "HOME": str(tmp_path)}
    form = {"name": ["Garage AD5X"], "model": ["flashforge.ad5x"], "address": ["http://garage.test:7125"],
            "routing": ["shared"]}
    ok, message = printers_page.add(form, [{"id": "p1"}], environ=environ)
    assert ok, message
    assert [entry["id"] for entry in yaml.safe_load(path.read_text())["printers"]] == ["p1", "garage-ad5x-2"]


def test_chat_onboarding_gives_a_re_added_printer_a_fresh_id(tmp_path, monkeypatch):
    data = rosters.load(tmp_path, [_entry("p1")])
    _leave_state(tmp_path / "home" / "state", "garage-ad5x")
    monkeypatch.setattr(roster_write, "write_refusal", lambda *_a, **_k: None)
    store = guided.SetupStore(tmp_path / "guided.json")
    for text in ("/print-handy add-printer", "flashforge.ad5x", "Garage AD5X"):
        guided.handle_text("k", text, store=store, now=1000, config_loader=lambda: data)
    assert store.get("k")["ob_answers"]["printer_id"] == "garage-ad5x-2"


def test_a_failed_onboarding_leaves_no_state_to_block_its_retry(tmp_path, monkeypatch):
    path = _file(tmp_path, [_entry("p1")])
    monkeypatch.setenv("PRINT_HANDY_CONFIG", str(path))
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "home" / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    answers = {"printer_id": "bench", "model": "flashforge.ad5x", "name": "Bench",
               "moonraker_url": "http://bench.test:7125"}
    from print_handy import second_printer
    with mock.patch.object(second_printer, "record_activation", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            guided._apply_onboarding(answers)
    assert [entry["id"] for entry in yaml.safe_load(path.read_text())["printers"]] == ["p1"]
    assert "was added" in guided._apply_onboarding(answers)
    assert printer_state.load("bench")["moonraker_url"] == "http://bench.test:7125"


def test_a_removed_printers_job_and_approval_go_nowhere(pair, tmp_path, monkeypatch, moonraker):
    path, _gcode, job = _make_job(moonraker, "cube", "p2")
    job["printer_model"] = "flashforge.ad5x"
    path.write_text(json.dumps(job))
    rosters.install(monkeypatch, tmp_path, rosters.entries(PAIR)[:1])
    with mock.patch.object(model_job.printer_state, "load", LOAD_RECORD), \
            pytest.raises(SystemExit, match="no printer with id 'p2' is configured.*Nothing uploaded or started"):
        launch_print_now.print_now(path)
    assert not model_job.subprocess.run.call_args_list
    # Re-added as a new printer it has a new id, so the old job still names nobody.
    rosters.install(monkeypatch, tmp_path, [*rosters.entries(PAIR)[:1], _entry("p2-2")])
    with pytest.raises(SystemExit, match="no printer with id 'p2'"):
        launch_print_now.print_now(path)


def test_an_id_reused_for_another_model_refuses_the_old_job(pair, tmp_path, monkeypatch, moonraker):
    path, _gcode, job = _make_job(moonraker, "cube", "p2")
    job["printer_model"] = "flashforge.ad5x"
    path.write_text(json.dumps(job))
    rosters.install(monkeypatch, tmp_path, [rosters.entries(PAIR)[0], _entry("p2", model="snapmaker.u1")])
    with pytest.raises(SystemExit, match="prepared for flashforge.ad5x, but printer 'p2' is an snapmaker.u1"):
        launch_print_now.print_now(path)
    assert not model_job.subprocess.run.call_args_list


# ------------------------------------------------------------------ fresh, upgrade, partial, restart, repair

def test_a_fresh_install_provisions_only_the_printers_it_names(tmp_path, monkeypatch):
    rosters.install(monkeypatch, tmp_path, rosters.entries(PAIR))
    assert printer_state.provision_default_record() is True
    assert printer_state.provision_default_record() is False  # a restart does not seed again
    assert not printer_state.state_path("p2").exists()
    assert printer_state.seed_hardware_record("p2") is True
    assert printer_state.load("p1")["bed_mm"] != printer_state.load("p2")["bed_mm"]


def test_an_upgrade_to_a_roster_keeps_the_single_printers_state(tmp_path, monkeypatch):
    path = tmp_path / "local.yaml"
    path.write_text(yaml.safe_dump({
        "paths": {"state_home": str(tmp_path / "home")}, "discord": {"chat_id": "100"},
        "printer": {"model": "flashforge.ad5x", "name": "Garage AD5X"},
        "services": {"moonraker_url": "http://garage.test:7125"}}))
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "home" / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    monkeypatch.setattr(settings, "_override", settings.load(local=path, user=False, environ={}))
    old = settings.default_printer_id()
    printer_state.save({"marker": "kept"}, old)
    result = _add(path, _entry("u1", model="snapmaker.u1"))
    assert result["converted"] is True and result["printer_ids"] == [old, "u1"]
    monkeypatch.setattr(settings, "_override", settings.load(local=path, user=False, environ={}))
    assert printer_state.load(old)["marker"] == "kept"
    assert settings.default_printer_id() == old
    with pytest.raises(FileNotFoundError):
        printer_state.load("u1")


def _status_states(data, pids):
    return {pid: status.printer_status(data, pid)[1]["status"]["state"] for pid in pids}


@pytest.mark.parametrize("damage", ["no record", "unreadable record", "unreadable database", "no address"])
def test_one_bad_printer_never_stops_its_neighbor(tmp_path, monkeypatch, moonraker, damage):
    """The first printer is the bad one: it is the default, so anything that falls through to it shows."""
    entries = rosters.entries(("ad5x", "u1"))
    if damage == "no address":
        del entries[0]["moonraker_url"]
    data = rosters.install(monkeypatch, tmp_path, entries)
    printer_state.seed_hardware_record("p2")
    folder = printer_state.state_path("p1").parent
    if damage != "no record":
        printer_state.seed_hardware_record("p1")
    if damage == "unreadable record":
        printer_state.state_path("p1").write_text("{not json")
    if damage == "unreadable database":
        (folder / "jobs.db").write_bytes(b"this is not a database" * 100)
    monkeypatch.setattr(urllib.request, "urlopen", rosters.Fleet(["p1", "p2"]))

    assert _status_states(data, ["p2"]) == {"p2": "printing"}
    _status_states(data, ["p1"])  # the bad printer's own row still answers
    assert [row["id"] for row in status.roster(data)["printers"]] == ["p1", "p2"]
    for pid in ("p1", "p2"):
        assert healthcheck.listener_domain(data, pid).implemented
    report = readiness_levels.reply("", data=data)
    assert "p1" in report and "p2" in report
    path, _gcode, job = _make_job(moonraker, "cube", "p2")
    job["printer_model"] = "snapmaker.u1"
    path.write_text(json.dumps(job))
    with mock.patch.object(model_job.printer_state, "load", LOAD_RECORD):
        assert launch_print_now.print_now(path)["started"] is True
    uploads = [call for call in model_job.subprocess.run.call_args_list
               if len(call.args[0]) >= 2 and call.args[0][1] == "upload"]
    assert {call.kwargs["env"]["MOONRAKER_URL"] for call in uploads} == {rosters.url("p2")}


def test_an_unreadable_launch_database_does_not_hide_a_neighbors_held_start(pair):
    launch_state.acquire("p2", remote=rosters.FILENAME).submitting()
    launch_state.db_path("p1").parent.mkdir(parents=True, exist_ok=True)
    launch_state.db_path("p1").write_bytes(b"this is not a database" * 100)
    rows = launch_state.pending()
    assert [row["remote"] for row in rows if row["printer"] == "p2"] == [rosters.FILENAME]
    [bad] = [row for row in rows if row["printer"] == "p1"]
    assert bad["phase"] == "unreadable"


def test_a_malformed_entry_is_refused_by_name_and_no_writer_can_create_one(tmp_path):
    """A hand-edited entry that does not validate stops the load and names itself: dropping it would make
    a shared channel route its jobs to the printers that are left."""
    good, bad = _entry("p1"), _entry("p2", model="snapmaker.u2")
    with pytest.raises(settings.SettingsError, match="snapmaker.u2"):
        rosters.load(tmp_path, [good, bad])
    path = _file(tmp_path, [good])
    before = path.read_text()
    with pytest.raises(roster_write.RosterWriteError, match="nothing was written"):
        _add(path, bad)
    with pytest.raises(webui_config.WebUIConfigError):
        webui_config.write_printer_entry("p1", {"model": "snapmaker.u2"}, config_path=path,
                                         home=settings.HOME, environ={})
    assert path.read_text() == before


def test_a_restart_finds_each_printers_held_start_and_record(pair, tmp_path, monkeypatch):
    launch_state.acquire("p2", remote=rosters.FILENAME).submitting()
    printer_state.update(lambda state: state.__setitem__("marker", "p1"), "p1")
    data = rosters.install(monkeypatch, tmp_path, rosters.entries(PAIR))  # a new process reads the same files
    assert [(row["printer"], row["remote"]) for row in launch_state.pending()] == [("p2", rosters.FILENAME)]
    assert printer_state.load("p1")["marker"] == "p1" and "marker" not in printer_state.load("p2")
    assert settings.default_printer_id(data) == "p1"


def test_repairing_one_record_leaves_the_other_alone(pair):
    printer_state.state_path("p1").write_text("{not json")
    other = printer_state.state_path("p2").read_bytes()
    view = settings.view_for("p1")
    hardware_repair.apply("p1", {"nozzle_diameter_mm": 0.4, "nozzle_type": "stainless_steel"}, view=view,
                          adapter=printers.get("snapmaker.u1", view), accept_unreadable=True)
    assert printer_state.load("p1")["nozzle"]["diameter_mm"] == 0.4
    assert printer_state.load("p1")["moonraker_url"] == rosters.url("p1")
    assert printer_state.state_path("p2").read_bytes() == other
