"""The U1 guard reads a file's commands once (#2147). No printer, network or slicer.

One guard pass asked startup for the same file's command list about eight times (is_native,
native_problems twice, used_heads, ...), each a full parse of every line: on a 1.28M-line U1 file
that was most of the launch check. The list is now kept for the last text parsed, so these tests
pin that the parse runs once per text, that a different text is never served another's commands,
and that the Klipper reading of each line (_spaced) is unchanged.
"""
import pytest

from print_handy.printers.snapmaker import guard, startup

from .test_adapters import adapter_for

CONFIG = ("; CONFIG_BLOCK_START\n; nozzle_diameter = 0.4,0.4,0.4,0.4\n; filament_type = PLA;PLA;PLA;PLA\n"
          "; nozzle_temperature = 220,220,220,220\n; nozzle_temperature_initial_layer = 220,220,220,220\n"
          "; CONFIG_BLOCK_END\n")


def _large_native_file(moves=50_000):
    """A native U1 file shaped like Snapmaker Orca output, with `moves` extruding moves on T1."""
    body = "".join(f"G1 X{10 + i % 200}.5 Y{10 + i % 150}.25 E0.0{i % 9 + 1}\n;WIDTH:0.42\n"
                   for i in range(moves // 2))
    return ("; HEADER_BLOCK_START\n; HEADER_BLOCK_END\n; EXECUTABLE_BLOCK_START\nM73 P0 R12\nM106 S0\n"
            "PRINT_START\nM140 S60\nM190 S60\nT1\nM104 S220\nM109 S220\nG90\nM83\nG92 E0\n"
            f"{body}PRINT_END\nM73 P100 R0\n; EXECUTABLE_BLOCK_END\n{CONFIG}")


@pytest.fixture
def fresh_cache(monkeypatch):
    # A text another test parsed last must not count as already parsed here.
    monkeypatch.setattr(startup, "_last_parsed", None, raising=False)


def test_guard_and_launch_checks_parse_a_large_native_file_once(monkeypatch, fresh_cache):
    adapter = adapter_for("snapmaker.u1")
    text = _large_native_file()
    executable = sum(1 for line in text.split("; EXECUTABLE_BLOCK_END")[0].splitlines()
                     if line.strip() and not line.lstrip().startswith(";"))
    assert executable > 25_000
    calls = []
    spaced = startup._spaced

    def counting(line):
        calls.append(line)
        return spaced(line)

    monkeypatch.setattr(startup, "_spaced", counting)
    # Everything the guard and the launch check (gcode/verify.py) ask of one U1 file.
    problems = guard.gcode_problems(text, adapter)
    unverified = guard.unverified_facts(text, adapter)
    assert startup.is_native(text)
    assert startup.used_heads(text, adapter.tool_count) == [1]
    assert startup.head_nozzle_problems(text, adapter, 0.4) == []
    assert startup.approved_temperature_problems(text, adapter, (60, 60), (220, 220)) == []
    assert problems == []
    assert any("loaded material per head was not supplied" in line for line in unverified)
    # One Klipper reading per executable line: the file was parsed once, not once per check.
    assert len(calls) == executable, f"{len(calls)} line readings for {executable} executable lines"


def test_two_texts_of_the_same_length_do_not_share_commands(fresh_cache):
    first = "PRINT_START\nT1\nPRINT_END\n"
    second = "PRINT_START\nT2\nPRINT_END\n"
    assert len(first) == len(second)
    assert startup.used_heads(first, 4) == [1]
    assert startup.used_heads(second, 4) == [2]
    assert startup.used_heads(first, 4) == [1]
    # A text built anew (another object, possibly at a recycled address) is read from its own bytes.
    for tool in (3, 0, 3):
        assert startup.used_heads("".join(["PRINT_START\nT", str(tool), "\nPRINT_END\n"]), 4) == [tool]


def test_shared_commands_cannot_be_changed_by_a_caller(fresh_cache):
    text = "PRINT_START\nT1\nPRINT_END\n"
    commands = startup._commands(text)
    assert isinstance(commands, tuple)
    assert startup._commands(text) is commands
    assert startup._commands("".join(["PRINT_START\nT1", "\nPRINT_END\n"])) == commands
    with pytest.raises(TypeError):
        commands[0] = (1, "T3")  # noqa: the point is that this fails


@pytest.mark.parametrize("line,reading", [
    ("G1X10Y10E1", "G1 X10 Y10 E1"),
    ("G1X10Y10E.5", "G1 X10 Y10 E.5"),
    ("g1 x20 y20 e1", "G1 X20 Y20 E1"),
    ("G1  X10\tY10", "G1 X10 Y10"),
    ("G1 X10 Y10 E1", "G1 X10 Y10 E1"),
    ("m104 t2 s220", "M104 T2 S220"),
    ("M104T2S300", "M104 T2 S300"),
    ("T1", "T1"),
    ("t1", "T1"),
    ("M117 hello world", "M117 hello world"),
    ("m117 Hello  World", "M117 Hello  World"),
    ("M118 x y", "M118 x y"),
    ("print_start", "PRINT_START"),
    ("sm_print_auto_feed extruder=1", "SM_PRINT_AUTO_FEED extruder=1"),
    ("SET_HEATER_TEMPERATURE HEATER=extruder TARGET=200", "SET_HEATER_TEMPERATURE HEATER=extruder TARGET=200"),
])
def test_klipper_reading_of_a_line_is_unchanged(line, reading):
    assert startup._spaced(line) == reading


def test_comment_lines_and_inline_comments_are_not_commands(fresh_cache):
    text = "; a comment\n\n   ; an indented comment\n;G1 X1 E1\nG1 X1 ; E5\nG1;\nm104 s200 ; hot\n"
    assert list(startup._commands(text)) == [(5, "G1 X1"), (6, "G1"), (7, "M104 S200")]


@pytest.mark.parametrize("marker,cut", [
    ("; CONFIG_BLOCK_START", True),
    ("; EXECUTABLE_BLOCK_END", True),
    ("; CONFIG_BLOCK_START extra", True),
    (";CONFIG_BLOCK_START", False),
    ("  ; CONFIG_BLOCK_START", False),
    ("; CONFIG_BLOCK_STARTS", False),
])
def test_commands_stop_at_the_config_block_exactly(marker, cut, fresh_cache):
    text = f"PRINT_START\nT1\n{marker}\nT3\nPRINT_END\n"
    expected = [(1, "PRINT_START"), (2, "T1")] + ([] if cut else [(4, "T3"), (5, "PRINT_END")])
    assert list(startup._commands(text)) == expected
