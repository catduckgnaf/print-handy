"""The native U1 G-code reader and guard scan: differential and fallback tests (#2154).

The Rust port in the bounds extension (native/bounds/src/u1_gcode.rs) reads a U1 native G-code's
commands (startup._parse_commands_python and _spaced are its contract and oracle), gives the startup
checks a view of them without the moves they cannot read, and runs the guard's line-start searches
(guard._has_marker and guard._numbers) in one pass. Every reading must equal the Python one, and every
check (startup and guard) must give the same answers with the native path serving it as with
PRINT_HANDY_BOUNDS_IMPL=python: on edge cases, on every G-code fixture in tests, on every text the
existing U1 test files check, on 100k+ fuzzed lines, on random native files and on a large generated
native file. Non-ASCII text never reaches the native code.

In the native-bounds CI job the built extension is placed in print_handy/core/ and
PRINT_HANDY_U1_GCODE_REQUIRE_NATIVE=1 turns a missing extension from a skip into a failure.
"""
import contextlib
import json
import os
import random
import re
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest

from print_handy.printers.snapmaker import guard, startup
from tests.printers.test_adapters import adapter_for

ROOT = Path(__file__).resolve().parents[2]
U1_TEST_FILES = ("tests/printers/test_snapmaker.py", "tests/printers/test_snapmaker_guard_single_pass_2147.py",
                 "tests/printers/test_snapmaker_live_verify.py", "tests/printers/test_u1_offline_verification.py")
CONFIG = ("; CONFIG_BLOCK_START\n; nozzle_diameter = 0.4,0.4,0.4,0.4\n; filament_type = PLA;PLA;PETG;PLA\n"
          "; nozzle_temperature = 220,220,240,220\n; nozzle_temperature_initial_layer = 220,225,240,220\n"
          "; CONFIG_BLOCK_END\n")
STATES = (None, {"snapmaker_live": {}},
          {"snapmaker_live": {"extruders_used": [True, False, True, False], "extruder_max_temp": 250,
                              "tool_materials": {"0": "PLA", 1: "PETG", "2": "PETG"}}})
APPROVED = (((60, 60), (220, 225)), ((60, 65), (240, 240)))
MOVE = re.compile(r"G[0-3]\b")

