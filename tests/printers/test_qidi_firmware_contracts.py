"""Offline contract tests for QIDI firmware releases audited in #1906, #2068 and #2069."""
import json
import tomllib
from pathlib import Path

import pytest

from print_handy import printers
from print_handy.runtime import spool_sync

BASELINES = Path(__file__).resolve().parents[2] / "docs" / "firmware-baselines.toml"
CONTRACTS = json.loads(Path(__file__).with_name("qidi_firmware_contracts.json").read_text(encoding="utf-8"))
MODELS = {
    "QIDI Q1 Pro 6.1.1": "qidi.q1pro",
    "QIDI X-Plus 4 2.1.1": "qidi.xplus4",
    "QIDI Q1 Pro 6.1.3": "qidi.q1pro",
    "QIDI X-Plus 4 2.1.3": "qidi.xplus4",
}
RELEASED = {
    "QIDI Q1 Pro 6.1.1": "2026-11-18",
    "QIDI X-Plus 4 2.1.1": "2026-11-18",
    "QIDI Q1 Pro 6.1.3": "2026-12-03",
    "QIDI X-Plus 4 2.1.3": "2026-12-03",
}
RESTRICTION_FIELDS = (
    "config_replaced",
    "recalibration_required",
    "fluidd_filament_management_supported",
    "box_settings_interface",
    "fluidd_box_settings_writes_allowed",
)


@pytest.mark.parametrize("release,model_key", MODELS.items())
def test_qidi_fixture_records_fluidd_filament_management_restriction(release, model_key):
    """Fixture self-check: the recorded flags are internally consistent.

    This reads only the JSON fixture. It does not verify the upstream release
    notes or the adapter; the adapter contract is covered by
    test_qidi_adapter_refuses_fluidd_slot_writes.
    """
    contract = CONTRACTS[release]
    assert contract["fluidd_filament_management_supported"] is False
    assert contract["fluidd_box_settings_writes_allowed"] is False
    assert contract["box_settings_interface"] == "QIDI Studio"
    assert contract["config_replaced"] is True
    assert contract["recalibration_required"] is True
    if release == "QIDI X-Plus 4 2.1.1":
        assert "New BOX firmware supported" in contract["notes"]


@pytest.mark.parametrize("release,model_key", MODELS.items())
def test_qidi_adapter_refuses_fluidd_slot_writes(release, model_key, monkeypatch):
    adapter = printers.get(model_key)
    refusal = adapter.lane_data_write_refusal
    assert "does not support Fluidd filament management" in refusal
    assert "QIDI Studio" in refusal
    assert adapter.screen_command(1, "PLA", "FFFFFF") is None

    calls = []
    monkeypatch.setattr(spool_sync, "_lane_write_adapter", lambda printer_id: adapter)
    result = spool_sync.write_lane_side(
        1, {"id": 12, "material": "PLA", "name": "test spool"},
        printer_id="offline-qidi-test",
        mr=lambda *args, **kwargs: calls.append((args, kwargs)) or {"result": "ok"},
    )
    assert result == refusal
    assert calls == []


@pytest.mark.parametrize("release", MODELS)
def test_qidi_release_contract_has_distinct_upstream_identity(release):
    contract = CONTRACTS[release]
    assert contract["tag"]
    assert len(contract["commit"]) == 40
    assert contract["released"] == RELEASED[release]
    assert contract["notes"]


def test_qidi_release_contracts_are_distinct_across_releases():
    releases = [CONTRACTS[release] for release in MODELS]
    assert len({contract["tag"] for contract in releases}) == len(releases)
    assert len({contract["commit"] for contract in releases}) == len(releases)


@pytest.mark.parametrize("release,watch_name,baseline", [
    ("QIDI Q1 Pro 6.1.3", "QIDI Q1 Pro", "6.1.3"),
    ("QIDI X-Plus 4 2.1.3", "QIDI X-Plus 4", "2.1.3"),
])
def test_qidi_release_contract_matches_recorded_firmware_baseline(release, watch_name, baseline):
    """The fixture's tag and commit must be the ones pinned in the baseline file."""
    baselines = tomllib.loads(BASELINES.read_text(encoding="utf-8"))
    entry = next(item for item in baselines["firmware"] if item["name"] == watch_name)
    contract = CONTRACTS[release]
    assert entry["baseline"] == baseline
    assert contract["tag"] in entry["basis"]
    assert contract["commit"] in entry["basis"]


@pytest.mark.parametrize("release", ["QIDI Q1 Pro 6.1.3", "QIDI X-Plus 4 2.1.3"])
def test_qidi_december_release_carries_forward_the_november_restrictions(release):
    """#2068/#2069: 6.1.3 and 2.1.3 add only IoT connectivity work.

    The upstream compare from the November tag is README-only and the release
    notes repeat the Fluidd/BOX restriction verbatim, so every restriction
    field must match the previous audited release; a change here means the
    fail-closed adapter decision needs a fresh audit.
    """
    contract = CONTRACTS[release]
    previous = CONTRACTS[contract["previous"]]
    assert MODELS[contract["previous"]] == MODELS[release]
    assert contract["repository_change_since_previous"] == "README only"
    assert "Optimize IoT connectivity" in contract["notes"]
    for field in RESTRICTION_FIELDS:
        assert contract[field] == previous[field], field
