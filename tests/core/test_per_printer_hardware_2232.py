"""Per-printer hardware configuration, precedence, isolation, and Web UI editor (#2232)."""
from __future__ import annotations

import http.client
import json
import subprocess
import threading
from pathlib import Path
from urllib.parse import urlencode

import pytest

from print_handy import printers, settings
from print_handy.core import build_plate, hardware, heater_ceiling, nozzle, orca_adapter, printer_state
from print_handy.launch import preheat
from print_handy.runtime import discord_print_summary
from print_handy.webui import dashboard, server

TWO_PRINTERS_YAML = """
material_temps:
  PLA:
    nozzle: 210
    bed: 60
  PETG:
    nozzle: 240
    bed: 80
printers:
  - id: u1
    model: snapmaker.u1
    name: Workshop U1
    moonraker_url: http://u1.invalid:7125
    build_plate: cryogrip_glacier
    plate_temps:
      PLA: 47
      PETG: 65
    nozzle_type: hardened_steel
    nozzle_diameter_mm: 0.4
    tool_count: 4
    bed_mm: [260, 260]
    max_print_height_mm: 260
    material_temps:
      PLA:
        nozzle: 222
        bed: 49
  - id: ad5x
    model: flashforge.ad5x
    name: Bench AD5X
    moonraker_url: http://ad5x.invalid:7125
    build_plate: textured_pei
    plate_temps:
      PLA: 58
    nozzle_type: stainless_steel
    nozzle_diameter_mm: 0.6
    bed_mm: [210, 210]
    max_print_height_mm: 200
"""


def _load(tmp_path: Path, text: str, environ: dict | None = None):
    local = tmp_path / "local.yaml"
    local.write_text(text, encoding="utf-8")
    return settings.load(local=local, environ=environ or {})


def _write_box_stl(path: Path) -> Path:
    path.write_text(
        "solid box\n"
        "  facet normal 0 0 1\n"
        "    outer loop\n"
        "      vertex 0 0 0\n"
        "      vertex 20 0 0\n"
        "      vertex 20 20 10\n"
        "    endloop\n"
        "  endfacet\n"
        "endsolid box\n",
        encoding="utf-8",
    )
    return path


# ------------------------------------------------------------------ settings & isolation


def test_two_printer_views_isolate_hardware_and_material_temps(tmp_path):
    data = _load(tmp_path, TWO_PRINTERS_YAML)
    u1 = settings.view_for("u1", data)
    ad5x = settings.view_for("ad5x", data)

    assert u1["printer"]["build_plate"] == "cryogrip_glacier"
    assert u1["printer"]["plate_temps"] == {"PLA": 47, "PETG": 65}
    assert u1["printer"]["nozzle_type"] == "hardened_steel"
    assert u1["printer"]["nozzle_diameter_mm"] == 0.4
    assert u1["printer"]["bed_mm"] == [260.0, 260.0]
    assert u1["material_temps"]["PLA"] == {"nozzle": 222, "bed": 49}
    assert u1["material_temps"]["PETG"] == {"nozzle": 240, "bed": 80}

    assert ad5x["printer"]["build_plate"] == "textured_pei"
    assert ad5x["printer"]["plate_temps"] == {"PLA": 58}
    assert ad5x["printer"]["nozzle_type"] == "stainless_steel"
    assert ad5x["printer"]["nozzle_diameter_mm"] == 0.6
    assert ad5x["printer"]["bed_mm"] == [210.0, 210.0]
    assert ad5x["printer"]["max_print_height_mm"] == 200.0
    # Default printer's per-entry material_temps must not leak into ad5x.
    assert ad5x["material_temps"]["PLA"] == {"nozzle": 210, "bed": 60}


def test_entry_geometry_limits_enforced_for_named_models_and_open_for_generic(tmp_path):
    with pytest.raises(settings.SettingsError, match=r"bed_mm.*exceeds model"):
        _load(tmp_path, """
printers:
  - id: ad5x
    model: flashforge.ad5x
    moonraker_url: http://ad5x.invalid:7125
    bed_mm: [300, 300]
""")
    with pytest.raises(settings.SettingsError, match=r"max_print_height_mm.*exceeds model"):
        _load(tmp_path, """
printers:
  - id: ad5x
    model: flashforge.ad5x
    moonraker_url: http://ad5x.invalid:7125
    max_print_height_mm: 250
""")
    generic = _load(tmp_path, """
printers:
  - id: custom
    model: klipper.generic
    moonraker_url: http://custom.invalid:7125
    bed_mm: [350, 350]
    max_print_height_mm: 400
""")
    assert settings.view_for("custom", generic)["printer"]["bed_mm"] == [350.0, 350.0]