EDGE_CASES = [
    "",
    "PRINT_START\r\nT1\r\nM104 S220\r\nM109 S220\r\nG1 X1 E1\r\nPRINT_END\r\n",  # CRLF
    "PRINT_START\rT1\rM109 S220\rG1 X1 E1\rPRINT_END\r",  # a lone CR
    "PRINT_START\nT\u0661\nPRINT_END\n",  # a Unicode digit: Python reads it
    "PRINT_START\x0bT1\x0bM109 S220\x0bG1 X1 E1\x0bPRINT_END\n",  # vertical tab
    "PRINT_START\x0cT1\x0cPRINT_END",  # form feed
    "PRINT_START\x1cT1\x1dT2\x1eT3\nPRINT_END\n",  # file, group and record separators break lines
    "PRINT_START\n\x1fT1\x1f\nG1\x1fX1\x1fE1\n\x1f; c\nPRINT_END\n",  # the unit separator is whitespace
    "PRINT_START\u2028T1\nPRINT_END\n",  # U+2028: Python reads it
    "PRINT_START\nT1\x85T2\nPRINT_END\n",  # NEL: Python reads it
    "PRINT_START\nM104 S220 ; caf\u00e9\nPRINT_END\n",  # a non-ASCII comment
    "PRINT_START\nT1\n\u00a0M109 S220\u3000\nPRINT_END\n",  # Unicode whitespace: Python strips it
    "\n\n\nPRINT_START\n\n\nT2\n\n",
    "\x1e\x1d\x1c\x0c\x0b\r\n\r\r\n\n",
    "  ;x\n\t;y\nT1 ; T2\nT3;\n;\n;;\n",
    "g1x10y10e1\nG1  X1\tE1\nm104t2s300\nM117  Hello ; x\nm118\tA b\nM117\nM117 ;\nm1170 a\n",
    "print_start\nsm_print_auto_feed extruder=1\nPrint_End\nfoo\tbar baz\nG1 10 x5\nG-1 X1\nT-1\nt+2\n",
    "PRINT_START\nT1\nM104 S220\nM109 S220\nG1 X1 E1\nG1 X2 E1\nG1 X3 E-1\nG1 X4 E1\nPRINT_END\nG1 X5 E1\n",
    "PRINT_START\nT0\nM109 S220\nG1 X1 E1e5\nG1 X1 E1.2.3\nG1 X1 E.\nG1 X1 E+.5\nG1 E1 E-1\nG1.5 E1\nPRINT_END\n",
    "PRINT_START\nM104 S220\r\nM109\x1fS220\nG1 X1 E1\r\nPRINT_END\n",
    "PRINT_START\nT1\n; EXECUTABLE_BLOCK_END\nT2\n",
    *[f"PRINT_START\nT1\n{marker}\nT3\nPRINT_END\n" for marker in (
        "; CONFIG_BLOCK_START", "; EXECUTABLE_BLOCK_END", "; CONFIG_BLOCK_START extra", ";CONFIG_BLOCK_START",
        "  ; CONFIG_BLOCK_START", "; CONFIG_BLOCK_STARTS", "; CONFIG_BLOCK_START-1", ";  CONFIG_BLOCK_START",
        "; config_block_start", "; CONFIG_BLOCK_START\r", "; EXECUTABLE_BLOCK_END_")],
    "PRINT_END\nPRINT_START\nT0\nM109 S220\nG1 X1 E1\nG1 X2 E1\n",
    "M73 P0\nG1 X1 E1\nG1 X2\nPRINT_START\nT0\nG1 X1\nG1 X2 E1\nM104 S200\nG1 E.5\nG0 X6\nPRINT_END\nG1 X6 E1\nT9\n",
    " START_PRINT\n\tbed_mesh_calibrate\nPROJECT_FILE=x\nSAVE_VARIABLEX\nM104 S300 R1\nm109s400\nM140 S90\n"
    "M190 R120\nM1040 S999\nM104.1 S999\n M104 T1 S-5 XS9 _S7 S+3.\nM104 S1\rM104 S999\nM104 SS5 s4\n",
]


def _fixtures():
    return [p.read_text(errors="replace") for p in sorted((ROOT / "tests").rglob("*.gcode"))]


def _native_module():
    try:
        from print_handy.core import _bounds_native as module
    except ImportError:
        return None
    return module if hasattr(module, "u1_commands") else None


@pytest.fixture
def native():
    module = _native_module()
    if module is None:
        if os.environ.get("PRINT_HANDY_U1_GCODE_REQUIRE_NATIVE"):
            pytest.fail("native U1 G-code reader required but the extension is not importable")
        pytest.skip("native bounds extension (with the U1 G-code reader) not built")
    return module


def _forget():
    startup._reset_native_cache()
    startup._last_parsed = startup._last_checked = startup._last_native = None


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv("PRINT_HANDY_BOUNDS_IMPL", raising=False)
    _forget()
    yield
    _forget()


@contextlib.contextmanager
def impl(value):
    old = os.environ.get("PRINT_HANDY_BOUNDS_IMPL")
    os.environ["PRINT_HANDY_BOUNDS_IMPL"] = value
    _forget()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("PRINT_HANDY_BOUNDS_IMPL", None)
        else:
            os.environ["PRINT_HANDY_BOUNDS_IMPL"] = old
        _forget()


def _reference_view(commands):
    """The check view by its contract (native/bounds/src/u1_gcode.rs), from the Python reading."""
    out, started, ended, armed = [], False, False, True
    for number, line in commands:
        if started and not ended and MOVE.match(line):
            if not (armed and startup._extrudes(line)):
                continue
            armed = False
        else:
            armed = True
        started |= bool(startup._PRINT_START.match(line))
        ended |= bool(startup._PRINT_END.match(line))
        out.append((number, line))
    return tuple(out)


def _call(function, *args):
    try:
        return function(*args)
    except Exception as exc:  # the same refusal on both paths is still the same answer
        return ("raised", type(exc).__name__, str(exc))


