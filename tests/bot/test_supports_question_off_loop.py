"""A supports question reads the whole mesh twice; neither pass may hold up the chat loop."""
import asyncio
import json
import threading
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from print_handy.core import model_questions, modeled_supports, support_clearance
from tests.handler_namespace import plugin
from tests.test_edit_dispatch import _event, _mark_unsupported_slice, edit_env  # noqa: F401

SHELF = Path(__file__).parents[1] / "fixtures" / "modeled_supports_shelf.3mf"
PIECE_LIMIT = 1 << 20


def _record_threads(monkeypatch):
    """Wrap both mesh checks; returns [(name, thread id)] in call order."""
    ran = []

    def record(module, name):
        real = getattr(module, name)

        def wrapped(*args, **kwargs):
            ran.append((name, threading.get_ident()))
            return real(*args, **kwargs)
        monkeypatch.setattr(module, name, wrapped)
    record(modeled_supports, "safe_describe")
    record(support_clearance, "safe_analyze")
    return ran


def test_supports_question_checks_the_mesh_off_the_loop_with_the_same_answer(edit_env, monkeypatch):  # noqa: F811
    _mark_unsupported_slice(edit_env, SHELF)
    expected, offer = model_questions.supports_answer(json.loads(edit_env.job_path.read_text()), str(SHELF))
    assert offer and "This file has modeled supports" in expected
    ran = _record_threads(monkeypatch)
    edit_env.answers = ["Print without supports"]
    loop_thread = []

    async def ask():
        loop_thread.append(threading.get_ident())
        return await plugin.edit_dispatch(_event("does this need supports?"), edit_env.gateway)
    result = asyncio.run(ask())
    assert [name for name, _ident in ran] == ["safe_describe", "safe_analyze"]  # each once
    assert loop_thread[0] not in {ident for _name, ident in ran}, "a mesh check ran on the event loop"
    assert edit_env.confirms[0][0] == expected + "\nWhat should I do?"
    assert result["reason"] == "question answered: print without supports"


def test_stop_during_a_supports_question_waits_for_the_check_and_asks_nothing(edit_env, monkeypatch):  # noqa: F811
    _mark_unsupported_slice(edit_env, SHELF)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def held(source):
        started.set()
        release.wait(30)
        finished.set()
        return []
    monkeypatch.setattr(modeled_supports, "safe_describe", held)

    async def stop():
        task = asyncio.ensure_future(plugin.edit_dispatch(_event("does this need supports?"), edit_env.gateway))
        try:
            assert await asyncio.to_thread(started.wait, 30)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(stop())
    assert finished.is_set() and not edit_env.confirms and not edit_env.adapter.sent


def _big_model(path):
    vertices = "".join(f'<vertex x="{i % 97}" y="{i % 89}" z="{i % 83}"/>' for i in range(90_000))
    xml = ('<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" '
           'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>'
           f'<object id="1" name="Body"><mesh><vertices>{vertices}</vertices><triangles/></mesh></object>'
           '<object id="2" name="Hülle"/><object id="3" name="unused"/></resources>'
           '<build><item objectid="2"/><item objectid="1"/><item objectid="2"/></build></model>').encode()
    assert len(xml) > 2 * PIECE_LIMIT
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("3D/3dmodel.model", xml)
    return path


def test_the_support_name_scan_never_parses_a_large_model_in_one_call(tmp_path, monkeypatch):
    """One parser call over the whole member holds the interpreter lock to its end, so the loop
    stalls although the scan runs in a thread. The pieces read are the pieces parsed."""
    source = _big_model(tmp_path / "big.3mf")
    pieces = []
    real = zipfile.ZipExtFile.read

    def read(self, *args):
        data = real(self, *args)
        pieces.append(len(data))
        return data
    monkeypatch.setattr(zipfile.ZipExtFile, "read", read)
    assert modeled_supports.objects(source) == [("2", "Hülle"), ("1", "Body")]
    assert sum(pieces) > 2 * PIECE_LIMIT
    assert max(pieces) <= PIECE_LIMIT, f"{max(pieces)} bytes of the model were parsed in one call"


def test_an_unreadable_model_still_says_nothing(tmp_path):
    broken = tmp_path / "broken.3mf"
    with zipfile.ZipFile(broken, "w") as archive:
        archive.writestr("3D/3dmodel.model", "<model><resources>")
    with pytest.raises(ET.ParseError):
        modeled_supports.objects(broken)
    assert modeled_supports.safe_describe(broken) == []