def test_toolheads_validation_and_env_override_for_nozzle_diameter(tmp_path):
    data = _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
    toolheads:
      - nozzle_type: hardened_steel
        nozzle_diameter_mm: 0.4
      - nozzle_type: stainless_steel
        nozzle_diameter_mm: 0.4
  - id: ad5x
    model: flashforge.ad5x
    moonraker_url: http://ad5x.invalid:7125
""", environ={"PRINT_HANDY__PRINTERS__AD5X__NOZZLE_DIAMETER_MM": "0.6"})
    assert settings.view_for("ad5x", data)["printer"]["nozzle_diameter_mm"] == 0.6
    assert settings.view_for("u1", data)["printer"]["toolheads"][1]["nozzle_type"] == "stainless_steel"

    with pytest.raises(settings.SettingsError, match="multi-tool"):
        _load(tmp_path, """
printers:
  - id: ad5x
    model: flashforge.ad5x
    moonraker_url: http://ad5x.invalid:7125
    toolheads:
      - nozzle_type: hardened_steel
""")
    with pytest.raises(settings.SettingsError, match="tool_count"):
        _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
    tool_count: 2
    toolheads:
      - nozzle_type: hardened_steel
      - nozzle_type: hardened_steel
      - nozzle_type: stainless_steel
""")
    with pytest.raises(settings.SettingsError, match="mapping table"):
        _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
""", environ={"PRINT_HANDY__PRINTERS__U1__PLATE_TEMPS": "PLA=50"})


# ------------------------------------------------------------------ precedence & fallback


def test_precedence_entry_over_record_over_model_default_without_silent_guess(tmp_path):
    data = _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
  - id: u1-explicit
    model: snapmaker.u1
    moonraker_url: http://u1b.invalid:7125
    nozzle_type: hardened_steel
    nozzle_diameter_mm: 0.4
""")
    u1_default = settings.view_for("u1", data)
    u1_explicit = settings.view_for("u1-explicit", data)

    # No entry config and no record -> U1 model default (stainless_steel), NOT hardened_steel.
    nt, src = hardware.resolve_nozzle_type(u1_default, {})
    assert (nt, src) == ("stainless_steel", hardware.SOURCE_MODEL_DEFAULT)

    # Hardware record beats model default.
    nt, src = hardware.resolve_nozzle_type(u1_default, {"nozzle": {"type": "hardened_steel", "diameter_mm": 0.4}})
    assert (nt, src) == ("hardened_steel", hardware.SOURCE_HARDWARE_RECORD)

    # Entry config beats hardware record.
    nt, src = hardware.resolve_nozzle_type(u1_explicit, {"nozzle": {"type": "stainless_steel", "diameter_mm": 0.4}})
    assert (nt, src) == ("hardened_steel", hardware.SOURCE_ENTRY_CONFIG)
    dia, dsrc = hardware.resolve_nozzle_diameter(u1_explicit, {"nozzle": {"diameter_mm": 0.6}}, allow_model_default=False)
    assert (dia, dsrc) == (0.4, hardware.SOURCE_ENTRY_CONFIG)

    # Unknown printer view with no model or record raises instead of guessing hardened_steel.
    with pytest.raises(nozzle.NozzleError):
        hardware.resolve_nozzle_type({}, {})


def test_no_printer_id_never_inherits_default_printer_hardware(tmp_path, monkeypatch):
    data = _load(tmp_path, TWO_PRINTERS_YAML)
    monkeypatch.setattr(settings, "current", lambda: settings.view_for("u1", data))
    monkeypatch.setattr(settings, "view_for", lambda pid, d=None: settings.view_for(pid, d or data))

    _family, targets, sources = printer_state.resolve_material_temperatures("PLA", {})
    assert targets == {"nozzle": 210, "bed": 60}
    assert sources == {"nozzle": "material default", "bed": "material default"}

    slice_t, slice_res = printer_state.slice_temperatures(
        {"spool": {"material": "PLA", "spoolman_id": 1}},
        printer_model="flashforge.ad5x",
    )
    assert slice_t["bed"] == 60
    assert slice_res["sources"]["bed"] != "BIQU CryoGrip Pro Glacier plate (configured)"

    assert build_plate.plate_for(None) is None
    assert preheat.bed_target_c(["PLA"], None) == 60.0

    class _BareAdapter:
        model = None
        config = None

    assert heater_ceiling.nozzle_type({}, None) == "brass"
    assert heater_ceiling.ceiling(_BareAdapter(), "nozzle") == nozzle._nozzle_type_defaults()["brass"]["max_temperature_c"]