def _answers(text):
    """Every startup and guard answer for text, with a few adapters' states and approvals."""
    adapter = adapter_for("snapmaker.u1")
    out = [_call(startup.is_native, text), _call(startup.used_heads, text, 4), _call(startup.used_heads, text, 2),
           _call(startup.head_nozzle_problems, text, adapter, 0.4)]
    for state in STATES:
        out += [_call(startup.native_problems, text, adapter, state), _call(guard.gcode_problems, text, adapter, state),
                _call(guard.unverified_facts, text, adapter, state)]
    out += [_call(startup.approved_temperature_problems, text, adapter, beds, hotends) for beds, hotends in APPROVED]
    return out


def _assert_same_answers(text):
    with impl("python"):
        expected = _answers(text)
    with impl("native"):
        got = _answers(text)
    assert got == expected, repr(text[:200])


def _assert_same_reading(module, text):
    commands = startup._parse_commands_python(text)
    if not text.isascii():
        with pytest.raises(ValueError):
            module.u1_commands(text, False)
        return
    assert module.u1_commands(text, False) == commands, repr(text[:200])
    assert module.u1_commands(text, True) == _reference_view(commands), repr(text[:200])
    found, values = module.u1_guard_scan(text, list(guard.FOREIGN_MARKERS), list(guard._HEATER_COMMANDS))
    assert found == [guard._has_marker(text, marker) for marker in guard.FOREIGN_MARKERS], repr(text[:200])
    assert values == [guard._numbers(text, command) for command in guard._HEATER_COMMANDS], repr(text[:200])


LINE_TOKENS = ["G1", "g1", "G0", "G2", "G3", "G10", "G92", "G1.5", "M104", "m109", "M140", "M190", "M117", "m118",
               "M1170", "M106", "M73", "T", "t", "T1", "T-1", "PRINT_START", "print_start", "PRINT_END",
               "SM_PRINT_AUTO_FEED", "sm_print_extruder_preheat", "SM_PRINT_START_LINE_EXTRUDER_1",
               "SET_HEATER_TEMPERATURE", "START_PRINT", "bed_mesh_calibrate", "project_file", "EXTRUDER=1",
               "TEMP=140", "TARGET_TEMP=x", "X", "x", "Y", "E", "e", "S", "s", "R", "F", "-", "+", ".", "0", "5",
               "12", "220", "1.5", "-.5", "=", "_", "*", "[", "`", "{", "~", "@", "\"", "'", "\\", " ", " ", "  ",
               "\t", "\x1f", ";", "; c", "\x00", "\x7f", "\x01"]
