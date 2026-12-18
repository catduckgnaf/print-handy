"""Readiness levels in setup, Discord and the Web UI (#2117, phase 1, slice 2).

Everything runs on temporary files and a roster loaded from a temp config. No printer, Moonraker,
Spoolman or production service is contacted, and the view never writes. These are simulated
results, not physical observations.
"""
import json
import sys

import pytest

from print_handy import setup_wizard, settings
from print_handy.bot import commands, guided
from print_handy.core import hardware_repair as hr
from print_handy.core import printer_state, readiness_levels as rl
from print_handy.webui import printers_page

U1_URL = "http://u1.test:7125"
SLOTS = {"1": {"spoolman_id": 11, "name": "White PLA", "material": "PLA", "hex": "FFFFFF"}}
COMPLETE = {"nozzle": {"diameter_mm": 0.4, "type": "hardened_steel"}, "bed_mm": [270, 270],
            "max_print_height_mm": 270, "filament_slots": SLOTS, "moonraker_url": U1_URL,
            "axis_limits_mm": {"x": [0, 271], "y": [0, 335], "z": [0, 270]}}


@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    return tmp_path / "state"


@pytest.fixture(autouse=True)
def roster(tmp_path, monkeypatch):
    """A Moonraker U1 and an AD5X with no address of any kind."""
    config = tmp_path / "roster.yaml"
    config.write_text("printers:\n"
                      "  - id: flashforge-ad5x\n    model: flashforge.ad5x\n"
                      f"  - id: snapmaker-u1\n    model: snapmaker.u1\n    moonraker_url: {U1_URL}\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))


def _write(printer_id, data):
    path = printer_state.state_path(printer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def _level(rep, key):
    return next(level for level in rep["levels"] if level["key"] == key)


def _fact(rep, key):
    return next(fact for fact in rep["facts"] if fact["key"] == key)


# ------------------------------------------------------------------ the levels


def test_slots_only_record_names_each_missing_fact_and_its_command():
    _write("snapmaker-u1", {"filament_slots": SLOTS})
    rep = rl.report("snapmaker-u1")
    assert rep["slice_ready"] is False and rep["state"] == hr.INCOMPLETE
    assert _level(rep, "registered")["status"] == rl.OK
    assert _level(rep, "hardware")["status"] == rl.MISSING
    assert _level(rep, "slice")["status"] == rl.MISSING
    missing = {f["key"]: f["command"] for f in rep["facts"] if f["status"] == "missing"}
    assert set(missing) == set(hr.MANDATORY) | set(hr.START_RECORD_FACTS)
    # A Moonraker printer reads the diameter from itself; the command names its own printer.
    assert missing["nozzle.diameter_mm"].endswith("--printer snapmaker-u1 --from-printer")
    assert missing["nozzle.type"].endswith("--printer snapmaker-u1 --nozzle-type <type>")
    assert missing["bed_mm"].endswith("--bed <x> <y>")
    assert missing["max_print_height_mm"].endswith("--height <mm>")
    assert missing["moonraker_url"].endswith("--printer snapmaker-u1")
    assert missing["axis_limits_mm"].endswith("--printer snapmaker-u1 --from-printer")
    assert all(cmd.startswith("python3 -m print_handy.core.printer_state repair") for cmd in missing.values())


def test_readiness_lists_all_u1_start_fields_missing_from_the_hardware_record():
    record = dict(COMPLETE)
    record.pop("moonraker_url")
    record.pop("axis_limits_mm")
    _write("snapmaker-u1", record)

    rep = rl.report("snapmaker-u1")
    missing = {fact["key"]: fact for fact in rep["facts"] if fact["status"] == "missing"}
    assert set(missing) == {"moonraker_url", "axis_limits_mm"}
    assert missing["moonraker_url"]["source"] == "unrecorded"
    assert missing["axis_limits_mm"]["command"].endswith("--from-printer")
    assert rep["slice_ready"] is False


def test_a_printer_with_no_moonraker_is_told_to_give_the_diameter_by_hand():
    _write("flashforge-ad5x", {"filament_slots": SLOTS})
    rep = rl.report("flashforge-ad5x")
    assert _fact(rep, "nozzle.diameter_mm")["command"].endswith("--printer flashforge-ad5x --nozzle <mm>")
    assert _level(rep, "connection")["status"] == rl.MISSING


def test_levels_one_to_four_are_separate_and_five_and_six_are_not_claimed():
    _write("snapmaker-u1", COMPLETE)
    rep = rl.report("snapmaker-u1")
    assert rep["slice_ready"] is True and rep["next"] == []
    assert [level["key"] for level in rep["levels"]] == [
        "registered", "connection", "hardware", "slice", "live_start", "execution"]
    assert _level(rep, "slice")["status"] == rl.OK
    # Reachability, live start and execution were not observed, so none is reported as ready.
    assert _level(rep, "connection")["status"] == rl.UNKNOWN
    assert _level(rep, "live_start")["status"] == rl.UNKNOWN
    assert _level(rep, "execution")["status"] == rl.UNKNOWN


def test_calibration_is_listed_unknown_for_a_native_screen_printer_and_never_blocks():
    _write("flashforge-ad5x", COMPLETE)
    rep = rl.report("flashforge-ad5x")
    assert rep["calibration"]["status"] == "unknown"
    assert rep["slice_ready"] is True
    # The U1 has its own explicitly unknown calibration requirement; it never blocks slicing.
    _write("snapmaker-u1", COMPLETE)
    u1_calibration = rl.report("snapmaker-u1")["calibration"]
    assert u1_calibration["key"] == "snapmaker_u1_calibration"
    assert u1_calibration["status"] == "unknown"
    assert rl.report("snapmaker-u1")["slice_ready"] is True


def test_absent_record_is_reported_not_raised():
    rep = rl.report("snapmaker-u1")
    assert rep["state"] == hr.ABSENT and rep["slice_ready"] is False
    assert "no record yet" in _level(rep, "hardware")["detail"]
    assert len(rep["next"]) == len(hr.MANDATORY) + len(hr.START_RECORD_FACTS)


def test_unreadable_record_offers_the_accept_unreadable_repair_and_is_left_alone():
    path = printer_state.state_path("snapmaker-u1")
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    rep = rl.report("snapmaker-u1")
    assert rep["state"] == hr.CORRUPT and rep["slice_ready"] is False
    assert all("--accept-unreadable" in cmd for cmd in rep["next"])
    assert path.read_text() == "{not json"


def test_an_interrupted_repair_points_at_rollback_first():
    path = _write("snapmaker-u1", COMPLETE)
    path.with_name(path.name + ".repair-journal").write_text("{}")
    rep = rl.report("snapmaker-u1")
    assert rep["state"] == hr.INTERRUPTED and rep["slice_ready"] is False
    assert rep["next"][0].endswith("--printer snapmaker-u1 --rollback")


def test_an_unknown_printer_is_a_level_not_a_traceback():
    rep = rl.report("nope")
    assert rep["state"] == "unregistered" and rep["slice_ready"] is False
    assert _level(rep, "registered")["status"] == rl.MISSING


def test_reading_readiness_writes_nothing(state_root):
    _write("snapmaker-u1", {"filament_slots": SLOTS})
    before = sorted(p.name for p in state_root.rglob("*"))
    contents = printer_state.state_path("snapmaker-u1").read_bytes()
    rl.for_roster()
    rl.reply("")
    assert sorted(p.name for p in state_root.rglob("*")) == before
    assert printer_state.state_path("snapmaker-u1").read_bytes() == contents


def test_repair_records_supplied_facts_and_reports_missing_start_facts():
    """Geometry repair must not claim start readiness without the printer's own Klipper bounds.

    The roster entry for this printer carries its Moonraker URL, so repair records that from
    settings; axis limits come only from the printer itself and stay missing until read.
    """
    _write("snapmaker-u1", {"filament_slots": SLOTS})
    assert rl.report("snapmaker-u1")["slice_ready"] is False
    hr.apply("snapmaker-u1", {"nozzle_diameter_mm": "0.4", "nozzle_type": "brass",
                              "bed_mm": [270, 270], "max_print_height_mm": 270})
    rep = rl.report("snapmaker-u1")
    assert rep["slice_ready"] is False
    assert {fact["key"] for fact in rep["facts"] if fact["status"] == "missing"} == {"axis_limits_mm"}
    record = json.loads(printer_state.state_path("snapmaker-u1").read_text())  # as stored, not filled
    assert record["moonraker_url"] == U1_URL
    assert record["fact_provenance"]["moonraker_url"]["source"] == "settings"
    assert printer_state.load("snapmaker-u1")["filament_slots"] == SLOTS


# ------------------------------------------------------------------ terminal


def test_cli_prints_every_printer_and_exits_two_while_one_is_missing_facts(capsys):
    _write("snapmaker-u1", COMPLETE)
    assert rl.main([]) == 2
    out = capsys.readouterr().out
    assert "(flashforge-ad5x)" in out and "(snapmaker-u1)" in out
    assert "Read-only: nothing was changed" in out


def test_cli_exits_zero_when_the_named_printer_can_slice(capsys):
    _write("snapmaker-u1", COMPLETE)
    assert rl.main(["--printer", "snapmaker-u1"]) == 0


def test_printer_state_dispatches_the_readiness_subcommand(monkeypatch, capsys):
    _write("snapmaker-u1", COMPLETE)
    monkeypatch.setattr(sys, "argv", ["printer_state", "readiness", "--printer", "snapmaker-u1"])
    with pytest.raises(SystemExit) as exit_info:
        printer_state.main()
    assert exit_info.value.code == 0
    assert "Slice ready" in capsys.readouterr().out


# ------------------------------------------------------------------ Discord


def _chat(text, store):
    return guided.handle_text("k", text, store=store, report=lambda: "REPORT")


def test_discord_readiness_lists_the_missing_facts_with_their_commands(tmp_path):
    _write("snapmaker-u1", {"filament_slots": SLOTS})
    reply = _chat("/print-handy readiness", guided.SetupStore(tmp_path / "g.json"))
    assert "(snapmaker-u1)" in reply and "(flashforge-ad5x)" in reply
    assert "python3 -m print_handy.core.printer_state repair --printer snapmaker-u1 --from-printer" in reply
    assert "Nozzle type: missing" in reply


def test_discord_readiness_can_name_one_printer_and_refuses_an_unknown_one(tmp_path):
    store = guided.SetupStore(tmp_path / "g.json")
    one = _chat("/print-handy readiness snapmaker-u1", store)
    assert "(snapmaker-u1)" in one and "flashforge-ad5x" not in one
    unknown = _chat("/print-handy readiness nope", store)
    assert "No printer with id `nope`" in unknown and "snapmaker-u1" in unknown


def test_discord_readiness_is_available_in_setup_only_mode(tmp_path):
    reply = guided.handle_text("k", "/print-handy readiness", store=guided.SetupStore(tmp_path / "g.json"),
                               setup_only=True)
    assert reply != guided.SETUP_ONLY_REFUSAL and "(snapmaker-u1)" in reply


def test_readiness_is_a_registered_action_and_in_help(tmp_path):
    command = commands.by_name("print-handy")
    assert command is not None
    option = command.options[0]
    assert "readiness" in option.choices
    assert commands.as_text("print-handy", {"action": "readiness", "args": "snapmaker-u1"}) \
        == "/print-handy readiness snapmaker-u1"
    assert "/print-handy readiness" in _chat("/print-handy help", guided.SetupStore(tmp_path / "g.json"))


# ------------------------------------------------------------------ setup


def test_chat_setup_complete_points_at_readiness_and_the_nozzle_repair(tmp_path):
    store = guided.SetupStore(tmp_path / "state" / guided.STORE_NAME)
    guided.handle_text("k", "/print-handy setup", store=store, now=1000.0)
    for index, answer in enumerate(("discord", "flashforge.ad5x", "100000000000000001",
                                    "200000000000000002", "skip", "skip",
                                    "http://camera.test/snapshot.jpg", "on", "stored", "skip")):
        guided.handle_text("k", answer, store=store, now=1001.0 + index)
    target = tmp_path / "local.yaml"
    reply = guided.handle_text("k", "apply", store=store, now=2000.0,
                               apply_config=lambda answers: guided._apply_answers(answers, target))
    assert "printer_state readiness" in reply
    assert "repair --nozzle <mm> --nozzle-type <type>" in reply
    assert "--from-printer --nozzle-type <type>" in reply


def test_the_wizard_ends_with_the_readiness_check_and_the_repair(tmp_path):
    from tests.test_setup_wizard_webui import ONE_PRINTER, _apply, _wizard
    plan = setup_wizard.build_plan(_wizard(ONE_PRINTER))
    w, _home = _apply(plan, tmp_path)
    text = "\n".join(w.lines)
    assert "printer_state readiness" in text and "repair --nozzle <mm> --nozzle-type <type>" in text


def test_setup_next_steps_names_each_printer_it_was_given():
    text = rl.setup_next_steps(["a", "b c"])
    assert "readiness --printer a" in text and "--printer 'b c'" in text
    assert "--apply" in text


# ------------------------------------------------------------------ Web UI


def _page(rep, **entry):
    roster = [{"id": rep["printer_id"], "name": rep["name"], "model": rep["model"], **entry}]
    return printers_page.render(roster, form_token="tok", readiness_by_id={rep["printer_id"]: rep})


def test_printers_page_shows_the_levels_and_the_command_for_each_missing_fact():
    _write("snapmaker-u1", {"filament_slots": SLOTS})
    page = _page(rl.report("snapmaker-u1"))
    assert "Readiness: cannot slice yet" in page and "<details" in page and " open" in page
    assert "Registered" in page and "Slice ready" in page and "Live start ready" in page
    assert "repair --printer snapmaker-u1 --from-printer" in page
    assert 'class="readiness-command"' in page
    assert "Not checked" in page


def test_a_printer_that_can_slice_collapses_the_block():
    _write("snapmaker-u1", COMPLETE)
    page = _page(rl.report("snapmaker-u1"))
    assert "Readiness: can slice" in page
    assert 'id="readiness-snapmaker-u1" data-component="disclosure" open' not in page


def test_the_readiness_block_escapes_every_value():
    rep = rl.report("snapmaker-u1")
    rep = {**rep, "facts": [{"key": "nozzle.type", "label": "Nozzle type", "status": "missing",
                             "problem": "<script>alert(1)</script>", "source": "x",
                             "command": "run <b>this</b>"}]}
    page = printers_page.render_readiness(rep)
    assert "<script>" not in page and "<b>this</b>" not in page
    assert "&lt;script&gt;" in page and "&lt;b&gt;this&lt;/b&gt;" in page


def test_the_page_renders_without_readiness_data():
    roster = [{"id": "snapmaker-u1", "name": "U1", "model": "snapmaker.u1"}]
    assert "Readiness" not in printers_page.render(roster, form_token="tok")


def test_the_web_page_and_chat_say_the_same_command():
    _write("snapmaker-u1", {"filament_slots": SLOTS})
    rep = rl.report("snapmaker-u1")
    chat = rl.reply("snapmaker-u1")
    page = _page(rep)
    for fact in rep["facts"]:
        assert fact["command"] in chat
        assert fact["command"].replace("<", "&lt;").replace(">", "&gt;") in page


# ------------------------------------------- vendor-specific addresses (review on #2133)

VENDOR_ENTRIES = [
    ("bambulab.a1", "lan_host: 192.0.2.12\n    lan_serial: 00M00A000000000"),
    ("prusa.mk4s", "link_host: mk4.local"),
    ("elegoo_sdcp.centauricarbon", "host: centauri.local"),
    ("flashforge_stock.ad5x", "host: stock.local"),
]


def _load(tmp_path, monkeypatch, text):
    config = tmp_path / "vendor.yaml"
    config.write_text(text)
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))


