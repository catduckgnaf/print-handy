"""Reading the tool map finds its line without walking the file (post-slice and launch checks).

``tool_map.parse`` used to split the whole G-code into lines and test every one of them for the map
prefix: about 0.1 s on a 25 MB plate, and one mapped job reads its map at verification, for the
Ready summary, twice at launch and again for the start record. It now searches for the prefix and
checks only that a line starts there. ``_old_parse`` is a frozen copy of the walk: both must give
the same map, the same refusal type and the same words on every text.
"""
import random

import pytest

from print_handy.gcode import tool_map
from print_handy.printers.flashforge.zmod import multicolor_contract as contract
from tests.pipeline.test_multicolor_contract import sparse_artifact, state

MAP = tool_map.format_line({"0": tool_map.entry(1, 10), "2": tool_map.entry(3)})
OTHER = tool_map.format_line({"0": tool_map.entry(2)})
OLD = '; hermes_tool_slots = {"0":{"physical_slot":1}}'
# Everything str.splitlines() breaks on, and characters close to them that it does not.
BREAKS = ["\n", "\r\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
NOT_BREAKS = ["", " ", "\t", "\x1f", "\xa0", "\u200b", ";", "\0"]


def _old_parse(text):
    """tool_map.parse without ``lines``, as it was: every line of the file is visited."""
    text = text or ""
    found = [line[len(tool_map.PREFIX):] for line in text.splitlines() if line.startswith(tool_map.PREFIX)]
    if not found:
        if tool_map._OLD_PREFIX in text and any(
                line.startswith(tool_map._OLD_PREFIX) for line in text.splitlines()):
            raise tool_map.StaleToolMap()
        return None
    if len(found) != 1:
        raise tool_map.ToolMapError("duplicate tool mapping metadata")
    return tool_map._decode(found[0])


def _outcome(parse, text):
    try:
        return parse(text)
    except Exception as exc:
        return type(exc), str(exc)


def _same(text):
    expected = _outcome(_old_parse, text)
    assert _outcome(tool_map.parse, text) == expected, repr(text)
    return expected


class NoLineWalk(str):
    """A G-code text whose lines cannot all be listed."""

    def splitlines(self, *args, **kwargs):
        raise AssertionError("the whole file was split into lines to find the map")

    def split(self, *args, **kwargs):
        raise AssertionError("the whole file was split into lines to find the map")


def test_the_map_is_found_without_splitting_the_file():
    moves = "G1 X1 Y1 E.1\n" * 50
    assert tool_map.parse(NoLineWalk(moves + MAP + "\n" + moves)) == {
        "0": {"physical_slot": 1, "spoolman_id": 10}, "2": {"physical_slot": 3}}
    assert tool_map.parse(NoLineWalk(moves)) is None
    with pytest.raises(tool_map.StaleToolMap):
        tool_map.parse(NoLineWalk(moves + OLD + "\n" + moves))


def test_the_launch_map_check_does_not_split_the_file():
    """The check launch and verification run on an AD5X file, on a finalized-shaped text."""
    st = state()
    text = tool_map.format_line({"0": tool_map.entry(1), "2": tool_map.entry(3)}) + "\n" \
        + sparse_artifact([0, 2], ["PLA", "PLA", "PLA"])
    assert contract.embedded_mapping(NoLineWalk(text), st) == {"0": 1, "2": 3}


@pytest.mark.parametrize("line", [MAP, OLD])
def test_every_line_break_starts_a_line_and_nothing_else_does(line):
    for before in BREAKS + NOT_BREAKS:
        for after in BREAKS + NOT_BREAKS:
            for text in (before + line + after, f"G1 X1{before}{line}{after}G1 X2\n"):
                _same(text)


def test_edge_cases_keep_the_old_answer():
    prefix, old = tool_map.PREFIX, tool_map._OLD_PREFIX
    assert _same(None) is None and _same("") is None
    for text in (prefix, prefix + "\n", "\n" + prefix, old, prefix[:-1], prefix + "{}", prefix + "[]", prefix + "{",
                 prefix + "null", prefix + '{"0":1}', prefix + '{"0":{}}', prefix + '{"0":{"physical_slot":"x"}}',
                 " " + MAP, ";" + MAP, "G1 X1 " + MAP, MAP.upper(), MAP + MAP, MAP + " ; note", MAP + "\r\r\n",
                 MAP + "\n" + MAP, MAP + "\n" + OTHER, MAP + "\r" + MAP + "\r" + MAP, "x" + MAP + "\n" + MAP,
                 OLD + "\n" + MAP, MAP + "\n" + OLD, "x" + OLD, "x" + OLD + "\n" + OLD, OLD + "\n" + OLD,
                 "; caf\u00e9\n" + MAP + "\nM117 \U0001f600\n", MAP + "\nM117 \udcff\n"):
        _same(text)


def test_fuzzed_files_keep_the_old_answer():
    rng = random.Random(1476)
    pieces = [MAP, OTHER, OLD, tool_map.PREFIX, tool_map._OLD_PREFIX, tool_map.PREFIX + "{bad", MAP[:-3],
              "G1 X10.5 Y20 E.03", "T1", "; filament_type = PLA;PLA", "; ", "M117 caf\u00e9", "\0"]
    kinds = set()
    for _ in range(20000):
        text = "".join(rng.choice(pieces if rng.random() < 0.55 else BREAKS + NOT_BREAKS)
                       for _ in range(rng.randrange(1, 12)))
        outcome = _same(text)
        kinds.add(outcome if isinstance(outcome, tuple) else type(outcome))
    # The fuzz reached a map, no map, and each of the three refusals.
    assert len(kinds) == 5, kinds