LINE_STARTS = ["", "", "", " ", "\t", "\x1f", ";", "; CONFIG_BLOCK_START", "; EXECUTABLE_BLOCK_END", ";;"]
BREAKS = ["\n"] * 12 + ["\r\n"] * 3 + ["\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]


def _fuzz_texts(lines=120_000, per_text=400, seed=2154):
    rng = random.Random(seed)
    texts = []
    for _ in range(lines // per_text):
        parts = []
        for _ in range(per_text):
            parts.append(rng.choice(LINE_STARTS) + "".join(rng.choice(LINE_TOKENS) for _ in range(rng.randint(0, 8))))
            parts.append(rng.choice(BREAKS))
        texts.append("".join(parts))
    return texts


NATIVE_LINES = ["PRINT_START", "PRINT_START", "PRINT_END", "PRINT_END", "print_end", "PRINT_START BED=60",
                "T0", "T1", "T2", "T3", "T5", "t1", "M104 S220", "M104 T2 S240", "M109 S220", "M109 T1 S225",
                "M109 R230", "M104 S0", "M104 S300", "M109 S140", "M190 S60", "M140 S65", "M190 R60", "M140 S0",
                "G1 X1 E1", "G1 X2 E.5", "G1 X1 E-1", "G1 X3", "g1 x1 e1", "G0 X1 E1", "G2 X1 Y1 I1 E1", "G1E1",
                "G92 E0", "M106 S0", "M73 P1", "M204 S1000", "M83", "G90", "SET_PRINT_STATS_INFO CURRENT_LAYER=1",
                "SM_PRINT_AUTO_FEED EXTRUDER=1", "SM_PRINT_EXTRUDER_PREHEAT EXTRUDER=2 TEMP=140",
                "SM_PRINT_EXTRUDER_PREHEAT EXTRUDER=1", "SM_PRINT_START_LINE_EXTRUDER_1 TARGET_TEMP=225",
                "SM_PRINT_START_LINE TARGET_TEMP=220 INDEX=0", "SM_PRINT_START_LINE_EXTRUDER_0",
                "SM_PRINT_CHECK_SWITCH_EXTRUDER", "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=200",
                "TIMELAPSE_STOP", "BED_MESH_CALIBRATE", "START_PRINT", "; a comment", "", "G1 X1 E1 ; E-5",
                "M117 T3", "EXCLUDE_OBJECT_DEFINE NAME=a"]
MOVES = ["G1 X1 Y2 E0.05", "G1 X2 Y3 E.02", "G1 X3 Y1", "G0 X5 Y5", "G1 X1 E-0.8", "G1 X2 Y2 E0.0"]


def _random_native_files(count=300, seed=21540):
    rng = random.Random(seed)
    files = []
    for _ in range(count):
        lines = []
        for _ in range(rng.randint(1, 50)):
            lines.append(rng.choice(NATIVE_LINES))
            lines += [rng.choice(MOVES) for _ in range(rng.choice((0, 0, 1, 3, 8)))]
        files.append("\n".join(lines) + "\n" + rng.choice(("", CONFIG, CONFIG.replace("220,225", "230"))))
    return files


def _large_native_file(layers=600, moves_per_head=100):
    """A four-head native U1 file shaped like Snapmaker Orca output, with a tool change per head and layer."""
    out = ["; HEADER_BLOCK_START\n; HEADER_BLOCK_END\n; EXECUTABLE_BLOCK_START\nM73 P0 R12\nM106 S0\n"
           "SET_PRINT_AUTO_BED_LEVELING ENABLE=1\nPRINT_START\nM140 S60\nSM_PRINT_CHECK_SWITCH_EXTRUDER\n"]
    out += [f"SM_PRINT_AUTO_FEED EXTRUDER={head}\nSM_PRINT_EXTRUDER_PREHEAT EXTRUDER={head} TEMP=140\n"
            for head in range(4)]
    out.append("M190 S60\nT0\nM109 S220\nG90\nM83\nG92 E0\n")
    move = 0
    for layer in range(1, layers + 1):
        out.append(f";LAYER_CHANGE\n;Z:{layer * 0.2:.1f}\nG1 Z{layer * 0.2:.1f} F600\nM73 P{layer % 100}\n")
        for head in range(4):
            target = (220, 225, 240, 220)[head]
            out.append(f"M104 T{head} S{target}\nT{head}\nM109 T{head} S{target}\n;TYPE:Outer wall\nG1 F3000\n")
            for _ in range(moves_per_head):
                move += 1
                out.append(f"G1 X{100 + move % 70}.{move % 1000:03d} Y{100 + move * 7 % 70}.5 E0.0{move % 9 + 1}\n")
                if move % 11 == 0:
                    out.append(f"G1 X{110 + move % 50}.5 Y{120 + move % 40}.25 F12000\n;WIDTH:0.45\n")
    out.append("PRINT_END\nM73 P100 R0\nTIMELAPSE_STOP\n; EXECUTABLE_BLOCK_END\n" + CONFIG)
    return "".join(out)


RECORDER = textwrap.dedent("""
    import json, os
    import pytest
    from print_handy.printers.snapmaker import startup

    TEXTS = []

    @pytest.fixture(autouse=True)
    def _record_u1_texts(monkeypatch):
        for name in ("_commands", "_check_commands"):
            real = getattr(startup, name)

            def recording(text, _real=real):
                TEXTS.append(text)
                return _real(text)
            monkeypatch.setattr(startup, name, recording)

    def pytest_sessionfinish(session, exitstatus):
        unique = list(dict.fromkeys(t for t in TEXTS if isinstance(t, str)))
        with open(os.environ["U1_RECORDED_TEXTS"], "w", encoding="utf-8") as out:
            json.dump({"exitstatus": int(exitstatus), "texts": unique}, out)
""")


def _texts_the_u1_tests_check(tmp_path):
    """Every text the existing U1 test files hand to startup, recorded by running them in a subprocess."""
    (tmp_path / "u1_text_recorder.py").write_text(RECORDER)
    record = tmp_path / "texts.json"
    # CI runs this file inside a shard (PRINT_HANDY_TEST_SHARD); the child run must collect every U1 test,
    # not that shard's slice of them.
    env = {key: value for key, value in os.environ.items() if key != "PRINT_HANDY_TEST_SHARD"}
    env.update({"U1_RECORDED_TEXTS": str(record), "PRINT_HANDY_BOUNDS_IMPL": "python",
                "PYTHONPATH": os.pathsep.join(filter(None, [str(tmp_path), str(ROOT), os.environ.get("PYTHONPATH")]))})
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "u1_text_recorder",
                          *U1_TEST_FILES], cwd=ROOT, env=env, capture_output=True, text=True, timeout=110)
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    recorded = json.loads(record.read_text(encoding="utf-8"))
    assert recorded["exitstatus"] == 0
    return recorded["texts"]


