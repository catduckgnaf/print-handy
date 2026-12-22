"""A routed start reads its own printer's settings everywhere, not the default printer's.

Snapmaker U1, 2026-12-17: the default printer is a Flashforge AD5X with a ZMod native
screen. A U1 start passed the U1's adapter where one is threaded through, but the launch
gates called printers.current(), got the AD5X, asked the U1's Moonraker for the ZMod
``display_off`` variable, found none and refused: "live display_off mode is None".
Everything here is in memory; no printer is contacted.
"""
import pytest

from print_handy import printers, settings
from print_handy.launch import gates

AD5X = "flashforge-ad5x"
U1 = "snapmaker-u1"
OCTO = "octoprint"


@pytest.fixture(autouse=True)
def roster(tmp_path, monkeypatch):
    config = tmp_path / "roster.yaml"
    config.write_text("printers:\n"
                      f"  - id: {AD5X}\n    model: flashforge.ad5x\n    moonraker_url: http://ad5x.test:7125\n"
                      f"  - id: {U1}\n    model: snapmaker.u1\n    moonraker_url: http://u1.test:7125\n"
                      f"  - id: {OCTO}\n    model: octoprint.ender3\n    octoprint_url: http://octo.test\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))


def test_default_printer_is_the_ad5x_outside_a_scope():
    assert printers.current().key == "flashforge.ad5x"
    assert gates._native() is True


def test_a_u1_scope_makes_every_current_read_the_u1_and_restores_after():
    before = settings.current()
    with settings.printer_scope(U1):
        assert printers.current().key == "snapmaker.u1"
        assert gates._native() is False
        assert settings.current()["services"]["moonraker_url"] == "http://u1.test:7125"
    assert settings.current() is before
    assert printers.current().key == "flashforge.ad5x"


def test_an_octoprint_scope_selects_its_address_and_non_native_adapter():
    with settings.printer_scope(OCTO):
        assert printers.current().key == "octoprint.ender3"
        assert gates._native() is False
        assert settings.current()["services"]["octoprint_url"] == "http://octo.test"
    assert printers.current().key == "flashforge.ad5x"


def test_the_scope_is_restored_when_the_start_raises():
    before = settings.current()
    with pytest.raises(SystemExit):
        with settings.printer_scope(U1):
            raise SystemExit("REFUSED: anything")
    assert settings.current() is before


@pytest.mark.parametrize("printer_id", [None, "", "no-such-printer"])
def test_no_id_or_an_unknown_id_leaves_settings_alone(printer_id):
    before = settings.current()
    with settings.printer_scope(printer_id):
        assert settings.current() is before
        assert printers.current().key == "flashforge.ad5x"


def test_another_thread_keeps_its_own_settings_while_a_scope_is_open():
    import threading

    seen = {}
    with settings.printer_scope(U1):
        worker = threading.Thread(target=lambda: seen.setdefault("model", printers.current().key))
        worker.start()
        worker.join()
        assert printers.current().key == "snapmaker.u1"
    assert seen == {"model": "flashforge.ad5x"}


def test_nested_scopes_restore_exactly_what_they_replaced():
    with settings.printer_scope(U1):
        with settings.printer_scope(AD5X):
            assert printers.current().key == "flashforge.ad5x"
        assert printers.current().key == "snapmaker.u1"
    assert printers.current().key == "flashforge.ad5x"


def test_the_cost_estimate_thread_reads_the_scoped_printer(monkeypatch):
    from print_handy.launch import print_now

    seen = {}
    # The printer-screen cost is opt-in (#2230); the thread only starts when it is on.
    monkeypatch.setitem(settings.current().setdefault("cost", {}), "printer_screen_cost", True)
    monkeypatch.setattr(print_now, "_publish_cost_estimate",
                        lambda *a, **k: seen.setdefault("model", printers.current().key))
    with settings.printer_scope(U1):
        worker = print_now._publish_cost_estimate_in_background({}, {}, "remote.gcode")
    worker.join()
    assert seen == {"model": "snapmaker.u1"}


def test_the_default_printer_scope_is_the_default_settings():
    before = settings.current()
    with settings.printer_scope(AD5X):
        assert settings.current() is before


@pytest.mark.parametrize(("printer_id", "expected_model"), [
    (U1, "snapmaker.u1"),
    (OCTO, "octoprint.ender3"),
])
def test_print_now_runs_the_start_inside_the_job_printers_scope(
        monkeypatch, printer_id, expected_model):
    from print_handy.launch import print_now
    from types import SimpleNamespace

    launch = SimpleNamespace(printer_id=printer_id)
    seen = {}

    def fake_locked(*_a, **_k):
        seen["model"] = printers.current().key
        seen["native"] = gates._native()
        return "START READBACK {}"

    monkeypatch.setattr(print_now, "_resolve_launch_target", lambda target: launch)
    monkeypatch.setattr(print_now, "_print_now_locked", fake_locked)
    monkeypatch.setattr(print_now, "_start_confirmed", lambda out: False)
    monkeypatch.setattr(print_now, "_start_pending", lambda out: False)

    class _Lock:
        def acquire(self, blocking=False):
            return True

        def release(self):
            pass

    monkeypatch.setattr(print_now, "_print_now_control_lock", lambda _launch: _Lock())
    print_now._print_now_accepting("JOB.json")
    assert seen == {"model": expected_model, "native": False}
    assert printers.current().key == "flashforge.ad5x"


def test_view_for_inside_a_scope_is_built_from_the_real_settings_not_the_scoped_view():
    with settings.printer_scope(U1):
        assert settings.view_for(AD5X)["printer"]["model"] == "flashforge.ad5x"
        assert settings.view_for(AD5X)["services"]["moonraker_url"] == "http://ad5x.test:7125"
        assert settings.view_for(U1)["printer"]["model"] == "snapmaker.u1"
