"""plate_merge reads the merged-plate hour cap from the settings in force when it is used.

Snapmaker U1, 2026-12-20: ``slice_job`` run inside ``settings.printer_scope("snapmaker-u1")``
in a fresh process crashed with ``KeyError: 'max_merged_hours'``. ``slice_multi_plate``
imports ``plate_merge`` lazily, the module computed ``MAX_MERGED_S`` from
``settings.current()`` at import time, and the U1's per-printer view had no
``layout.max_merged_hours``: ``view_for`` replaced ``[layout]`` with the model's own
defaults, and no model sets that key (it lives only in home.yaml and the operator's files).
Everything here is in memory; nothing is sliced and no printer is contacted.
"""
import importlib
import sys

import pytest

import print_handy.core as core_pkg
from print_handy import settings
from print_handy.core import plate_merge

AD5X = "flashforge-ad5x"
U1 = "snapmaker-u1"
MODULE = "print_handy.core.plate_merge"


def _roster(tmp_path, layout=""):
    config = tmp_path / "roster.yaml"
    config.write_text(layout +
                      "printers:\n"
                      f"  - id: {AD5X}\n    model: flashforge.ad5x\n    moonraker_url: http://ad5x.test:7125\n"
                      f"  - id: {U1}\n    model: snapmaker.u1\n    moonraker_url: http://u1.test:7125\n")
    return settings.load(local=config, user=False, environ={})


@pytest.fixture
def roster(tmp_path, monkeypatch):
    data = _roster(tmp_path)
    monkeypatch.setattr(settings, "_override", data)
    return data


def _fresh_import(monkeypatch):
    """Import plate_merge as a new process would; the original module comes back after the test."""
    monkeypatch.setattr(core_pkg, "plate_merge", plate_merge)
    monkeypatch.delitem(sys.modules, MODULE)
    return importlib.import_module(MODULE)


def test_a_non_default_printer_view_keeps_the_operator_merged_hour_cap(roster):
    assert roster["layout"]["max_merged_hours"] == 12.0
    assert settings.view_for(U1, roster)["layout"]["max_merged_hours"] == 12.0


def test_an_operator_cap_reaches_every_printer_view(tmp_path, monkeypatch):
    data = _roster(tmp_path, layout="layout:\n  max_merged_hours: 6\n")
    monkeypatch.setattr(settings, "_override", data)
    assert data["layout"]["max_merged_hours"] == 6
    assert settings.view_for(U1, data)["layout"]["max_merged_hours"] == 6
    with settings.printer_scope(U1):
        assert plate_merge.max_merged_s() == 6 * 3600


def test_first_import_inside_a_u1_scope_does_not_crash(roster, monkeypatch):
    with settings.printer_scope(U1):
        module = _fresh_import(monkeypatch)
        assert module.max_merged_s() == 12 * 3600
        assert module.MAX_MERGED_S == 12 * 3600


def test_the_cap_is_read_at_use_time_not_frozen_at_import(roster, monkeypatch):
    with settings.printer_scope(U1):
        module = _fresh_import(monkeypatch)
    changed = settings.view_for(AD5X, roster)
    changed = {**changed, "layout": {**changed["layout"], "max_merged_hours": 3}}
    monkeypatch.setattr(settings, "_override", changed)
    assert module.max_merged_s() == 3 * 3600
    assert module.MAX_MERGED_S == 3 * 3600


def test_a_view_without_the_key_falls_back_to_the_shipped_default():
    assert plate_merge.max_merged_s({"layout": {}}) == plate_merge.DEFAULT_MAX_MERGED_HOURS * 3600
    assert plate_merge.max_merged_s({}) == 12 * 3600