# Differential: the native reading, check view and guard scan against the Python oracle.

def test_the_native_reading_equals_python_on_edge_cases_and_fixtures(native):
    assert native.U1_GCODE_VERSION == startup.U1_GCODE_VERSION
    texts = EDGE_CASES + _fixtures()
    assert sum(not t.isascii() for t in texts) >= 5 and len(texts) > 40
    for text in texts:
        _assert_same_reading(native, text)


def test_the_native_reading_equals_python_on_fuzzed_lines(native):
    texts = _fuzz_texts()
    assert sum(len(t.splitlines()) for t in texts) >= 100_000
    for text in texts:
        _assert_same_reading(native, text)


def test_every_check_answers_the_same_on_edge_cases_fixtures_and_random_native_files(native):
    texts = EDGE_CASES + _fixtures() + _random_native_files()
    assert sum(startup._parse_commands_python(t) != _reference_view(startup._parse_commands_python(t))
               for t in texts) > 100, "the random files must exercise the moves the view leaves out"
    for text in texts:
        _assert_same_answers(text)


def test_every_text_the_u1_test_files_check_answers_the_same(native, tmp_path):
    texts = _texts_the_u1_tests_check(tmp_path)
    assert len(texts) > 60
    for text in texts:
        _assert_same_reading(native, text)
        _assert_same_answers(text)