@pytest.mark.parametrize("model,fields", VENDOR_ENTRIES, ids=[m for m, _ in VENDOR_ENTRIES])
def test_a_vendor_specific_address_counts_as_configured_in_a_roster_entry(
        tmp_path, monkeypatch, model, fields):
    _load(tmp_path, monkeypatch, f"printers:\n  - id: vendor-one\n    model: {model}\n    {fields}\n")
    assert _level(rl.report("vendor-one"), "connection")["status"] == rl.UNKNOWN


@pytest.mark.parametrize("model,fields", VENDOR_ENTRIES, ids=[m for m, _ in VENDOR_ENTRIES])
def test_a_vendor_entry_without_its_address_is_missing(tmp_path, monkeypatch, model, fields):
    _load(tmp_path, monkeypatch, f"printers:\n  - id: vendor-one\n    model: {model}\n")
    assert _level(rl.report("vendor-one"), "connection")["status"] == rl.MISSING


@pytest.mark.parametrize("model,section,key,value", [
    ("bambulab.a1", "bambu", "lan_host", "192.0.2.12"),
    ("prusa.mk4s", "prusa", "link_host", "mk4.local"),
    ("elegoo_sdcp.centauricarbon", "elegoo_sdcp", "host", "centauri.local"),
    ("flashforge_stock.ad5x", "flashforge_stock", "host", "stock.local"),
])
def test_a_legacy_vendor_section_address_counts_as_configured(
        tmp_path, monkeypatch, model, section, key, value):
    extra = "  lan_serial: 00M00A000000000\n" if section == "bambu" else ""
    _load(tmp_path, monkeypatch, f"printer:\n  model: {model}\n{section}:\n  {key}: {value}\n{extra}")
    pid = settings.default_printer_id()
    assert _level(rl.report(pid), "connection")["status"] == rl.UNKNOWN


