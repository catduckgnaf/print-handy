import json

from print_handy import settings
from print_handy.core import printer_state, readiness_levels


def test_readiness_names_missing_u1_start_record_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "state"))
    config = tmp_path / "roster.yaml"
    config.write_text(
        "printers:\n  - id: snapmaker-u1\n    model: snapmaker.u1\n"
        "    moonraker_url: http://u1.test:7125\n"
    )
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))
    path = printer_state.state_path("snapmaker-u1")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "nozzle": {"diameter_mm": 0.4, "type": "brass"},
        "bed_mm": [270, 270], "max_print_height_mm": 270, "filament_slots": {},
    }))

    report = readiness_levels.report("snapmaker-u1")
    missing = {fact["key"] for fact in report["facts"] if fact["status"] == "missing"}
    assert missing == {"moonraker_url", "axis_limits_mm"}
