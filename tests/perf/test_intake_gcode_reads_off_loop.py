"""Large plate G-code is parsed once and never on the bot's event loop (2026-12-17, Snapmaker U1).

A 57 MB U1 plate was parsed on the loop for the spool projection (14 s before the Ready
question) and again after the start tap (estimate, start targets, per-part breakdown), long
enough that Discord's heartbeat was blocked for over ten seconds. Temp files only.
"""
import ast
import inspect
import os
import textwrap

from print_handy.core import prepared_intake
from print_handy.runtime import discord_print_summary as dps

PLATE = textwrap.dedent("""\
    ; HEADER
    M83
    EXCLUDE_OBJECT_START NAME=part_a
    G1 X1 E2.0
    G1 X2 E1.0
    EXCLUDE_OBJECT_END NAME=part_a
    EXCLUDE_OBJECT_START NAME=part_b
    G1 X3 E4.0
    EXCLUDE_OBJECT_END NAME=part_b
    """)


def test_object_extrusion_is_parsed_once_per_unchanged_file(tmp_path, monkeypatch):
    plate = tmp_path / "plate_1.gcode"
    plate.write_text(PLATE)
    dps._EXTRUSION_MEMO.clear()
    calls = []
    real = dps._parse_object_extrusion
    monkeypatch.setattr(dps, "_parse_object_extrusion", lambda path: calls.append(path) or real(path))
    first = dps._object_extrusion(str(plate))
    first["mutated"] = 1.0  # a caller's copy never reaches the memo
    second = dps._object_extrusion(str(plate))
    assert len(calls) == 1 and "mutated" not in second and second
    # A rewritten file (new size and mtime) is parsed again.
    plate.write_text(PLATE + "EXCLUDE_OBJECT_START NAME=part_c\nG1 X4 E1.0\nEXCLUDE_OBJECT_END NAME=part_c\n")
    os.utime(plate, ns=(1, 1))
    third = dps._object_extrusion(str(plate))
    assert len(calls) == 2 and third != second


def test_missing_file_is_empty_and_not_memoized(tmp_path):
    dps._EXTRUSION_MEMO.clear()
    assert dps._object_extrusion(str(tmp_path / "missing.gcode")) == {}
    assert dps._object_extrusion(None) == {}
    assert not dps._EXTRUSION_MEMO


def test_gcode_head_reads_only_the_first_lines(tmp_path):
    plate = tmp_path / "plate_1.gcode"
    plate.write_text("".join(f"G1 X{i}\n" for i in range(10)))
    assert prepared_intake._gcode_head(plate, 3) == "G1 X0\nG1 X1\nG1 X2\n"


def _sync_calls(func, names):
    """Calls to ``names`` in ``func`` that are not inside owned_worker.in_thread(...).

    Plain asyncio.to_thread does not count: a Stop cancels its await but not the
    thread, which can still be reading the G-code while the step is torn down.
    """
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    threaded = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "in_thread"):
            for inner in ast.walk(node):
                threaded.add(id(inner))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and id(node) not in threaded:
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in names:
                found.append(name)
    return found


def test_large_gcode_work_is_threaded_in_the_intake_flow():
    heavy = {"_sliced_spool_manifest", "format_estimate_breakdown", "gcode_estimate_s",
             "start_targets_text", "_variant_estimate_str", "embedded_mapping"}
    assert _sync_calls(prepared_intake._spool_projection_text, heavy) == []
    assert _sync_calls(prepared_intake._prepare_link, heavy) == []