def test_an_octoprint_address_counts_as_configured(tmp_path, monkeypatch):
    _load(tmp_path, monkeypatch, "printers:\n  - id: octo-one\n    model: octoprint.ender3\n"
          "    octoprint_url: http://octo.test:5000\n")
    assert _level(rl.report("octo-one"), "connection")["status"] == rl.UNKNOWN


def test_every_calibration_requirement_is_listed_with_the_repair_wording(monkeypatch):
    # A printer-owned (not tracked) requirement is not "unknown", and a second requirement is not
    # hidden behind the first: chat and the Web UI list each one as the repair preview does.
    from print_handy import printers
    from print_handy.printers import calibration_requirements as cr

    class TwoRequirements:
        calibration_requirements = (
            cr.CalibrationRequirement(key="owned", label="printer-owned calibration",
                                      enforcement=cr.NOT_TRACKED, basis=cr.BASIS_POLICY,
                                      source="the printer's own firmware", recovery="calibrate at the printer"),
            cr.CalibrationRequirement(key="second", label="second calibration", enforcement=cr.UNKNOWN,
                                      basis=cr.BASIS_NONE, source="none", recovery="measure it at the printer"))
    monkeypatch.setattr(printers, "get", lambda *a, **k: TwoRequirements())
    _write("snapmaker-u1", COMPLETE)
    rep = rl.report("snapmaker-u1")
    assert [c["key"] for c in rep["calibration_requirements"]] == ["owned", "second"]
    text = rl.format_text(rep)
    page = printers_page.render_readiness(rep)
    for line in ("printer-owned calibration; the printer's own firmware",
                 "second calibration unknown; measure it at the printer"):
        assert f"Calibration: {line}" in text
        assert printers_page._esc(f"Calibration: {line}") in page
    assert "printer-owned calibration unknown" not in text
    assert "printer-owned calibration unknown" not in page
    plan_text = hr.format_plan(hr.plan("snapmaker-u1", adapter=TwoRequirements()))
    assert "calibration: printer-owned calibration; the printer's own firmware" in plan_text
    assert "calibration: second calibration unknown; measure it at the printer" in plan_text
