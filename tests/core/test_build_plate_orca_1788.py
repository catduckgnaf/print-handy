"""Plate -> Orca bed type mapping and the Web UI printer editor field (#1788)."""

from print_handy.core import build_plate
from print_handy.webui import printer_settings


def test_every_plate_has_an_orca_bed_type_and_its_own_temperature_key():
    assert set(build_plate.ORCA_BED_TYPES) == set(build_plate.PLATES)
    keys = [key for _bed, key in build_plate.ORCA_BED_TYPES.values()]
    assert len(set(keys)) == len(keys)
    assert build_plate.orca_bed_type("smooth_pei") == ("High Temp Plate", "hot_plate_temp")
    assert build_plate.orca_bed_type("textured_pei")[0] == "Textured PEI Plate"


def test_unset_or_unknown_maps_to_nothing():
    assert build_plate.orca_bed_type(None) is None
    assert build_plate.orca_bed_type("") is None
    assert build_plate.plate_from_config({}) is None
    assert build_plate.plate_from_config({"printer": {"build_plate": ""}}) is None
    assert build_plate.plate_from_config({"printer": {"build_plate": "nonsense"}}) is None
    assert build_plate.plate_from_config({"printer": {"build_plate": "Textured"}}) == "textured_pei"


def test_editor_offers_unknown_and_every_plate():
    assert "build_plate" in __import__("print_handy.webui.config", fromlist=["x"]).ENTRY_EDITABLE_KEYS
    row = printer_settings._entry_row.__globals__["Row"]
    from print_handy.webui import catalog
    field = catalog.field_by_id("printer.build_plate")
    assert field is not None
    assert field.kind == "picker" and field.choices[0] == ""
    assert set(field.choices[1:]) == set(build_plate.PLATES)
    assert printer_settings._choice_label(row("entry.build_plate", "Build plate", "picker"), "smooth_pei") == "smooth PEI"
    assert printer_settings._choice_label(row("entry.build_plate", "Build plate", "picker"), "") == "Unknown (not set)"


def test_glacier_temperature_overrides_spoolman_only_for_its_printer():
    from print_handy.core import printer_state

    spool = {"settings_extruder_temp": 205, "settings_bed_temp": 70}
    glacier = {"printer": {"build_plate": "cryogrip_glacier"}}
    ad5x = {"printer": {"build_plate": "smooth_pei"}}
    for material, want in (("PLA", 50), ("PETG", 67)):
        family, targets, sources = printer_state.resolve_material_temperatures(material, spool, glacier)
        assert targets["bed"] == want
        assert sources["bed"] == "BIQU CryoGrip Pro Glacier plate"
        assert targets["nozzle"] == 205
        assert 45 <= targets["bed"] <= 55 if family == "PLA" else 60 <= targets["bed"] <= 75
        _family, other, other_sources = printer_state.resolve_material_temperatures(material, spool, ad5x)
        assert other["bed"] == 70
        assert other_sources["bed"] == "Spoolman filament"
