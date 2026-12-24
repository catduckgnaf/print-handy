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
    stalls although the scan runs in a thread."""
    source = _big_model(tmp_path / "big.3mf")
    fed = []
    real = ET.XMLParser

    class CountingParser:  # ET.fromstring and ET.parse feed their parser through this too
        def __init__(self, **kwargs):
            self._parser = real(**kwargs)

        def feed(self, data):
            fed.append(len(data))
            self._parser.feed(data)

        def close(self):
            return self._parser.close()
    monkeypatch.setattr(ET, "XMLParser", CountingParser)
    assert modeled_supports.objects(source) == [("2", "Hülle"), ("1", "Body")]
    assert sum(fed) > 2 * PIECE_LIMIT
    assert max(fed) <= PIECE_LIMIT, f"{max(fed)} bytes of the model were parsed in one call"


MODEL = ('<model><resources><object id="1" name="Hülle"/><object id="2" name="Supports"/></resources>'
         '<build><item objectid="2"/><item objectid="1"/></build></model>')


def _outcome(call):
    try:
        return call()
    except Exception as exc:
        return type(exc), str(exc)


@pytest.mark.parametrize("piece", [1, 7, 1 << 20])
@pytest.mark.parametrize("data", [
    MODEL.encode(), b"\xef\xbb\xbf" + MODEL.encode(), MODEL.encode("utf-16"),
    b'<?xml version="1.0" encoding="iso-8859-1"?>' + MODEL.encode("iso-8859-1"),
    b'<?xml version="1.0" encoding="windows-1252"?>' + MODEL.encode("cp1252"),
    b'<?xml version="1.0" encoding="no-such"?>' + MODEL.encode(),
    MODEL.encode("iso-8859-1"), MODEL.encode()[:-20], MODEL.encode() + b"<again/>",
    MODEL.replace("<build>", "<build").encode(), b"", b"  ", b"not xml", None,
], ids=["utf8", "bom", "utf16", "latin1", "cp1252", "unknown-encoding", "bad-bytes", "truncated",
        "two-roots", "malformed", "empty", "blank", "not-xml", "missing-member"])
def test_parsing_in_pieces_gives_the_result_or_error_of_one_call(tmp_path, monkeypatch, data, piece):
    source = tmp_path / "model.3mf"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("other.txt", "x")
        if data is not None:
            archive.writestr("3D/3dmodel.model", data)

    def in_one_call():
        with zipfile.ZipFile(source) as archive:
            root = ET.fromstring(archive.read("3D/3dmodel.model"))
        names = {node.get("id"): node.get("name") for node in root.iter("object")}
        return [(node.get("objectid"), names[node.get("objectid")]) for node in root.iter("item")]
    monkeypatch.setattr(modeled_supports, "PARSE_PIECE", piece, raising=False)
    assert _outcome(lambda: modeled_supports.objects(source)) == _outcome(in_one_call)


@pytest.mark.parametrize("damage", ["crc", "cut"])
def test_a_damaged_archive_is_refused_as_before(tmp_path, damage):
    source = tmp_path / "damaged.3mf"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("3D/3dmodel.model", MODEL)
    raw = source.read_bytes()
    source.write_bytes(raw.replace(b"Supports", b"Supporta", 1) if damage == "crc" else raw[:-40])
    with pytest.raises(zipfile.BadZipFile):
        modeled_supports.objects(source)
    assert modeled_supports.safe_describe(source) == []


def test_an_unreadable_model_still_says_nothing(tmp_path):
    broken = tmp_path / "broken.3mf"
    with zipfile.ZipFile(broken, "w") as archive:
        archive.writestr("3D/3dmodel.model", "<model><resources>")
    with pytest.raises(ET.ParseError):
        modeled_supports.objects(broken)
    assert modeled_supports.safe_describe(broken) == []