def test_a_large_generated_native_file_reads_and_answers_the_same(native):
    text = _large_native_file()
    commands = startup._parse_commands_python(text)
    assert len(commands) > 250_000
    assert native.u1_commands(text, False) == commands
    view = native.u1_commands(text, True)
    assert view == _reference_view(commands) and len(view) < len(commands) // 20
    _assert_same_answers(text)
    # A defect deep inside the print is still found: T2 is heated over its profile in a middle layer.
    middle = text.index("M104 T2 S240", len(text) // 2)
    broken = text[:middle] + "M104 T2 S260" + text[middle + len("M104 T2 S240"):]
    adapter = adapter_for("snapmaker.u1")
    with impl("native"):
        problems = guard.gcode_problems(broken, adapter)
    assert "T2 is heated to 260 C but its profile prints at 240 C" in problems, problems
    with impl("python"):
        assert guard.gcode_problems(broken, adapter) == problems


# The dispatcher: the real extension, the caches, and a fake module for the fallback rules.

def test_the_checks_use_the_native_reader_once_per_text(native, monkeypatch):
    """The twin of the single-pass test (#2147) for the native reader: one native reading per guard pass."""
    calls, python = [], []
    real = native.u1_commands
    monkeypatch.setattr(native, "u1_commands", lambda text, view: calls.append(view) or real(text, view))
    monkeypatch.setattr(startup, "_parse_commands_python", lambda text: python.append(text))
    monkeypatch.setattr(guard, "_numbers", lambda *a: python.append(a))
    adapter = adapter_for("snapmaker.u1")
    text = _large_native_file(layers=20)
    startup._load_native()
    calls.clear()  # the self-check
    problems = guard.gcode_problems(text, adapter)
    unverified = guard.unverified_facts(text, adapter)
    assert startup.is_native(text) and startup.used_heads(text, 4) == [0, 1, 2, 3]
    assert startup.head_nozzle_problems(text, adapter, 0.4) == []
    startup.approved_temperature_problems(text, adapter, (60, 60), (220, 225))
    guard.gcode_problems("".join(text), adapter)  # an equal text read again from disk
    assert any("loaded material per head was not supplied" in line for line in unverified), unverified
    assert calls == [True] and python == [], (calls, len(python))
    assert problems == guard.gcode_problems(text, adapter)


def test_two_texts_never_share_a_check_view(native):
    first, second = "PRINT_START\nT1\nPRINT_END\n", "PRINT_START\nT2\nPRINT_END\n"
    assert startup.used_heads(first, 4) == [1]
    assert startup.used_heads(second, 4) == [2]
    assert startup.used_heads(first, 4) == [1]
    for tool in (3, 0, 3):
        assert startup.used_heads("".join(["PRINT_START\nT", str(tool), "\nPRINT_END\n"]), 4) == [tool]
    view = startup._check_commands(first)
    assert isinstance(view, tuple) and startup._check_commands("".join([first])) is view
    with pytest.raises(TypeError):
        view[0] = (1, "T3")  # the point is that this fails


def test_the_full_reading_stays_available_and_shared(native):
    text = "PRINT_START\nT1\nG1 X1 E1\nG1 X2 E1\nPRINT_END\n"
    commands = startup._commands(text)
    assert commands == startup._parse_commands_python(text) and isinstance(commands, tuple)
    assert startup._commands(text) is commands
    assert startup._check_commands(text) == ((1, "PRINT_START"), (2, "T1"), (3, "G1 X1 E1"), (5, "PRINT_END"))


def _fake(monkeypatch, **attrs):
    module = types.ModuleType("print_handy.core._bounds_native")
    module.U1_GCODE_VERSION = startup.U1_GCODE_VERSION

    oracle = startup._parse_commands_python  # not a counting stand-in a test puts in later

    def commands(text, view):
        full = oracle(text)
        return _reference_view(full) if view else full

    def guard_scan(text, markers, heaters):
        return [guard._has_marker(text, m) for m in markers], [guard._numbers(text, c) for c in heaters]
    module.u1_commands, module.u1_guard_scan = commands, guard_scan
    for name, value in attrs.items():
        setattr(module, name, value)
    monkeypatch.setitem(sys.modules, "print_handy.core._bounds_native", module)
    import print_handy.core as core
    monkeypatch.setattr(core, "_bounds_native", module, raising=False)
    return module


def _counting_python(monkeypatch):
    calls = []
    real = startup._parse_commands_python

    def counted(text):
        calls.append(text)
        return real(text)
    monkeypatch.setattr(startup, "_parse_commands_python", counted)
    return calls


SAMPLE = "PRINT_START\nT1\nM109 S220\nG1 X1 E1\nG1 X2 E1\nPRINT_END\n"


def test_a_verified_fake_module_is_used(monkeypatch):
    _fake(monkeypatch)
    calls = _counting_python(monkeypatch)
    assert startup.used_heads(SAMPLE, 4) == [1]
    assert startup._parse_commands(SAMPLE) == startup._parse_commands_python(SAMPLE)
    assert len(calls) == 1, "only the direct oracle call read the text in Python"


def test_a_version_mismatch_falls_back(monkeypatch):
    _fake(monkeypatch, U1_GCODE_VERSION=startup.U1_GCODE_VERSION + 1)
    calls = _counting_python(monkeypatch)
    assert startup.used_heads(SAMPLE, 4) == [1]
    assert calls


def test_a_self_check_mismatch_falls_back(monkeypatch):
    _fake(monkeypatch, u1_commands=lambda text, view: ())
    calls = _counting_python(monkeypatch)
    assert startup.used_heads(SAMPLE, 4) == [1]
    assert calls


def test_a_guard_scan_self_check_mismatch_falls_back(monkeypatch):
    _fake(monkeypatch, u1_guard_scan=lambda text, markers, heaters: ([False] * len(markers), [[]] * len(heaters)))
    numbers = []
    real = guard._numbers
    monkeypatch.setattr(guard, "_numbers", lambda text, command: numbers.append(command) or real(text, command))
    problems = guard.gcode_problems("START_PRINT\nM104 S999\n", adapter_for("snapmaker.u1"))
    assert numbers == list(guard._HEATER_COMMANDS)
    assert any("START_PRINT" in p for p in problems) and any("M104 target 999" in p for p in problems)


def test_a_native_error_falls_back_and_sticks(monkeypatch):
    module = _fake(monkeypatch)
    calls = _counting_python(monkeypatch)
    assert startup.used_heads(SAMPLE, 4) == [1]  # verified and used
    seen = len(calls)

    def boom(*args):
        raise ValueError("native defect")
    module.u1_commands = boom
    assert startup.used_heads(SAMPLE.replace("T1", "T2"), 4) == [2]
    module.u1_commands = lambda text, view: ((1, "T3"),)
    assert startup.used_heads(SAMPLE.replace("T1", "T0"), 4) == [0], "the native path stays off"
    assert len(calls) == seen + 2


def test_a_guard_scan_error_falls_back(monkeypatch):
    module = _fake(monkeypatch)

    def boom(*args):
        raise ValueError("native defect")
    module.u1_guard_scan = boom
    assert any("M104 target 999" in p for p in guard.gcode_problems("M104 S999\n", adapter_for("snapmaker.u1")))
    assert startup._native_broken


def test_non_ascii_text_never_reaches_the_native_code(monkeypatch):
    seen = []
    module = _fake(monkeypatch)
    real_commands, real_scan = module.u1_commands, module.u1_guard_scan
    module.u1_commands = lambda text, view: seen.append(text) or real_commands(text, view)
    module.u1_guard_scan = lambda text, *a: seen.append(text) or real_scan(text, *a)
    startup.used_heads(SAMPLE, 4)
    before = len(seen)
    adapter = adapter_for("snapmaker.u1")
    for text in ("PRINT_START\nT1 ; caf\u00e9\nPRINT_END\n", "PRINT_START\nT\u0661\nPRINT_END\n",
                 "PRINT_START\u2028T1\nPRINT_END\n"):
        with impl("python"):
            expected = (startup.used_heads(text, 4), guard.gcode_problems(text, adapter))
        assert (startup.used_heads(text, 4), guard.gcode_problems(text, adapter)) == expected
    assert len(seen) == before


def test_the_python_setting_never_touches_native(monkeypatch):
    def refuse(*a):
        raise AssertionError("native used")
    _fake(monkeypatch, u1_commands=refuse, u1_guard_scan=refuse)
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "python")
    assert startup.used_heads(SAMPLE, 4) == [1]
    assert guard.gcode_problems(SAMPLE, adapter_for("snapmaker.u1")) is not None


