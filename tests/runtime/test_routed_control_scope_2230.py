"""Routed printer controls read the routed printer, never the roster's default one (#2230, from #2209).

#2198 scoped the start. These are the other routed entry points that still read
``printers.current()`` / ``settings.current()`` on their way: the force restart and the panic
ladder's native idle read, the guarded purge, and the restart prompts' wording. Each test uses a
two-printer roster (one AD5X, one U1) and fails when the other printer's settings are read.
Everything is in memory; no printer is contacted.
"""
import asyncio
import threading
from types import SimpleNamespace as S
from unittest import mock

import pytest

from print_handy import printer_control, printers, settings
from print_handy.core import printer_state
from print_handy.printers.flashforge.zmod import stock
from print_handy.runtime import panic
from print_handy.runtime import print_alert_buttons as pab
from print_handy.runtime import print_control as pc

AD5X = "flashforge-ad5x"
U1 = "snapmaker-u1"
URLS = {AD5X: "http://ad5x.test:7125", U1: "http://u1.test:7125"}
IDLE_MOONRAKER = {"state": "ready", "print": {"state": "standby"},
                  "extruder": {"target": 0}, "bed": {"target": 0}}
IDLE_NATIVE = {"status": "ready", "leftTargetTemp": 0, "rightTargetTemp": 0,
               "platTargetTemp": 0, "chamberTargetTemp": 0}


def _roster(tmp_path, monkeypatch, order):
    models = {AD5X: "flashforge.ad5x", U1: "snapmaker.u1"}
    config = tmp_path / "roster.yaml"
    config.write_text("printers:\n" + "".join(
        f"  - id: {pid}\n    model: {models[pid]}\n    moonraker_url: {URLS[pid]}\n" for pid in order))
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))
    monkeypatch.setattr(printer_state, "load", lambda printer_id=None, *a, **k: {
        "moonraker_url": URLS[printer_id or order[0]]})


@pytest.fixture
def ad5x_default(tmp_path, monkeypatch):
    """The AD5X is the default printer; the U1 is the routed one."""
    _roster(tmp_path, monkeypatch, (AD5X, U1))


@pytest.fixture
def u1_default(tmp_path, monkeypatch):
    """The U1 is the default printer; the AD5X is the routed one."""
    _roster(tmp_path, monkeypatch, (U1, AD5X))


@pytest.fixture
def native_api(monkeypatch):
    """The AD5X native status API, in memory: records each read with the settings it was made under."""
    reads = []

    def credentials():
        reads.append({"model": printers.current().key,
                      "moonraker_url": settings.current()["services"]["moonraker_url"]})
        return "SERIAL", "CODE"

    def post(url, **_kw):
        reads[-1]["url"] = url
        return {"code": 0, "detail": dict(IDLE_NATIVE)}

    monkeypatch.setattr(stock, "_stock_credentials", credentials)
    monkeypatch.setattr(stock, "_request_json", post)
    return reads


# ------------------------------------------------------------- force restart

def test_a_routed_u1_force_restart_never_asks_the_u1_for_the_ad5x_native_status(ad5x_default, native_api):
    sent = []
    ok, text = printer_control.for_printer(U1).force_reboot(
        wait_grace_s=0, max_wait_s=0.05, poll_s=0.01, gcode_sender=sent.append,
        state_reader=lambda: {"state": "standby"}, moonraker_reader=lambda: IDLE_MOONRAKER)
    assert sent == ["REBOOT"]
    # The U1 has no native screen: the AD5X's serial and check code are never sent to it.
    assert native_api == []
    assert ok is False and "didn't report idle" in text


def test_a_routed_ad5x_force_restart_reads_the_ad5x_native_status(u1_default, native_api):
    sent = []
    ok, text = printer_control.for_printer(AD5X).force_reboot(
        wait_grace_s=0, max_wait_s=2, poll_s=0.01, gcode_sender=sent.append,
        state_reader=lambda: {"state": "standby"}, moonraker_reader=lambda: IDLE_MOONRAKER)
    assert sent == ["REBOOT"]
    assert ok is True, text
    assert native_api and all(read["model"] == "flashforge.ad5x" for read in native_api)
    assert all(read["moonraker_url"] == URLS[AD5X] for read in native_api)
    assert all(read["url"].startswith("http://ad5x.test:") for read in native_api)


