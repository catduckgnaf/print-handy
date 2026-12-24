"""Asking which plate prints next reads each plate's G-code once, never on the bot's event loop.

The question describes every plate that is left, and describing one plate looked its job up and
read every plate of that job: N plates cost N x N whole-file reads, on the loop. Eight 25 MB
plates held every chat and button for 13 s or more before the question appeared. Temp files only.
"""
import asyncio
import builtins
import json
import os
import threading
from collections import Counter
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.core import prepared_intake
from print_handy.runtime import discord_print_summary as dps
from print_handy.runtime import print_next
from tests.runtime.test_print_next import load_plugin

from .test_color_intake import state
from .test_prepared_intake import Adapter, _split_env, env  # noqa: F401 (fixture)

PLATES = 20  # more than any small cache would hold: a cache that evicts inside one job rereads it
TAIL = ("; filament used [g] = 1.25, {grams}\n; total filament used [g] = {grams}\n"
        "; estimated printing time (normal mode) = 1h {minutes}m 0s\n")


def _plate_text(number):
    return "G1 X1 E1\n" + TAIL.format(grams=f"{number}.50", minutes=number)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A sliced job whose plates each print with two slots, and the plan that prints them."""
    folder = tmp_path / "archive" / "kit--abc"
    folder.mkdir(parents=True)
    rows, parts, names, choices = [], [], [], {}
    for n in range(1, PLATES + 1):
        gcode = folder / f"plate_{n}.gcode"
        gcode.write_text(_plate_text(n))
        keys = [f"a{n}", f"b{n}"]
        rows.append({"gcode": str(gcode), "plate_id": n, "part_keys": keys, "slot": [1, 2],
                     "tool_mapping": {"0": 1, "1": 2}})
        for slot, key in enumerate(keys, 1):
            names.append({"key": key, "name": f"{key}.stl"})
            choices[key] = {"slot": slot, "color_name": ("Black", "White")[slot - 1], "material": "PLA"}
        parts.append({"id": f"plate{n}", "label": f"Part {n}", "plate": n, "quantity": 1,
                      "completed_quantity": 0, "status": "planned", "gcode_file": gcode.name,
                      "job_json": str(folder / "JOB.json"), "gcode_path": str(gcode)})
    (folder / "JOB.json").write_text(json.dumps({
        "title": "Kit", "gcode": rows[0]["gcode"], "derived_plates": rows,
        "color_manifest": {"parts": names}, "color_decisions": {"choices": choices}}))
    monkeypatch.setattr(dps, "ARCHIVE", tmp_path / "archive")
    monkeypatch.setattr(print_next, "ARCHIVE", tmp_path / "archive")
    getattr(dps, "_PLATE_FACTS_MEMO", {}).clear()
    return S(folder=folder, plan={"plan_id": "kit", "title": "Kit", "parts": parts})


@pytest.fixture
def reads(monkeypatch):
    """(file name, was it on the main thread) for each G-code the summary module opens."""
    seen = []

    def counted(path, *args, **kwargs):
        if str(path).endswith(".gcode"):
            seen.append((Path(path).name, threading.current_thread() is threading.main_thread()))
        return builtins.open(path, *args, **kwargs)

    monkeypatch.setattr(dps, "open", counted, raising=False)
    return seen


def test_plate_question_reads_each_plate_once(project, reads):
    _question, labels, ids = print_next.plate_question(project.plan)
    assert len(ids) == PLATES and all(f"1h {n}m" in labels[n - 1] for n in range(1, PLATES + 1))
    assert Counter(name for name, _main in reads) == {f"plate_{n}.gcode": 1 for n in range(1, PLATES + 1)}


def test_plate_facts_match_the_file_and_follow_a_rewrite(project, reads):
    job = json.loads((project.folder / "JOB.json").read_text())
    plate = project.folder / "plate_3.gcode"

    def shown():
        row = dps.plates_of(job)[2]
        return row["seconds"], row["filament_g"], [entry["filament_g"] for entry in row["filaments"]]

    assert shown() == (3780, 3.5, [1.25, 3.5])
    assert shown() == (3780, 3.5, [1.25, 3.5])
    assert [name for name, _main in reads].count(plate.name) == 1
    plate.write_text(_plate_text(4))  # the same size, so only the time tells it apart
    os.utime(plate, ns=(1, 1))
    assert shown() == (3840, 4.5, [1.25, 4.5])
    plate.unlink()
    assert shown() == (None, None, [None, None])


@pytest.mark.parametrize("pattern, words, value", [
    ("_TIME", "estimated printing time (normal mode)", "1h 2m"),
    ("_TOTAL_GRAMS", "total filament used [g]", "3.5"),
    ("_TOOL_GRAMS", "filament used [g]", "1.5, 2"),
])
def test_a_search_started_near_its_words_finds_what_a_full_search_finds(pattern, words, value):
    pattern = getattr(dps, pattern)
    line = f"; {words} = {value}\n"
    texts = ["", "G1 X1\n", line, "G1 X1 ; note\n" + line, f"G1 X1 ; {words}\n" + line,
             f"M117 {words} = 9\n;;\n" + line, f" {line}{line}", f"; a ; {words} = 9\n{line}",
             f";\n \n {words} = {value}\n", f"; {words}\n{line}", f"{words} = 9", line + line.replace("= ", "= 7"),
             f"; total filament used [g] = 8\n; filament used [g] = 1, 2\n{line}"]
    for text in texts:
        full, near = pattern.search(text), dps._search_from(pattern, words, text)
        assert (near and near.span()) == (full and full.span()), text


def test_print_next_describes_the_plates_off_the_loop(project, reads, monkeypatch):
    threads = []

    def spied(name):
        real = getattr(print_next, name)

        def call(*args, **kwargs):
            threads.append((name, threading.current_thread() is threading.main_thread()))
            return real(*args, **kwargs)
        monkeypatch.setattr(print_next, name, call)

    spied("resolve_next")
    spied("plate_question")
    monkeypatch.setattr(print_next, "load_plan", lambda _plan_id: project.plan)
    started = []

    async def start(target):
        started.append(target["part_id"])
        return True, "START REQUEST ACCEPTED"

    monkeypatch.setattr(print_next, "start", start)

    class Transport:
        def __init__(self):
            self.questions, self.sent = [], []

        async def send_clarify(self, **kw):
            import tools.clarify_gateway as cm
            self.questions.append(kw)
            pick = 1 if "Which plate is next?" in kw["question"] else 0  # plate 2, then start
            cm.resolve_gateway_clarify(kw["clarify_id"], kw["choices"][pick])
            return S(success=True)

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            self.sent.append(content)
            return S(success=True)

    adapter = Transport()
    source = S(platform=S(value="discord"), user_id="42", chat_id="c", thread_id=None)
    gateway = S(_is_user_authorized_for_source=lambda s: True, _delivery_adapter_for=lambda s: adapter,
                _session_key_for_source=lambda s: "session-key")
    asyncio.run(load_plugin().print_next_dispatch(
        S(source=source, text="/print-next kit", internal=False), gateway))
    assert started == ["plate2"] and len(adapter.questions) == 2
    assert any(text.startswith("Preparing to start Part 2") and "~1h 2m" in text for text in adapter.sent)
    assert [name for name, _main in threads] == ["resolve_next", "plate_question", "resolve_next"]
    assert not any(main for _name, main in threads)
    assert reads and not any(main for _name, main in reads)


def test_the_first_plate_question_is_built_off_the_loop(env, monkeypatch):  # noqa: F811
    event = _split_env(env, monkeypatch, "first-plate-thread")
    find_job, threads = prepared_intake.print_summary.find_job, []

    def spied(*args):
        threads.append(threading.current_thread() is threading.main_thread())
        return find_job(*args)

    monkeypatch.setattr(prepared_intake.print_summary, "find_job", spied)
    adapter = Adapter([1, 0, 0, 0, 1])  # color, slot, 100% split, Slice and print now, plate 2
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert [start["part_id"] for start in env.starts] == ["plate2"]
    assert len(threads) == 3 and not any(threads)  # two labels, then the picked plate's own job
