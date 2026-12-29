"""Audit evidence for OpenCreator 0.0.7.4 through 0.0.7.6.

Release notes state 0.0.7.5 and 0.0.7.6 retain the 0.0.7.4 MCU firmware;
their changes are host runtime and HelixScreen installation/update behavior.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CAPTURE = ROOT / "tests" / "fixtures" / "opencreator" / "releases.json"


def test_release_fixture_has_exact_order_versions_and_tags():
    evidence = json.loads(CAPTURE.read_text(encoding="utf-8"))
    assert [item["tag"] for item in evidence["releases"]] == ["0.0.7.4", "0.0.7.5", "0.0.7.6", "0.1.0", "0.1.9", "0.2.0"]
    assert [item["tag_commit"] for item in evidence["releases"]] == [
        "d3e9125a4f45a2ab832abf478d254bd9b43780fb",
        "08ee1668ac3e60d8ae296005330596c69467a600",
        "30d58984465bb55c61b437865b9e4b794cc4b666",
        "45723831d5b2225e41a9160ad682da682c18f031",
        "67c29e7e03f96aada9b72ea8ebd686404b59578f",
        "587a5870ebc811fcdd9c2942b5fc774eef1a2b70",
    ]
    # Full 40-hex commit ids: the 0.1.0 entry was once recorded truncated.
    assert all(len(item["tag_commit"]) == 40 for item in evidence["releases"])
    assert all(item["url"].endswith("/tag/" + item["tag"]) for item in evidence["releases"])


def test_release_0_1_9_audit_records_unchanged_contracts_and_the_auth_change():
    """0.1.1 to 0.1.9 (#2071): the start synthesis, toolchanger and power-loss
    status, Misc switches and AFC objects are unchanged; Moonraker's trusted
    clients narrowed to private ranges in 0.1.8 and the docs say so."""
    evidence = json.loads(CAPTURE.read_text(encoding="utf-8"))
    release = next(item for item in evidence["releases"] if item["tag"] == "0.1.9")
    assert release["opencreator_fs_tag_commit"] == "48e0798cff54e20efd0fd8b7cc9ad25071965516"
    assert "virtual_sdcard C5_PRINT_START synthesis" in release["unchanged_contracts"]
    assert "creator5_toolchanger get_status" in release["unchanged_contracts"]
    assert "power_loss_recovery get_status" in release["unchanged_contracts"]
    page = (ROOT / "docs" / "OPENCREATOR.md").read_text(encoding="utf-8")
    assert "0.0.0.0/0" in page and "100.64.0.0/10" in page and "enable_api_key" in page
    audit = (ROOT / "docs" / "OPENCREATOR-0.0.7.6-AUDIT.md").read_text(encoding="utf-8")
    assert "## OpenCreator 0.1.1 through 0.1.9 addendum" in audit
    assert "FLOW_CALIBRATION=" in audit  # 0.1.11's flow switch change is flagged for the next audit


def test_release_0_2_0_audit_records_what_changed_for_print_handy():
    """0.1.10 to 0.2.1 (#2368): the synthesized start gained PRINT_TEMPn,
    flow calibration is ignored at print start, and hotends default to PID."""
    evidence = json.loads(CAPTURE.read_text(encoding="utf-8"))
    release = evidence["releases"][-1]
    assert release["tag"] == "0.2.0"
    assert release["kalico_compare"] == "a55a2a146...f0665968f"
    assert any("PRINT_TEMPn" in item for item in release["changed_contracts"])
    assert any("FLOW_CALIBRATION" in item for item in release["changed_contracts"])
    assert "power_loss_recovery get_status" in release["unchanged_contracts"]
    page = (ROOT / "docs" / "OPENCREATOR.md").read_text(encoding="utf-8")
    assert "has no effect on OpenCreator 0.1.11" in page
    assert "All four hotends on OpenCreator run Kalico's MPC" not in page
    for switch in ("dock_on_cancel", "runout_delay", "gentle_toolchange", "purge_wipe", "park_carriage_on_end"):
        assert f"| `{switch}` |" in page
    audit = (ROOT / "docs" / "OPENCREATOR-0.0.7.6-AUDIT.md").read_text(encoding="utf-8")
    assert "## OpenCreator 0.1.10 through 0.2.1 addendum" in audit


def test_versions_75_and_76_do_not_claim_mcu_contract_changes():
    evidence = json.loads(CAPTURE.read_text(encoding="utf-8"))
    assert evidence["releases"][1]["mcu_firmware"] == "Kalico 7ce49713 (unchanged from 0.0.7.4)"
    assert evidence["releases"][2]["mcu_firmware"] == "Kalico 7ce49713 (unchanged from 0.0.7.4 and 0.0.7.5)"
    assert "network time at boot" in evidence["releases"][1]["scope"]
    assert "HelixScreen updater beta channel" in evidence["releases"][2]["scope"]
    assert evidence["audit"]["hardware_unverified"]


def test_audit_does_not_treat_upstream_runout_report_as_ph_verified_behavior():
    evidence = json.loads(CAPTURE.read_text(encoding="utf-8"))
    assert "AFC and ACE runout failover and dock temperatures" in evidence["audit"]["hardware_unverified"]
    assert "Print Handy runout alert behavior during a physical print" in evidence["audit"]["hardware_unverified"]
    assert "No Print Handy contract change established" in evidence["audit"]["conclusion"]


def test_baseline_matches_last_fixture_tag_and_audit_names_it():
    import tomllib

    evidence = json.loads(CAPTURE.read_text(encoding="utf-8"))
    last_tag = evidence["releases"][-1]["tag"]
    baselines = tomllib.loads((ROOT / "docs" / "firmware-baselines.toml").read_text(encoding="utf-8"))
    entries = [v for v in baselines.values() if isinstance(v, list)]
    opencreator = [e for group in entries for e in group if isinstance(e, dict) and e.get("name") == "OpenCreator"]
    assert len(opencreator) == 1
    assert opencreator[0]["baseline"] == last_tag
    audit = (ROOT / "docs" / "OPENCREATOR-0.0.7.6-AUDIT.md").read_text(encoding="utf-8")
    assert last_tag in audit