def test_the_default_printers_force_restart_reads_its_own_native_status(ad5x_default, native_api):
    ok, text = printer_control.for_printer().force_reboot(
        wait_grace_s=0, max_wait_s=2, poll_s=0.01, gcode_sender=lambda script: None,
        state_reader=lambda: {"state": "standby"}, moonraker_reader=lambda: IDLE_MOONRAKER)
    assert ok is True, text
    assert native_api and all(read["model"] == "flashforge.ad5x" for read in native_api)
    assert all(read["url"].startswith("http://ad5x.test:") for read in native_api)


def _ladder(printer_id, wait_s):
    with mock.patch("time.sleep", return_value=None):
        return printer_control.for_printer(printer_id).emergency_stop(
            caller=lambda path, **kw: {}, status_reader=lambda: {"klippy": "shutdown", "state": "error"},
            moonraker_reader=lambda: IDLE_MOONRAKER, wait_s=0.02, poll_s=0.01,
            reboot_grace_s=0, reboot_wait_s=wait_s)


def test_a_routed_u1_panic_ladder_never_asks_the_u1_for_the_ad5x_native_status(ad5x_default, native_api):
    result = _ladder(U1, 0.05)
    assert "reboot_macro" in result["steps"]
    assert native_api == []
    assert result["ok"] is False


def test_a_routed_ad5x_panic_ladder_reads_the_ad5x_native_status(u1_default, native_api):
    result = _ladder(AD5X, 2)
    assert result["ok"] is True and "safe_idle" in result["steps"]
    assert native_api and all(read["model"] == "flashforge.ad5x" for read in native_api)
    assert all(read["url"].startswith("http://ad5x.test:") for read in native_api)


# --------------------------------------------------------------------- purge

class _Refuse:
    """The default printer's control lock: a routed purge must not take it."""

    def acquire(self, blocking=True):
        raise AssertionError("a routed purge took the default printer's control lock")

    def release(self):
        raise AssertionError("a routed purge released the default printer's control lock")


def _purge_wiring(monkeypatch):
    seen = {"default": [], "sent": [], "locks": [], "ceiling": []}
    status = {"print_stats": {"state": "standby"}, "webhooks": {"state": "ready"},
              "filament_switch_sensor head_switch_sensor": {"filament_detected": True},
              "extruder": {"target": 0}}

    def send(path, method="GET", data=None, timeout=10, printer_id=None):
        seen["sent"].append((printer_id, path, (data or {}).get("script")))
        return {"result": {"status": status}}

    def lock_for(printer_id=None):
        seen["locks"].append(printer_id)
        return threading.Lock()

    def refusal(adapter, heater, target, **kw):
        seen["ceiling"].append((adapter.key, heater, kw["view"]["services"]["moonraker_url"]))
        return None

    monkeypatch.setattr(pc, "_call", lambda path, **kw: seen["default"].append(path) or {"result": {"status": status}})
    monkeypatch.setattr(pc, "_send", send)
    monkeypatch.setattr(pc, "_lock_for", lock_for)
    monkeypatch.setattr(printer_control._heater_ceiling, "refusal", refusal)
    return seen


def test_a_routed_purge_heats_and_extrudes_on_the_routed_printer_only(ad5x_default, monkeypatch):
    seen = _purge_wiring(monkeypatch)
    monkeypatch.setattr(pc, "_CONTROL_LOCK", _Refuse())
    result = printer_control.for_printer(U1).purge(mm=20, temp=210)
    assert result["ok"] is True, result
    assert seen["default"] == []  # nothing went to the default printer's Moonraker
    assert seen["sent"] and {printer_id for printer_id, _path, _script in seen["sent"]} == {U1}
    scripts = [script for _pid, _path, script in seen["sent"] if script]
    assert scripts[0] == "M104 S210" and scripts[-1] == "M104 S0"
    assert seen["locks"] == [U1]
    assert seen["ceiling"] == [("snapmaker.u1", "nozzle", URLS[U1])]


