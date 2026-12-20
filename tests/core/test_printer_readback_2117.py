"""Nozzle facts read from the printer's own Moonraker, and the one-tap refusal fix (#2117, phase 1).

Everything runs on temp files. Moonraker is a fake opener or a patched reader: no printer,
Moonraker or Spoolman is contacted. These are simulated results, not physical observations.
"""
import json

import pytest

from print_handy import settings
from print_handy.core import hardware_repair as hr
from print_handy.core import printer_state, slice_refusal
from print_handy.core.slice_refusal import SliceRefusal

U1_URL = "http://u1.test:7125"
AD5X_URL = "http://ad5x.test:7125"
SLOTS = {"1": {"spoolman_id": 11, "name": "White PLA", "material": "PLA", "hex": "FFFFFF"},
         "3": {"spoolman_id": 13, "name": "Black PLA", "material": "PLA", "hex": "161616"}}


@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    return tmp_path / "state"


@pytest.fixture
def roster(tmp_path, monkeypatch):
    """AD5X first (the default printer), then the U1: a fix must land on the U1, not the default."""
    config = tmp_path / "roster.yaml"
    config.write_text("printers:\n"
                      f"  - id: flashforge-ad5x\n    model: flashforge.ad5x\n    moonraker_url: {AD5X_URL}\n"
                      f"  - id: snapmaker-u1\n    model: snapmaker.u1\n    moonraker_url: {U1_URL}\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))


def _write(printer_id, data):
    path = printer_state.state_path(printer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def _opener(sizes, objects=None):
    """A fake Moonraker answering the object list and the extruder query."""
    names = objects if objects is not None else list(sizes)
    calls = []

    def opener(url):
        calls.append(url)
        if url.endswith("/printer/objects/list"):
            return {"result": {"objects": names + ["heater_bed", "toolhead", "extruder_stepper x"]}}
        assert "/printer/objects/query?" in url
        return {"result": {"status": {n: {"nozzle_diameter": s} for n, s in sizes.items()}}}
    opener.calls = calls
    return opener


def test_readback_returns_every_tool_in_order():
    sizes = {"extruder": 0.4, "extruder1": 0.4, "extruder2": 0.4, "extruder3": 0.4}
    opener = _opener(sizes, objects=["extruder3", "extruder", "extruder2", "extruder1"])
    read = hr.read_printer_nozzles(U1_URL, opener=opener)
    assert list(read) == ["extruder", "extruder1", "extruder2", "extruder3"]
    assert hr.printer_nozzle_diameter(read) == 0.4
    assert opener.calls[1].endswith("query?extruder&extruder1&extruder2&extruder3")


def test_mixed_tool_sizes_are_refused_not_recorded_as_one():
    with pytest.raises(hr.RepairError, match="different nozzle sizes"):
        hr.printer_nozzle_diameter({"extruder": 0.4, "extruder1": 0.6})


@pytest.mark.parametrize("value", [None, "0.4", 0, -0.4, float("nan"), True])
def test_an_unusable_reported_diameter_is_refused(value):
    with pytest.raises(hr.RepairError, match="no usable nozzle diameter"):
        hr.read_printer_nozzles(U1_URL, opener=_opener({"extruder": value}))


def test_an_unreachable_printer_is_refused_with_the_manual_option():
    def down(url):
        raise OSError("no route to host")
    with pytest.raises(hr.RepairError, match="did not answer.*--nozzle"):
        hr.read_printer_nozzles(U1_URL, opener=down)


def test_no_moonraker_address_or_no_extruder_is_refused():
    with pytest.raises(hr.RepairError, match="no Moonraker address"):
        hr.read_printer_nozzles("")
    with pytest.raises(hr.RepairError, match="no extruder"):
        hr.read_printer_nozzles(U1_URL, opener=_opener({}, objects=[]))


def test_readback_repair_records_source_printer_and_keeps_slots():
    path = _write("u1", {"filament_slots": SLOTS})
    result = hr.apply("u1", {"printer_nozzle_diameter_mm": 0.4})
    record = json.loads(path.read_text())
    assert result["applied"]
    assert record["nozzle"]["diameter_mm"] == 0.4
    assert record["fact_provenance"]["nozzle.diameter_mm"]["source"] == hr.SOURCE_PRINTER
    assert record["filament_slots"] == SLOTS
    assert printer_state.recorded_nozzle_diameter(record) == 0.4


def test_operator_and_printer_disagreeing_writes_nothing():
    path = _write("u1", {"filament_slots": SLOTS})
    before = path.read_bytes()
    with pytest.raises(hr.RepairError, match="disagrees"):
        hr.apply("u1", {"nozzle_diameter_mm": "0.6", "printer_nozzle_diameter_mm": 0.4})
    assert path.read_bytes() == before


def test_operator_and_printer_agreeing_is_accepted():
    _write("u1", {"filament_slots": SLOTS})
    result = hr.apply("u1", {"nozzle_diameter_mm": "0.4", "printer_nozzle_diameter_mm": 0.4})
    assert result["applied"]


def test_missing_nozzle_refusal_offers_the_printer_readback_fix():
    refusal = slice_refusal.missing_nozzle("no nozzle", printer_label="Snapmaker U1",
                                           moonraker_url=U1_URL)
    assert isinstance(refusal, SliceRefusal)
    assert refusal.fix == {"kind": "record_nozzle_from_printer", "moonraker_url": U1_URL}
    assert refusal.fix_label and "--from-printer" in refusal.next_step
    # The fix survives the heavy-worker boundary as data.
    assert slice_refusal.from_dict(refusal.as_dict()).fix == refusal.fix


def test_missing_nozzle_refusal_without_moonraker_only_explains():
    refusal = slice_refusal.missing_nozzle("no nozzle", printer_label="Some Printer")
    assert refusal.fix is None
    assert "repair" in refusal.next_step and "--nozzle" in refusal.next_step


def test_octoprint_nozzle_refusal_names_its_printer_without_moonraker_fix():
    from print_handy.core.orca_adapter import _resolve_slice_nozzle_diameter

    class Printer:
        label = "OctoPrint Ender-3"
        model = None

    view = {"printer": {"model": "octoprint.ender3"},
            "services": {"octoprint_url": "http://octo.test:5000"}}
    with pytest.raises(SliceRefusal) as refused:
        _resolve_slice_nozzle_diameter(
            {"filament_slots": SLOTS}, Printer(), view=view, printer_id="octo-one")

    assert "--printer octo-one" in refused.value.next_step
    assert "--nozzle <mm>" in refused.value.next_step
    assert "--from-printer" not in refused.value.next_step
    assert refused.value.fix is None


def test_orca_refusal_names_the_printer_moonraker_for_the_fix():
    from print_handy.core.orca_adapter import _recorded_nozzle_or_refuse

    class Printer:
        label = "Snapmaker U1"
        config = {"services": {"moonraker_url": U1_URL}}
    with pytest.raises(SliceRefusal) as refused:
        _recorded_nozzle_or_refuse({"filament_slots": SLOTS}, Printer())
    assert refused.value.fix["kind"] == "record_nozzle_from_printer"
    assert refused.value.fix["moonraker_url"] == U1_URL
    assert "no valid nozzle diameter" in str(refused.value)


def test_orca_refusal_names_the_real_printer_id_in_the_command(roster):
    # The command beside the one-tap fix names this printer, not a `<printer id>` placeholder.
    from print_handy.core.orca_adapter import _recorded_nozzle_or_refuse

    class Printer:
        label = "Snapmaker U1"
        config = {"services": {"moonraker_url": U1_URL}}
    with pytest.raises(SliceRefusal) as refused:
        _recorded_nozzle_or_refuse({"filament_slots": SLOTS}, Printer())
    assert "--printer snapmaker-u1 " in refused.value.next_step
    assert "<printer id>" not in refused.value.next_step
    assert refused.value.fix["moonraker_url"] == U1_URL


def test_the_fix_records_the_u1_by_its_address_and_leaves_the_default_printer(roster, monkeypatch):
    u1 = _write("snapmaker-u1", {"filament_slots": SLOTS})
    ad5x = _write("flashforge-ad5x", {"filament_slots": {"2": {"spoolman_id": 2}}})
    ad5x_before = ad5x.read_bytes()
    seen = []

    def fake_read(url, **kwargs):
        seen.append(url)
        return {"extruder": 0.4, "extruder1": 0.4, "extruder2": 0.4, "extruder3": 0.4}
    monkeypatch.setattr(hr, "read_printer_nozzles", fake_read)
    limits = {"x": [0, 271], "y": [0, 335], "z": [0, 270]}
    monkeypatch.setattr(hr, "read_printer_axis_limits", lambda url, **kwargs: limits)

    line = slice_refusal.apply_fix({"kind": "record_nozzle_from_printer", "moonraker_url": U1_URL})

    assert "0.4 mm" in line
    assert seen == [U1_URL]
    record = json.loads(u1.read_text())
    assert record["nozzle"]["diameter_mm"] == 0.4
    assert record["axis_limits_mm"] == limits
    assert record["filament_slots"] == SLOTS
    assert ad5x.read_bytes() == ad5x_before


def test_the_fix_does_not_overwrite_a_recorded_diameter_that_disagrees(roster, monkeypatch):
    u1 = _write("snapmaker-u1", {"filament_slots": SLOTS, "nozzle": {"diameter_mm": 0.6, "type": "brass"},
                                 "fact_provenance": {"nozzle.diameter_mm": {"source": "operator"}}})
    before = u1.read_bytes()
    monkeypatch.setattr(hr, "read_printer_nozzles", lambda url, **k: {"extruder": 0.4})
    monkeypatch.setattr(hr, "read_printer_axis_limits", lambda url, **k: {"x": [0, 271], "y": [0, 335], "z": [0, 270]})
    with pytest.raises(hr.RepairError, match="--replace"):
        slice_refusal.apply_fix({"kind": "record_nozzle_from_printer", "printer_id": "snapmaker-u1"})
    assert json.loads(u1.read_text())["nozzle"]["diameter_mm"] == 0.6
    assert u1.read_bytes() == before


def test_the_fix_records_the_nozzle_when_recorded_geometry_differs_from_settings(roster, monkeypatch):
    # Geometry recorded with no provenance disagrees with the U1's settings (270 mm): the settings
    # never override it, so the one-tap fix records the nozzle instead of refusing over bed_mm.
    u1 = _write("snapmaker-u1", {"filament_slots": SLOTS, "bed_mm": [300, 300], "max_print_height_mm": 300})
    monkeypatch.setattr(hr, "read_printer_nozzles", lambda url, **k: {"extruder": 0.4})
    monkeypatch.setattr(hr, "read_printer_axis_limits", lambda url, **k: {"x": [0, 271], "y": [0, 335], "z": [0, 270]})
    line = slice_refusal.apply_fix({"kind": "record_nozzle_from_printer", "printer_id": "snapmaker-u1"})
    assert "Recorded the 0.4 mm" in line
    record = json.loads(u1.read_text())
    assert record["nozzle"]["diameter_mm"] == 0.4
    assert record["bed_mm"] == [300, 300] and record["max_print_height_mm"] == 300
    assert record["filament_slots"] == SLOTS


def test_a_fix_for_an_unknown_address_is_refused(roster):
    with pytest.raises(ValueError, match="no single configured printer"):
        slice_refusal.apply_fix({"kind": "record_nozzle_from_printer", "moonraker_url": "http://nope.test:7125"})


def test_calibration_never_blocks_slicing_on_a_native_screen_printer():
    class NativeScreen:
        has_native_screen = True
    record = {"filament_slots": SLOTS, "nozzle": {"diameter_mm": 0.4, "type": "hardened_steel"},
              "bed_mm": [270, 270], "max_print_height_mm": 270}
    ready = hr.readiness(record, adapter=NativeScreen())
    assert ready["calibration"]["status"] == "unknown"
    assert ready["slice_ready"] and not ready["blocking"]


def test_cli_from_printer_records_the_readback_and_the_operator_type(roster, monkeypatch, capsys):
    u1 = _write("snapmaker-u1", {"filament_slots": SLOTS})
    monkeypatch.setattr(hr, "read_printer_nozzles",
                        lambda url, **k: {"extruder": 0.4, "extruder1": 0.4, "extruder2": 0.4, "extruder3": 0.4})
    monkeypatch.setattr(hr, "read_printer_axis_limits",
                        lambda url, **k: {"x": [0, 271], "y": [0, 335], "z": [0, 270]})
    code = hr.main(["--printer", "snapmaker-u1", "--from-printer", "--nozzle-type", "hardened_steel", "--apply"])
    out = capsys.readouterr().out
    record = json.loads(u1.read_text())
    assert "Printer reports: extruder 0.4 mm" in out
    assert record["nozzle"] == {"diameter_mm": 0.4, "type": "hardened_steel"}
    assert record["fact_provenance"]["nozzle.diameter_mm"]["source"] == hr.SOURCE_PRINTER
    assert record["fact_provenance"]["nozzle.type"]["source"] == hr.SOURCE_OPERATOR
    assert record["axis_limits_mm"] == {"x": [0, 271], "y": [0, 335], "z": [0, 270]}
    assert record["fact_provenance"]["axis_limits_mm"]["source"] == hr.SOURCE_PRINTER
    assert record["filament_slots"] == SLOTS
    assert code in (0, 2)  # 2 only when geometry the settings lack is still missing


def test_cli_from_printer_refuses_mixed_sizes_and_writes_nothing(roster, monkeypatch, capsys):
    u1 = _write("snapmaker-u1", {"filament_slots": SLOTS})
    before = u1.read_bytes()
    monkeypatch.setattr(hr, "read_printer_nozzles", lambda url, **k: {"extruder": 0.4, "extruder1": 0.6})
    code = hr.main(["--printer", "snapmaker-u1", "--from-printer", "--apply"])
    assert code == 2
    assert "different nozzle sizes" in capsys.readouterr().err
    assert u1.read_bytes() == before
