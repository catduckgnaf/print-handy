"""The slot relabel hands only its candidate lines to Python, with the results of the whole-file loops.

The relabel decides which spool prints which color, so ``_old_used_tools`` and
``_old_relabel`` are frozen copies of the loops that split every line; the
helpers they call per line did not change.
"""
import hashlib
import random
import sys

import pytest

from print_handy.core import tool_renumber
from print_handy.core.tool_renumber import (
    _LIST_LINE, _TOOL_LINE, _USAGE_KEYS, COLOR_PREFIX, LIST_KEYS, _nonzero_entries, _relabel_list, map_line, tool_map)

MOVES = {"0": 3, "1": 1, "2": 4}
MAP = '; print_handy_tool_slots = {"0":{"physical_slot":3},"1":{"physical_slot":1,"spoolman_id":7}}'
# Every line boundary str.splitlines() knows; relabel itself splits on "\n" only.
BREAKS = ["\n", "\r\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


def _old_used_tools(text):
    tools, mapped, colored, usage = set(), None, set(), None
    for line in text.splitlines():
        head = line.lstrip(' \t')[:1]
        if head == 'T':
            m = _TOOL_LINE.match(line)
            if m:
                tools.add(int(m.group(2)))
        elif head == ';' and not tools:
            if map_line.is_map_line(line):
                try:
                    mapped = {int(k) for k in map_line.parse_line(line)}
                except (map_line.ToolMapError, ValueError):
                    mapped = set()
            elif line.lower().startswith(COLOR_PREFIX):
                tool = line[len(COLOR_PREFIX):].partition('|')[0].strip()
                if tool.isdigit():
                    colored.add(int(tool))
            elif usage is None:
                m = _LIST_LINE.match(line)
                if m and m.group(1) in _USAGE_KEYS:
                    usage = _nonzero_entries(m.group(2))
    if tools:
        return tools
    named = mapped if mapped is not None else colored
    if not named:
        return usage or set()
    if usage and usage != named:
        return set()
    return named


def _old_relabel(text, mapping, used, slots=4):
    relabel_map = tool_map(mapping, used, slots)
    if relabel_map is None:
        return None, None
    identity = {str(new): new + 1 for new in relabel_map.values()}
    if all(old == new for old, new in relabel_map.items()):
        return text, identity
    md5_line = None
    body = text
    if body.startswith('; MD5:'):
        md5_line, _, body = body.partition('\n')
    lines = body.split('\n')
    selected = set()
    for i, line in enumerate(lines):
        head = line.lstrip(' \t')[:1]
        if head == 'T':
            m = _TOOL_LINE.match(line)
            if m and int(m.group(2)) in relabel_map:
                selected.add(int(m.group(2)))
                lines[i] = f"{m.group(1)}T{relabel_map[int(m.group(2))]}{m.group(3)}"
        elif head == ';':
            if map_line.is_map_line(line):
                cr = '\r' if line.endswith('\r') else ''
                try:
                    data = map_line.parse_line(line)
                    moved = {str(relabel_map.get(int(k), int(k))): v for k, v in data.items()}
                except (map_line.ToolMapError, ValueError):
                    return None, None
                lines[i] = map_line.format_line(moved) + cr
            elif line.lower().startswith(COLOR_PREFIX):
                tool, bar, rest = line[len(COLOR_PREFIX):].partition('|')
                if bar and tool.strip().isdigit() and int(tool) in relabel_map:
                    lines[i] = f"{line[:len(COLOR_PREFIX)]}{relabel_map[int(tool)]}|{rest}"
            else:
                m = _LIST_LINE.match(line)
                if m:
                    lines[i] = f"; {m.group(1)} = {_relabel_list(m.group(1), m.group(2), relabel_map)}{m.group(3)}"
    if any(old != new and old not in selected for old, new in relabel_map.items()):
        return None, None
    body = '\n'.join(lines)
    if md5_line is not None:
        cr = '\r' if md5_line.endswith('\r') else ''
        return '; MD5:' + hashlib.md5(body.encode('utf-8')).hexdigest() + cr + '\n' + body, identity
    return body, identity


def _result(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except Exception as exc:
        return type(exc), str(exc)


def _check(text, mapping=MOVES, slots=4):
    """Both functions agree with the old loops, errors included; returns (used, relabel result)."""
    used = _result(tool_renumber.used_tools, text)
    assert used == _result(_old_used_tools, text), ascii(text)
    # The relabel is also tried with tools the file does not name.
    for tools in ([used] if isinstance(used, set) else []) + [{0, 1}, {1}]:
        new = _result(tool_renumber.relabel, text, mapping, tools, slots=slots)
        old = _result(_old_relabel, text, mapping, tools, slots=slots)
        assert new == old, ascii(text)
        assert (new[0] is text) == (old[0] is text)
    return used, _result(tool_renumber.relabel, text, mapping, used, slots=slots) if isinstance(used, set) else None


class _CountingText(str):
    """A G-code text that records every whole-file split."""
    splits = 0

    def splitlines(self, *args):
        type(self).splits += 1
        return super().splitlines(*args)

    def split(self, *args):
        type(self).splits += 1
        return super().split(*args)


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_the_relabel_never_splits_the_whole_file(monkeypatch, eol):
    _CountingText.splits = 0
    checked = []
    is_map_line = map_line.is_map_line
    monkeypatch.setattr(map_line, "is_map_line", lambda line: checked.append(line) or is_map_line(line))
    layer = [";TYPE:Outer wall", ";WIDTH:0.42", "G1 X1 Y1 E0.1", "M104 S220 T0"] * 1000
    text = _CountingText(eol.join([MAP, *layer, "T0", *layer, "T1", *layer]) + eol)
    used = tool_renumber.used_tools(text)
    out, identity = tool_renumber.relabel(text, MOVES, used)
    assert used == {0, 1} and identity == {"2": 3, "0": 1}
    assert [line for line in out.split(eol) if line[:1] == "T"] == ["T2", "T0"]
    assert _CountingText.splits == 0, "the relabel split a whole G-code into lines"
    assert len(checked) <= 4, f"{len(checked)} comment lines were checked for one tool map line"


def test_every_line_boundary_python_knows_is_covered():
    known = {chr(c) for c in range(sys.maxunicode + 1) if len(f"a{chr(c)}b".splitlines()) > 1}
    assert known == {b for b in BREAKS if len(b) == 1}


@pytest.mark.parametrize("brk", BREAKS)
def test_line_endings_match_the_old_loops(brk):
    lines = [MAP, "; zmod_color_data = 0|#FFFFFF|PLA", "; filament used [g] = 1.5, 2.5", "M104 S215 T0", "T0",
             "G1 X1", " \tT1 ; second", "T0"]
    for text in (brk.join(lines), brk.join(lines) + brk, brk + brk.join(lines), "G1 X1\n" + brk.join(lines),
                 "\n".join(lines[:4]) + brk + "\n".join(lines[4:]), brk.join(lines[:4]), "\n".join(lines) + brk, brk):
        assert isinstance(_check(text)[0], set)
        _check("; MD5:0\r\n" + text)
        _check("; MD5:0" + text)
    assert tool_renumber.used_tools(f"G1 X1{brk}T1{brk}G1 X2") == {1}


@pytest.mark.parametrize("text", [
    "", "\n", "\r", "T", "T0", ";", "; ", "; MD5:", "; MD5:0", "; MD5:0\n", "; MD5:0\nT0\nT1",
    "T0\nT1\n; thumbnail begin 2x2 8\n; T0T1T2==\n;T1\n; T1\n; thumbnail end\n",
    "  T0\nT1  \n\tT0\t; T1\nT1;c\nT0 X1\nT0T1\nt0\nT 0\nT-1\nT0 ; a\rT1\n",
    "T0\nT1\nM104 S215 T1\nM109 T1 S215\n M104 T0\nM620 S0A\nT255\nM621 S0A\nM620 S255\nT1000\nT1\n",
    "T0\nT3\n", "T0\nT1\nT2\nT9\n", "TIMELAPSE_TAKE_FRAME\nT0\nT1\nTURN_OFF_HEATERS\n",
    "T00\nT01\n", "T\u0661\nT0\nT\u00b2\n", "; caf\u00e9 \u2603\nT0 ; \u2603\nT1\n",
    "; zmod_color_data = \u00b2|#FFFFFF|PLA\nT0\nT1\n", "T0\nT1\n; zmod_color_data = \u00b2|#FFFFFF|PLA\n",
    "T0\nT1\n; ZMOD_Color_Data = 1|#FFFFFF|PLA\n ; zmod_color_data = 1|x\n;zmod_color_data = 1|x\n",
    MAP, MAP + "\nT0\nT1", MAP + "\n" + MAP + "\nT0\nT1\n", " " + MAP + "\nT0\nT1\n", "T0\nT1\n" + MAP + "\r",
    "; print_handy_tool_slots = {\nT0\nT1\n", "T0\nT1\n; print_handy_tool_slots = {\"x\":{\"physical_slot\":1}}\n",
    "; hermes_tool_slots = {}\nT0\nT1\n", "T0\nT1\n; hermes_tool_slots = {}\n",
    "T" + "1" * 5000, "T0\nT1\nT" + "1" * 5000,
    "; print_handy_tool_slots = " + "[" * 200_000 + "\nT0\nT1\n", "T0\nT1\n; print_handy_tool_slots = " + "[" * 200_000,
], ids=lambda text: ascii(text)[:40])
def test_special_texts_match_the_old_loops(text):
    for mapping in (MOVES, {"0": 1, "1": 2}, {"0": 2, "1": 1}, {"0": 2, "1": 2}, {"0": 5, "1": 1}, {"0": 3}, {}, None):
        _check(text, mapping)


def test_every_list_line_is_relabeled():
    for key in LIST_KEYS:
        sep = ", " if "used" in key or "cost" in key else ";"
        _, (out, _) = _check(f"T0\nT1\n; {key} = 1{sep}2\n")
        assert out == f"T2\nT0\n; {key} = 2{sep}{'0' if sep == ', ' else 1}{sep}1\n"


def test_fuzzed_texts_match_the_old_loops():
    rng = random.Random(1648)
    pieces = [MAP, MAP.replace("print_handy", "hermes"), MAP[:40], "; zmod_color_data = 0|#FFFFFF|PLA",
              "; ZMOD_COLOR_DATA = 1|#161616|PLA", "; zmod_color_data = 2", "; filament used [g] = 1.50, 0, 2",
              "; filament used [mm] = 0, 3", "; filament_colour = #FFFFFF;#161616", '; filament_type = "A;B";PLA;PETG',
              "; filament cost = 1", "M104 S215 T0", "M109 S220 T1", "M620 S1A", "M621 S1A", "T1000", "T255",
              ";TYPE:Outer wall", "; iVBORT0T1", "; caf\u00e9", "\u2603", "TIMELAPSE", "G1 X1 E1", "; MD5:abc",
              "T0", "T0", "T1", "T1", "T2", "T3", "T\u0661", "T", "0", "1", ";", " ", "\t", " ; T1", "|", " = "]
    maps = [MOVES, {"0": 1, "1": 2, "2": 3}, {"0": 2, "1": 1}, {"0": 2, "1": 2}, {"1": 4}, {"0": {"physical_slot": 4}}]
    outcomes = {"moved": 0, "same": 0, "refused": 0}
    for _ in range(20_000):
        # Mostly clean files with one ending, so a relabel happens often; the rest mix every boundary.
        breaks = [rng.choice(["\n", "\r\n"])] if rng.random() < 0.6 else BREAKS + ["\n"] * 8 + ["", ""]
        text = "".join(rng.choice(pieces) + rng.choice(breaks) for _ in range(rng.randrange(12)))
        if rng.random() < 0.2:
            text = "; MD5:abc" + rng.choice(BREAKS) + text
        _, result = _check(text, rng.choice(maps))
        outcomes["refused" if result == (None, None) else "same" if result[0] == text else "moved"] += 1
    assert min(outcomes.values()) > 500, outcomes
