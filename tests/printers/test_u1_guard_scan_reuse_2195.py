"""U1 guard scan reuse is independent of state and never shares different text."""
import pytest

from print_handy.printers.snapmaker import guard, startup
from .test_adapters import adapter_for


def test_guard_reuses_only_the_same_native_scan(monkeypatch):
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "auto")
    monkeypatch.setattr(startup, "_native_broken", False)
    monkeypatch.setattr(guard, "_last_guard_scan", None)
    # The native start checks read the text in Python here, so loading (or failing to load) the
    # extension cannot mark the reader broken and turn reuse off between the calls below.
    monkeypatch.setattr(startup, "_native_read", lambda text, check_view: None)
    calls = []

    def scan(text, markers, commands):
        calls.append(text)
        return ([text.startswith("START_PRINT")] + [False] * (len(markers) - 1),
                [[310.0] if text.endswith("310") else []] + [[] for _ in commands[1:]])

    monkeypatch.setattr(startup, "_native_guard_scan", scan)
    adapter = adapter_for("snapmaker.u1")
    first = "START_PRINT\nM104 S310"
    second = "OTHER_PRINT\nM104 S310"
    assert len(first) == len(second)
    problems = guard.gcode_problems(first, adapter)
    assert any("START_PRINT" in p for p in problems)
    assert any("310" in p for p in problems)
    assert guard.gcode_problems("".join([first[:5], first[5:]]), adapter, {}) == problems
    assert len(calls) == 1
    assert not any("START_PRINT" in p for p in guard.gcode_problems(second, adapter))
    assert len(calls) == 2
    assert guard.gcode_problems(first, adapter) == problems
    assert len(calls) == 3


def test_guard_scan_does_not_hide_a_required_native_failure(monkeypatch):
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "auto")
    monkeypatch.setattr(startup, "_native_broken", False)
    monkeypatch.setattr(guard, "_last_guard_scan", None)
    monkeypatch.setattr(startup, "_native_guard_scan", lambda *args: ([False] * 7, [[], [], [], []]))
    text = "G1 X1"
    guard._guard_scan(text)
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "native")
    monkeypatch.setattr(startup, "_native_broken", True)
    def failed(*args):
        raise RuntimeError("native reader unavailable")
    monkeypatch.setattr(startup, "_native_guard_scan", failed)
    with pytest.raises(RuntimeError, match="native reader unavailable"):
        guard._guard_scan(text)