# ------------------------------------------------------------------ slice, preheat, ceiling, dashboard


def test_slice_job_uses_each_printers_hardware_and_reports_fallback_source(tmp_path, monkeypatch, capsys):
    data = _load(tmp_path, """
printers:
  - id: u1
    model: snapmaker.u1
    moonraker_url: http://u1.invalid:7125
    build_plate: cryogrip_glacier
    plate_temps:
      PLA: 48
    bed_mm: [260, 260]
    max_print_height_mm: 260
  - id: ad5x
    model: flashforge.ad5x
    moonraker_url: http://ad5x.invalid:7125
    build_plate: textured_pei
    plate_temps:
      PLA: 58
    nozzle_type: hardened_steel
    nozzle_diameter_mm: 0.4
    bed_mm: [210, 210]
""")
    old_override = settings._override
    settings.set_override(data)
    try:
        src = _write_box_stl(tmp_path / "box.stl")
        monkeypatch.setattr(orca_adapter, "_orca_command", lambda: ["fake-orca"])
        monkeypatch.setattr(orca_adapter, "ORCA_COMMAND", ["fake-orca"])

        def fake_run(cmd, **_kwargs):
            out_path = Path(cmd[cmd.index("--outputdir") + 1]) / "plate_1.gcode"
            out_path.write_text("; HEADER_BLOCK_START\nG28\nM104 S215\nM140 S48\nG1 X10 Y10 Z0.2 E1\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(orca_adapter, "_run_slicer", fake_run)
        monkeypatch.setattr(orca_adapter, "post_slice", lambda *_a, **_kw: type("G", (), {"status": "ok", "blocked": [], "warnings": [], "effective_settings": {}})())

        u1_view = settings.view_for("u1", data)
        u1_adapter = printers.get("snapmaker.u1", u1_view)
        u1_out = tmp_path / "out_u1"
        u1_meta = orca_adapter.slice_job(
            src, {"spool": {"material": "PLA", "density": 1.24, "spoolman_id": 1}, "nozzle": {"diameter_mm": 0.4}},
            u1_out, adapter=u1_adapter, printer_id="u1",
        )
        u1_machine = json.loads((u1_out / "machine.json").read_text())
        u1_process = json.loads((u1_out / "process.json").read_text())
        u1_filament = json.loads((u1_out / "filament.json").read_text())
        assert u1_machine["nozzle_type"] == "stainless_steel"  # model default, not silent hardened_steel
        assert u1_machine["printable_area"] == ["0x0", "260x0", "260x260", "0x260"]
        assert u1_process["curr_bed_type"] == "Cool Plate"
        assert u1_filament["cool_plate_temp"] == ["48"]
        assert u1_meta["hardware_resolution"]["nozzle_type_source"] == "model default"
        assert "model default" in capsys.readouterr().out
        prep_lines = discord_print_summary.preparation_hardware_details({"provenance": u1_meta}, "plate_1.gcode")
        assert prep_lines and "model default" in prep_lines[0]

        ad5x_view = settings.view_for("ad5x", data)
        ad5x_adapter = printers.get("flashforge.ad5x", ad5x_view)
        ad5x_out = tmp_path / "out_ad5x"
        ad5x_meta = orca_adapter.slice_job(
            src, {"spool": {"material": "PLA", "density": 1.24, "spoolman_id": 2}},
            ad5x_out, adapter=ad5x_adapter, printer_id="ad5x",
        )
        ad5x_machine = json.loads((ad5x_out / "machine.json").read_text())
        ad5x_process = json.loads((ad5x_out / "process.json").read_text())
        ad5x_filament = json.loads((ad5x_out / "filament.json").read_text())
        assert ad5x_machine["nozzle_type"] == "hardened_steel"
        assert ad5x_machine["printable_area"] == ["0x0", "210x0", "210x210", "0x210"]
        assert ad5x_process["curr_bed_type"] == "Textured PEI Plate"
        assert ad5x_filament["textured_plate_temp"] == ["58"]
        assert ad5x_meta["hardware_resolution"]["nozzle_type_source"] == "entry config"
        assert discord_print_summary.preparation_hardware_details({"provenance": ad5x_meta}, "plate_1.gcode") == []
    finally:
        settings.set_override(old_override)


def test_preheat_heater_ceiling_and_dashboard_use_per_printer_views(tmp_path):
    data = _load(tmp_path, TWO_PRINTERS_YAML)
    u1_view = settings.view_for("u1", data)
    ad5x_view = settings.view_for("ad5x", data)

    assert preheat.bed_target_c(["PLA"], u1_view) == 47.0
    assert preheat.bed_target_c(["PLA"], ad5x_view) == 58.0

    u1_adapter = printers.get("snapmaker.u1", u1_view)
    ad5x_adapter = printers.get("flashforge.ad5x", ad5x_view)
    assert heater_ceiling.nozzle_type({}, u1_view, model=u1_adapter.model) == "hardened_steel"
    assert heater_ceiling.nozzle_type({}, ad5x_view, model=ad5x_adapter.model) == "stainless_steel"

    u1_facts = dashboard.hardware_facts(u1_view, {})
    ad5x_facts = dashboard.hardware_facts(ad5x_view, {})
    assert u1_facts["type"] == "hardened_steel"
    assert u1_facts["build_plate"] == "cryogrip_glacier"
    assert next(m for m in u1_facts["materials"] if m["family"] == "PLA")["bed_c"] == 47.0
    assert ad5x_facts["type"] == "stainless_steel"
    assert ad5x_facts["diameter_mm"] == 0.6
    assert next(m for m in ad5x_facts["materials"] if m["family"] == "PLA")["bed_c"] == 58.0


# ------------------------------------------------------------------ Web UI printer editor


def test_webui_printer_settings_hardware_round_trip(tmp_path):
    local = tmp_path / "local.yaml"
    local.write_text(
        f"paths:\n  state_home: {tmp_path}/state\n"
        "webui:\n  enabled: true\n  port: 8765\n"
        + TWO_PRINTERS_YAML,
        encoding="utf-8",
    )
    environ = {"PRINT_HANDY_CONFIG": str(local)}
    data = settings.load(local=local, environ=environ)
    httpd = server.make_server(data, environ=environ, port=0, snapshot_func=lambda: {"ok": True})
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        port = httpd.server_address[1]

        def req(method, path, body=None, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                resp = conn.getresponse()
                return resp.status, resp.read().decode()
            finally:
                conn.close()

        code, body = req("GET", "/printer-settings?printer=ad5x")
        assert code == 200
        assert 'name="entry.nozzle_type"' in body
        assert 'name="entry.nozzle_diameter_mm"' in body
        assert 'value="0.25"' in body and 'value="0.8"' in body
        assert 'name="entry.plate_temps.PLA"' in body
        assert "1 (single-tool model)" in body

        import re
        csrf = re.search(r'<input type="hidden" name="_csrf" value="([^"]*)"', body).group(1)

        # Invalid bed size exceeding AD5X model limit is refused and leaves file unchanged.
        before = local.read_bytes()
        code, body = req("POST", "/printer-settings", body=urlencode([
            ("_csrf", csrf), ("printer", "ad5x"),
            ("entry.bed_mm_x", "350"), ("entry.bed_mm_y", "350"),
        ]), headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert code == 400
        assert "exceeds model" in body
        assert local.read_bytes() == before

        # Valid hardware save round-trips cleanly through settings.load().
        code, body = req("POST", "/printer-settings", body=urlencode([
            ("_csrf", csrf), ("printer", "ad5x"),
            ("entry.build_plate", "smooth_pei"),
            ("entry.nozzle_type", "hardened_steel"),
            ("entry.nozzle_diameter_mm", "0.8"),
            ("entry.bed_mm_x", "200"), ("entry.bed_mm_y", "200"),
            ("entry.max_print_height_mm", "190"),
            ("entry.plate_temps.PLA", "55"),
        ]), headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert code == 200, body
        assert "Saved" in body

        reloaded = settings.view_for("ad5x", settings.load(local=local, environ=environ))
        assert reloaded["printer"]["build_plate"] == "smooth_pei"
        assert reloaded["printer"]["nozzle_type"] == "hardened_steel"
        assert reloaded["printer"]["nozzle_diameter_mm"] == 0.8
        assert reloaded["printer"]["bed_mm"] == [200.0, 200.0]
        assert reloaded["printer"]["max_print_height_mm"] == 190.0
        assert reloaded["printer"]["plate_temps"] == {"PLA": 55}
    finally:
        httpd.shutdown()
        httpd.server_close()