def test_the_default_printers_purge_keeps_its_own_call_path(ad5x_default, monkeypatch):
    seen = _purge_wiring(monkeypatch)
    monkeypatch.setattr(pc, "_CONTROL_LOCK", threading.Lock())
    result = printer_control.for_printer().purge(mm=20, temp=210)
    assert result["ok"] is True, result
    assert seen["sent"] == [] and seen["locks"] == []
    assert seen["default"]
    assert seen["ceiling"] == [("flashforge.ad5x", "nozzle", URLS[AD5X])]


def test_a_purge_for_an_unknown_printer_is_refused_before_anything_is_sent(ad5x_default, monkeypatch):
    seen = _purge_wiring(monkeypatch)
    result = panic.purge(printer_id="no-such-printer", mm=20, temp=210)
    assert result["ok"] is False and "no-such-printer" in result["error"] and "Nothing sent" in result["error"]
    assert seen["default"] == [] and seen["sent"] == [] and seen["locks"] == []


# -------------------------------------------------------------- restart text

def test_the_stop_reason_names_the_routed_printers_firmware(ad5x_default):
    ad5x = printers.get("flashforge.ad5x", settings.view_for(AD5X)).firmware_name
    u1 = printers.get("snapmaker.u1", settings.view_for(U1)).firmware_name
    assert ad5x != u1
    assert pab.explain("") == f"{ad5x} didn't say why. Check the printer screen."
    assert pab.explain("", printer_id=U1) == f"{u1} didn't say why. Check the printer screen."
    assert pab.explain("MCU 'mcu' shutdown: Timer too close", printer_id=U1).startswith(f"{u1} says: ")


def _restart_question(monkeypatch, printer_id, status):
    from print_handy.bot.handlers import print_reboot

    asked = []

    async def confirm(_adapter, _source, _metadata, _prefix, question, *_a, **_k):
        asked.append(question)
        return pc.CANCEL_REBOOT_LABEL

    async def send(**_kw):
        return None

    source = S(chat_id="c", thread_id=None)
    monkeypatch.setattr(print_reboot, "_control_preamble", lambda *a: (source, S(send=send)))
    monkeypatch.setattr(print_reboot, "_routed_printer_id", lambda *a: printer_id)
    monkeypatch.setattr(print_reboot, "_confirm", confirm)
    monkeypatch.setattr(print_reboot, "_seen", {})
    monkeypatch.setattr(pc, "status", lambda printer_id=None: dict(status))
    monkeypatch.setattr(pab, "shutdown_message", lambda printer_id=None: "")
    asyncio.run(print_reboot.print_reboot_dispatch(S(), S(_session_key_for_source=lambda s: "k")))
    assert len(asked) == 1
    return asked[0]


def test_the_routed_restart_question_names_the_routed_printer(ad5x_default, monkeypatch):
    name = printers.get("snapmaker.u1", settings.view_for(U1)).display_name
    question = _restart_question(monkeypatch, U1, {"state": "standby", "klippy": "ready"})
    assert question.startswith(f"Force restart {name}?")
    assert "AD5X" not in question


def test_the_routed_emergency_stop_question_names_the_routed_printers_firmware(ad5x_default, monkeypatch):
    u1 = printers.get("snapmaker.u1", settings.view_for(U1)).firmware_name
    question = _restart_question(monkeypatch, U1, {"state": "error", "klippy": "shutdown"})
    assert f"emergency stop. {u1} didn't say why" in question


def test_the_default_printers_restart_question_is_unchanged(ad5x_default, monkeypatch):
    question = _restart_question(monkeypatch, None, {"state": "standby", "klippy": "ready"})
    assert question.startswith("Force restart the AD5X?")
