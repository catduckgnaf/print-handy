"""Issue #2230 section 5: saved web chat retention and Clear chat history (#1763).

Conversations are written by the running Web UI (POST /chat) and read back
through GET /chat. The print intake is doubled as in
tests/webui/test_2230_webui_leftovers.py; nothing here contacts a printer.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.bot import web
from print_handy.core import printer_state
from print_handy.runtime import _config
from print_handy.webui import catalog

from tests.test_webui_workflow import call, load_settings
from tests.webui import test_1771_chat_routes as chat_routes
from tests.webui.test_1771_chat_routes import READY, answer_forms, browser, press, say, wait_chat
from tests.webui.test_2230_webui_leftovers import (
    FIRST,
    LINK,
    OTHER_LINK,
    SECOND,
    _conversation_buttons,
    _post_with_cookies,
    _reply_intake,
    _serve,
    _stop,
)

chat = chat_routes.chat
ready_intake = chat_routes.ready_intake

DAY = 86400


def _folder(data):
    return Path(settings.state_dir(data)) / "web-chat"


def _saved(data):
    return sorted(path.name for path in _folder(data).glob("s*.json") if path.name != "seq.json")


def _idle(srv, timeout=15.0):
    service = srv.chat_service
    deadline = time.time() + timeout
    while service._inflight and time.time() < deadline:
        time.sleep(0.02)
    assert not service._inflight


def _new_chat(srv, port, me):
    _status, _location, cookies = _post_with_cookies(
        port, "/chat/conversations",
        {"_csrf": srv.session_store.form_token, "conv": "new"}, me["Cookie"])
    [conv] = [value.split(";")[0] for value in cookies if value.startswith("webui_chat_conv=")]
    return {"Cookie": f"{me['Cookie']}; {conv}"}


def _two_chats(srv, port):
    """One browser with a main chat (FIRST) and a side chat (SECOND), both idle."""
    me = browser(port)
    say(srv, port, me, LINK)
    wait_chat(port, me, lambda p: FIRST in p)
    side = _new_chat(srv, port, me)
    say(srv, port, side, OTHER_LINK)
    wait_chat(port, side, lambda p: SECOND in p)
    _idle(srv)
    return me, side


def _clear(srv, port, me, **fields):
    body = urllib.parse.urlencode({"_csrf": srv.session_store.form_token, **fields})
    return call(port, "POST", "/chat/clear", body=body, headers=me)


# -- the setting ---------------------------------------------------------------


def test_chat_retention_setting_loads_from_defaults_file_and_environment(tmp_path):
    local = tmp_path / "local.yaml"
    local.write_text("webui:\n  chat_retention_days: 30\n", encoding="utf-8")
    assert web.chat_retention_days(settings.load(local=False, environ={})) == 0
    assert web.chat_retention_days(settings.load(local=local, environ={})) == 30
    env = {"PRINT_HANDY__WEBUI__CHAT_RETENTION_DAYS": "7"}
    assert web.chat_retention_days(settings.load(local=local, environ=env)) == 7
    field = catalog.field_by_id("webui.chat_retention_days")
    assert (field.label, field.kind, field.minimum) == ("Web chat history", "number", 0)
    assert "permanently deletes" in field.danger


@pytest.mark.parametrize("value", ["-1", "1.5", "true", "soon"])
def test_a_malformed_chat_retention_is_refused_by_name(tmp_path, value):
    local = tmp_path / "local.yaml"
    local.write_text(f"webui:\n  chat_retention_days: {value}\n", encoding="utf-8")
    with pytest.raises(settings.SettingsError, match="chat_retention_days"):
        settings.load(local=local, environ={})


# -- retention -----------------------------------------------------------------


@pytest.mark.parametrize(("days", "kept"), [(0, True), (30, False)])
def test_a_restart_drops_only_conversations_idle_past_the_retention(tmp_path, monkeypatch,
                                                                    days, kept):
    data = load_settings(tmp_path, f"  chat_retention_days: {days}\n")
    monkeypatch.setattr(_config, "_override", data)
    monkeypatch.setattr(printer_state, "load", lambda **kwargs: {})
    _reply_intake(monkeypatch)
    first = _serve(data)
    try:
        port = first.server_address[1]
        me, side = _two_chats(first, port)
    finally:
        _stop(first)
    conv = side["Cookie"].rsplit("=", 1)[1]
    [old] = [name for name in _saved(data) if not name.endswith(f"c{conv}.json")]
    seq = json.loads((_folder(data) / "seq.json").read_text(encoding="utf-8"))["seq"]
    # Neither is a conversation of ours, however old: both must survive.
    stray = _folder(data) / "s-notes.json"
    stray.write_text("{}", encoding="utf-8")
    for path in (_folder(data) / old, stray, _folder(data) / "seq.json"):
        os.utime(path, (time.time() - 31 * DAY,) * 2)

    second = _serve(data)
    try:
        port = second.server_address[1]
        assert (FIRST in wait_chat(port, me, lambda p: True)) is kept
        assert SECOND in wait_chat(port, side, lambda p: True)
        assert ((_folder(data) / old).exists()) is kept
        assert stray.exists()
        # The numbering carries on, so an open page's cursor still works.
        say(second, port, me, LINK)
        wait_chat(port, me, lambda p: FIRST in p)
        rows = json.loads((_folder(data) / old).read_text(encoding="utf-8"))["entries"]
        assert rows[-1]["seq"] > seq
    finally:
        _stop(second)


def test_retention_runs_while_the_service_is_up_and_spares_an_open_question(
        tmp_path, monkeypatch, ready_intake):
    data = load_settings(tmp_path, "  chat_retention_days: 5\n")
    data["paths"]["archive"] = str(tmp_path / "archive")
    monkeypatch.setattr(_config, "_override", data)
    monkeypatch.setattr(printer_state, "load", lambda **kwargs: {})
    monkeypatch.setattr(web, "RETENTION_CHECK_S", 0.05)
    srv = _serve(data)
    try:
        port = srv.server_address[1]
        asking = browser(port)
        say(srv, port, asking, LINK)
        page = wait_chat(port, asking, lambda p: len(answer_forms(p)) == len(READY))
        [asking_file] = _saved(data)
        done = browser(port)
        say(srv, port, done, "help")
        wait_chat(port, done, lambda p: p.count("chat-msg") >= 2)
        deadline = time.time() + 15
        while srv.chat_service.busy(web.scope_for(done["Cookie"].split("=", 1)[1])):
            assert time.time() < deadline
            time.sleep(0.02)
        [done_file] = [name for name in _saved(data) if name != asking_file]
        for name in (asking_file, done_file):
            os.utime(_folder(data) / name, (time.time() - 6 * DAY,) * 2)
        while (_folder(data) / done_file).exists():
            assert time.time() < deadline, "the periodic pass never deleted the idle chat"
            time.sleep(0.02)
        assert (_folder(data) / asking_file).exists()
        # The question still answers.
        status, _h, _p = press(port, asking, answer_forms(page)[-1])
        assert status == 303
    finally:
        _stop(srv)


# -- clear chat history ----------------------------------------------------------


def test_clear_history_asks_first_and_deletes_only_this_browsers_chats(chat, monkeypatch):
    srv, port, data = chat
    _reply_intake(monkeypatch)
    me, side = _two_chats(srv, port)
    other = browser(port)
    say(srv, port, other, LINK)
    wait_chat(port, other, lambda p: FIRST in p)
    _idle(srv)
    before = _saved(data)
    assert len(before) == 3
    # Everything else in the state folder, a saved design thread of this
    # browser included, must come through untouched.
    scope = web.scope_for(me["Cookie"].split("=", 1)[1])
    design = _folder(data) / f"{web.design_scope(scope, 'abc123')}.json"
    design.write_text('{"entries": []}', encoding="utf-8")
    state = Path(settings.state_dir(data))
    chats = {_folder(data) / name for name in before}
    others = {path: path.read_bytes() for path in state.rglob("*")
              if path.is_file() and path not in chats and path.name != "seq.json"}
    assert design in others

    assert 'href="/chat/clear"' in wait_chat(port, me, lambda p: True)
    status, _h, payload = call(port, "GET", "/chat/clear", headers=side)
    page = payload.decode()
    assert status == 200 and "It cannot be undone." in page
    assert LINK[:48] in page and OTHER_LINK[:48] in page
    # Opening the page, a post without the confirmation and one without the
    # form token all delete nothing.
    status, _h, payload = _clear(srv, port, side)
    assert status == 200 and "Nothing was deleted." in payload.decode()
    status, _h, _p = _clear(srv, port, side, confirm="no")
    assert status == 200
    status, _h, _p = call(port, "POST", "/chat/clear", body="confirm=yes", headers=side)
    assert status == 403
    assert set(before) <= set(_saved(data))
    assert SECOND in wait_chat(port, side, lambda p: True)

    status, location, cookies = _post_with_cookies(
        port, "/chat/clear", {"_csrf": srv.session_store.form_token, "confirm": "yes"},
        side["Cookie"])
    assert (status, location) == (303, "/chat?cleared=1")
    assert any(value.startswith("webui_chat_conv=;") for value in cookies)
    status, _h, payload = call(port, "GET", location, headers=me)
    page = payload.decode()
    assert status == 200 and "Chat history deleted." in page
    assert FIRST not in page and _conversation_buttons(page) == [("main", "Main chat", True)]
    assert SECOND not in wait_chat(port, side, lambda p: True)
    assert FIRST in wait_chat(port, other, lambda p: True)
    assert len([name for name in _saved(data) if name in before]) == 1
    for path, content in others.items():
        assert path.read_bytes() == content, path.name


def test_clear_history_refuses_while_a_question_is_open(chat, ready_intake):
    srv, port, data = chat
    me = browser(port)
    say(srv, port, me, LINK)
    page = wait_chat(port, me, lambda p: len(answer_forms(p)) == len(READY))
    before = _saved(data)
    # Also from another conversation of the same browser.
    for cookies in (me, _new_chat(srv, port, me)):
        status, _h, payload = _clear(srv, port, cookies, confirm="yes")
        assert status == 200 and "Nothing was deleted." in payload.decode()
    assert _saved(data) == before
    status, _h, _p = press(port, me, answer_forms(page)[0])
    assert status == 303
    wait_chat(port, me, lambda p: "Print started." in p)
    assert ready_intake["picks"] == [0]


def test_a_failed_delete_is_reported_and_the_chat_is_kept(chat, monkeypatch):
    srv, port, data = chat
    _reply_intake(monkeypatch)
    me = browser(port)
    say(srv, port, me, LINK)
    wait_chat(port, me, lambda p: FIRST in p)
    _idle(srv)
    real = Path.unlink

    def refuse(self, *args, **kwargs):
        if self.parent.name == "web-chat":
            raise PermissionError("read-only")
        return real(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refuse)
        status, _h, payload = _clear(srv, port, me, confirm="yes")
    assert status == 200 and "could not be deleted" in payload.decode()
    assert len(_saved(data)) == 1
    assert FIRST in wait_chat(port, me, lambda p: True)


def test_clear_history_with_web_chat_off_shows_the_off_page(tmp_path):
    srv = _serve(load_settings(tmp_path, "  chat_enabled: false\n"))
    try:
        port = srv.server_address[1]
        for method, body in (("GET", None), ("POST", urllib.parse.urlencode(
                {"_csrf": srv.session_store.form_token, "confirm": "yes"}))):
            status, _h, payload = call(port, method, "/chat/clear", body=body)
            assert status == 200 and "Web chat is turned off" in payload.decode()
        assert srv.chat_service is None
    finally:
        _stop(srv)


def test_a_message_sent_during_a_clear_is_never_half_deleted(chat, monkeypatch):
    """Clear and Send race: either the clear refuses, or the message and its
    reply land whole in the fresh transcript."""
    srv, port, _data = chat
    _reply_intake(monkeypatch)
    me = browser(port)
    say(srv, port, me, OTHER_LINK)
    wait_chat(port, me, lambda p: SECOND in p)
    _idle(srv)
    sender = threading.Thread(target=say, args=(srv, port, me, LINK))
    sender.start()
    status, _h, _p = _clear(srv, port, me, confirm="yes")
    sender.join(timeout=20)
    assert status in (200, 303)
    page = wait_chat(port, me, lambda p: FIRST in p)
    assert LINK in page
