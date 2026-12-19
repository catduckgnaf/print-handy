"""Plate -> Orca bed type mapping and the Web UI printer editor field (#1788)."""

from print_handy.core import build_plate
from print_handy.webui import printer_settings


def test_every_plate_has_an_orca_bed_type_and_its_own_temperature_key():
    assert set(build_plate.ORCA_BED_TYPES) == set(build_plate.PLATES)
    keys = [key for _bed, key in build_plate.ORCA_BED_TYPES.values()]
    assert set(keys) == {"hot_plate_temp", "textured_plate_temp", "eng_plate_temp", "cool_plate_temp"}
    assert build_plate.orca_bed_type("smooth_pei") == ("High Temp Plate", "hot_plate_temp")
    assert build_plate.orca_bed_type("cryogrip_glacier") == ("Cool Plate", "cool_plate_temp")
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


def test_resolver_uses_current_plate_when_config_is_omitted(monkeypatch):
    from print_handy import settings
    from print_handy.core import printer_state

    monkeypatch.setattr(settings, "current", lambda: {"printer": {"build_plate": "cryogrip_glacier"}})
    _family, targets, sources = printer_state.resolve_material_temperatures(
        "PLA", {"settings_bed_temp": 70})
    assert targets["bed"] == 50
    assert sources["bed"] == "BIQU CryoGrip Pro Glacier plate"


def test_glacier_plate_is_used_for_the_printer_named_by_stored_slice_state(monkeypatch):
    from print_handy import settings
    from print_handy.core import printer_state

    monkeypatch.setattr(settings, "current", lambda: {"printer": {"build_plate": "smooth_pei"}})
    monkeypatch.setattr(settings, "view_for", lambda printer_id: {
        "printer": {"build_plate": "cryogrip_glacier"}
    } if printer_id == "u1" else {"printer": {"build_plate": "smooth_pei"}})
    state = {
        "printer_id": "u1",
        "spool": {"material": "PLA", "spoolman_id": 11},
        "temps_c": {"nozzle": 210, "bed": 70},
        "temperature_resolution": {"material": "PLA", "spoolman_id": 11,
                                    "layer_temperatures": {"nozzle": 210, "bed": 70, "bed_initial_layer": 85},
                                    "sources": {"nozzle": "Spoolman filament", "bed": "Spoolman filament"}},
    }

    targets, resolution = printer_state.slice_temperatures(state)
    assert targets == {"nozzle": 210, "bed": 50}
    assert resolution["layer_temperatures"]["bed"] == 50
    assert resolution["layer_temperatures"]["bed_initial_layer"] == 50
    assert resolution["sources"]["bed"] == "BIQU CryoGrip Pro Glacier plate"


def test_fresh_slice_resolution_uses_the_job_printer_plate(monkeypatch):
    from print_handy import settings
    from print_handy.core import printer_state

    monkeypatch.setattr(settings, "current", lambda: {"printer": {"build_plate": "smooth_pei"}})
    monkeypatch.setattr(settings, "view_for", lambda printer_id: {
        "printer": {"build_plate": "cryogrip_glacier"}
    } if printer_id == "u1" else {"printer": {"build_plate": "smooth_pei"}})
    for material, target in (("PLA", 50), ("PETG", 67)):
        state = {
            "printer_id": "u1",
            "spool": {"material": material, "spoolman_id": 11},
            "temps_c": {"nozzle": 215, "bed": 60},
            "temperature_resolution": {"material": "other", "spoolman_id": 10},
        }

        targets, resolution = printer_state.slice_temperatures(state)
        assert targets["bed"] == target
        assert resolution["layer_temperatures"]["bed"] == target
        assert resolution["sources"]["bed"] == "BIQU CryoGrip Pro Glacier plate"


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


def test_cool_plate_prints_pla_and_tpu_at_orcas_cool_plate_targets(monkeypatch):
    # 2026-12-19, Snapmaker U1: the cool plate printed PLA at the spool's 60 °C.
    from print_handy import settings
    from print_handy.core import printer_state

    monkeypatch.setattr(settings, "current", lambda: {"printer": {"build_plate": "cool_plate"}})
    _family, targets, sources = printer_state.resolve_material_temperatures(
        "PLA", {"settings_bed_temp": 60})
    assert targets["bed"] == 35
    assert sources["bed"] == "cool plate"
    _family, targets, _sources = printer_state.resolve_material_temperatures("TPU", {})
    assert targets["bed"] == 30
    assert build_plate.material_bed_temperature("cool_plate", "PETG") is None


def test_petg_and_abs_on_the_cool_plate_warn():
    lines = build_plate.warnings(["PETG", "ABS", "PLA"], "cool_plate")
    assert len(lines) == 2
    assert lines[0].startswith("PETG is not made for the cool plate")
    assert lines[1].startswith("ABS is not made for the cool plate")
