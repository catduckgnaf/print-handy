"""#2230 (#1769): the cost on the printer's own screen is off unless opted in.

Print Handy published a cost estimate at the send and the frozen cost at
completion to the printer-screen namespace in Moonraker's database on every
print. Both writes now wait for ``cost.printer_screen_cost``. Everything here
is in memory: the Moonraker transport and Spoolman are replaced, and no
printer is contacted.
"""
import threading

import pytest

from print_handy import settings
from print_handy.core import cost as cost_engine
from print_handy.core import cost_publish
from print_handy.launch import print_now
from print_handy.runtime import moonraker_discord_announcements as announcements

AD5X = "flashforge-ad5x"
U1 = "snapmaker-u1"
REMOTE = "parts/benchy.gcode"


def _frozen(outcome="estimate"):
    line = cost_engine.MaterialLine(name="PLA Red", material="PLA", grams=50)
    result = cost_engine.compute(cost_engine.JobCostInput(lines=[line], print_hours=3),
                                 cost_engine.PrinterCostProfile(), cost_engine.WorkspaceCost())
    frozen = cost_engine.freeze(result)
    frozen["outcome"] = outcome
    return frozen


@pytest.fixture
def wire(monkeypatch):
    """Every Moonraker call the cost publish would make, recorded instead of sent."""
    calls = {"posts": [], "reads": [], "metadata": []}

    def moonraker_json(_base, path, **_kwargs):
        calls["metadata"].append(path)
        return {"result": {"modified": 99.5}}

    monkeypatch.setattr(cost_publish._transport, "moonraker_json", moonraker_json)
    monkeypatch.setattr(cost_publish, "_read",
                        lambda *args: calls["reads"].append(args) or None)
    monkeypatch.setattr(cost_publish, "_post",
                        lambda _base, payload: calls["posts"].append(payload))
    return calls


def _roster(tmp_path, monkeypatch, *, on=None):
    config = tmp_path / "roster.yaml"
    config.write_text(
        ("" if on is None else f"cost:\n  printer_screen_cost: {'true' if on else 'false'}\n")
        + "printers:\n"
        f"  - id: {AD5X}\n    model: flashforge.ad5x\n    moonraker_url: http://ad5x.test:7125\n"
        f"  - id: {U1}\n    model: snapmaker.u1\n    moonraker_url: http://u1.test:7125\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))


def _send(monkeypatch):
    """Run the launch's send-time publish to the end; True when it started a thread."""
    monkeypatch.setattr(cost_engine, "estimate_for_job",
                        lambda *_args, **_kwargs: cost_engine.CostResult.from_dict(_frozen()))
    st = {"moonraker_url": settings.current()["services"]["moonraker_url"]}
    worker = print_now._publish_cost_estimate_in_background(st, {"title": "Benchy"}, REMOTE)
    if worker is None:
        return False
    worker.join(10)
    return True


def _complete(monkeypatch):
    class ImmediateThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(threading, "Thread", ImmediateThread)
    data = {"cost": _frozen("completed"), "started_at": "1970-01-01T00:01:40Z",
            "completed_at": "1970-01-01T00:02:00Z"}
    announcements._publish_frozen_cost(REMOTE, data, {"modified": 99.5})


# ------------------------------------------------------------------ the default

def test_the_setting_is_off_by_default_and_must_be_a_boolean(tmp_path):
    assert settings.load(user=False, environ={})["cost"]["printer_screen_cost"] is False
    assert cost_publish.enabled(settings.load(user=False, environ={})) is False
    assert cost_publish.enabled({}) is False
    assert cost_publish.enabled({"cost": {"printer_screen_cost": "true"}}) is False
    assert cost_publish.enabled({"cost": {"printer_screen_cost": True}}) is True
    config = tmp_path / "bad.yaml"
    config.write_text("cost:\n  printer_screen_cost: sometimes\n")
    with pytest.raises(settings.SettingsError, match="printer_screen_cost must be true or false"):
        settings.load(local=config, user=False, environ={})
    on = settings.load(user=False, environ={"PRINT_HANDY__COST__PRINTER_SCREEN_COST": "true"})
    assert on["cost"]["printer_screen_cost"] is True


def test_off_by_default_the_send_writes_no_cost_to_the_printer(tmp_path, monkeypatch, wire):
    _roster(tmp_path, monkeypatch)
    priced = []
    monkeypatch.setattr(cost_engine, "estimate_for_job",
                        lambda *_a, **_k: priced.append(1) or cost_engine.CostResult.from_dict(_frozen()))
    st = {"moonraker_url": "http://ad5x.test:7125"}
    assert print_now._publish_cost_estimate_in_background(st, {"title": "Benchy"}, REMOTE) is None
    # Called directly, the worker refuses too: nothing is priced, read or written.
    assert print_now._publish_cost_estimate(st, {"title": "Benchy"}, REMOTE) is None
    assert priced == []
    assert wire == {"posts": [], "reads": [], "metadata": []}


def test_off_by_default_completion_writes_no_cost_to_the_printer(monkeypatch, wire):
    monkeypatch.setattr(announcements._config, "cfg", lambda: settings.load(user=False, environ={}))
    _complete(monkeypatch)
    assert wire == {"posts": [], "reads": [], "metadata": []}


# ------------------------------------------------------------------- opted in

def test_opted_in_the_send_publishes_the_estimate_as_before(tmp_path, monkeypatch, wire):
    _roster(tmp_path, monkeypatch, on=True)
    assert _send(monkeypatch) is True
    assert len(wire["posts"]) == 1
    payload = wire["posts"][0]
    assert payload["namespace"] == "helix-screen"
    assert payload["key"] == cost_publish.record_key(REMOTE)
    assert payload["value"]["file_modified"] == 99.5
    assert "estimate" in payload["value"] and "actual" not in payload["value"]


def test_opted_in_completion_publishes_the_frozen_cost_as_before(monkeypatch, wire):
    monkeypatch.setattr(announcements._config, "cfg",
                        lambda: {"cost": {"printer_screen_cost": True}})
    _complete(monkeypatch)
    assert len(wire["posts"]) == 1
    assert wire["posts"][0]["value"]["actual"]["at"] == 120


# ------------------------------------------------------- the routed printer's view

@pytest.mark.parametrize("on", [None, False, True])
def test_a_routed_start_reads_the_switch_inside_its_own_printer_scope(tmp_path, monkeypatch, wire, on):
    _roster(tmp_path, monkeypatch, on=on)
    bases = []
    monkeypatch.setattr(cost_publish, "_post",
                        lambda base, payload: bases.append(base) or wire["posts"].append(payload))
    with settings.printer_scope(U1):
        assert cost_publish.enabled(settings.current()) is bool(on)
        assert _send(monkeypatch) is bool(on)
    # On: the U1's own Moonraker gets the record. Off or unset: nothing is written.
    assert bases == (["http://u1.test:7125"] if on else [])