def test_the_native_setting_raises_instead_of_falling_back(monkeypatch):
    _fake(monkeypatch, U1_GCODE_VERSION=0)
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "native")
    with pytest.raises(RuntimeError, match="native U1 G-code reader required"):
        startup.used_heads(SAMPLE, 4)
    with pytest.raises(RuntimeError, match="native U1 G-code reader required"):
        startup.used_heads(SAMPLE, 4)


def test_the_native_setting_raises_when_the_extension_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "print_handy.core._bounds_native", None)
    import print_handy.core as core
    monkeypatch.delattr(core, "_bounds_native", raising=False)
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "native")
    with pytest.raises(RuntimeError, match="native U1 G-code reader required"):
        startup._parse_commands(SAMPLE)
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "auto")
    startup._reset_native_cache()
    assert startup._parse_commands(SAMPLE) == startup._parse_commands_python(SAMPLE)


def test_the_native_setting_still_reads_non_ascii_text_in_python(monkeypatch):
    """By design, as for the bounds parser: the port covers ASCII only, so non-ASCII text is read in Python."""
    module = _fake(monkeypatch)
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "native")
    assert startup.used_heads(SAMPLE, 4) == [1]  # verified and used for ASCII

    def refuse(*a):
        raise AssertionError("non-ASCII text reached the native code")
    module.u1_commands = module.u1_guard_scan = refuse
    text = "PRINT_START\nT2 ; caf\u00e9\nPRINT_END\n"
    assert startup.used_heads(text, 4) == [2]
    assert guard.gcode_problems(text, adapter_for("snapmaker.u1")) is not None


def test_keyboard_interrupt_is_never_swallowed(monkeypatch):
    module = _fake(monkeypatch)
    startup.used_heads(SAMPLE, 4)

    def interrupt(*a):
        raise KeyboardInterrupt
    module.u1_commands = interrupt
    with pytest.raises(KeyboardInterrupt):
        startup.used_heads(SAMPLE.replace("T1", "T2"), 4)
