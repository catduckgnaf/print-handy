"""#1771 chat and event stream criteria, through the real routes.

Each test starts the Web UI server and drives it over HTTP the way a
browser without JavaScript does: the chat cookie, the form token, the
forms exactly as /chat renders them, the 303 back to /chat. The print
intake is doubled at prepared_intake.prepare_link as in
tests/test_webui_workflow.py: each double asks its questions through
the real prompt machinery and writes the receipt the real intake
writes, so the page's buttons, the press route and the download route
are the production ones. The Ready question's own composition is the
pipeline suites' subject (tests/pipeline/test_ready_menu_recommended.py).
"""
from __future__ import annotations

import asyncio
import html.parser
import json
import re
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

from print_handy.bot import runtime
from print_handy.core import link_intake, prepared_intake, printer_state
from print_handy.runtime import _config
from print_handy.webui import api_v1, workflow
from print_handy.webui import server as webui_server

from tests.test_webui_workflow import GCODE, call, load_settings, multipart

LINK = "https://www.printables.com/model/123456-chat-widget"
# The unflagged Ready menu, as prepared_intake composes it.
READY = [prepared_intake.PRINT_NOW_LABEL, "Slice and Download",
         prepared_intake.SCALE_LABEL, "Cancel print request"]


@pytest.fixture()
def chat(tmp_path, monkeypatch):
    """A running server on tmp state; its chat service is closed at the end."""
    data = load_settings(tmp_path)
    data["paths"]["archive"] = str(tmp_path / "archive")
    monkeypatch.setattr(_config, "_override", data)
    monkeypatch.setattr(printer_state, "load", lambda **kwargs: {})
    srv = webui_server.make_server(data, environ={}, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, srv.server_address[1], data
    service = getattr(srv, "chat_service", None)
    if service is not None:
        service.close()
    srv.shutdown()


def browser(port):
    """A browser session: the chat cookie the first /chat page issues."""
    status, headers, _page = call(port, "GET", "/chat")
    assert status == 200
    cookie = headers.get("Set-Cookie") or ""
    assert cookie.startswith(webui_server.CHAT_COOKIE + "=")
    return {"Cookie": cookie.split(";")[0]}


def say(srv, port, me, text):
    body = urllib.parse.urlencode({"_csrf": srv.session_store.form_token, "text": text})
    status, _h, _p = call(port, "POST", "/chat", body=body, headers=me)
    assert status == 303


def wait_chat(port, me, ready, timeout=15.0):
    """The /chat page once ``ready(page)`` holds."""
    deadline = time.time() + timeout
    page = ""
    while time.time() < deadline:
        status, _h, payload = call(port, "GET", "/chat", headers=me)
        assert status == 200
        page = payload.decode("utf-8", "replace")
        if ready(page):
            return page
        time.sleep(0.05)
    raise AssertionError(f"/chat never got there; page tail: {page[-800:]}")


class _Forms(html.parser.HTMLParser):
    """The page's forms as a browser without JavaScript submits them."""

    def __init__(self):
        super().__init__()
        self.forms, self._form, self._label = [], None, None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self._form = {"method": attrs.get("method"), "action": attrs.get("action"),
                          "fields": {}, "button": ""}
            self.forms.append(self._form)
        elif self._form is not None and tag == "input" and attrs.get("type") == "hidden":
            self._form["fields"][attrs["name"]] = attrs.get("value") or ""
        elif self._form is not None and tag == "button":
            self._label = []

    def handle_data(self, data):
        if self._label is not None:
            self._label.append(data)

    def handle_endtag(self, tag):
        if tag == "button" and self._label is not None:
            self._form["button"] = "".join(self._label)
            self._label = None
        elif tag == "form":
            self._form = None


def answer_forms(page):
    """Every answer button on the page, in page order."""
    parser = _Forms()
    parser.feed(page)
    return [form for form in parser.forms if form["action"] == "/chat/choice"]


def press(port, me, form):
    """Submit one answer form with exactly the fields the page gave it."""
    body = urllib.parse.urlencode(form["fields"])
    return call(port, "POST", form["action"], body=body, headers=me)


def _sliced(tmp_path, root, event):
    """A plate under the job archive and this session's receipt naming it."""
    iid = f"chat-{event.message_id}"
    folder = tmp_path / "archive" / "job" / iid
    folder.mkdir(parents=True, exist_ok=True)
    Path(root).mkdir(parents=True, exist_ok=True)
    gcode = folder / "plate_1.gcode"
    gcode.write_text(GCODE, encoding="utf-8")
    receipt = {"intake_id": iid, "url": "test", "status": "SLICED", "sliced": True,
               "uploaded": False, "started": False, "chat_id": event.source.chat_id,
               "thread_id": event.source.thread_id, "platform": "webui",
               "gcodes": [str(gcode)], "deliveries": []}
    (Path(root) / f"{iid}.json").write_text(json.dumps(receipt), encoding="utf-8")
    return gcode, receipt


@pytest.fixture()
def ready_intake(tmp_path, monkeypatch):
    """The doubled intake that ends on the Ready question; returns what it saw."""
    seen = {"picks": []}

    async def fake_prepare(event, adapter, state, root, reuse=None, **kwargs):
        gcode, receipt = _sliced(tmp_path, root, event)
        pick = await link_intake.ask(
            adapter, event.source, runtime.session_key(event.source),
            "Ready to slice\n" + prepared_intake.BED_CLEAR_NOTE, READY, approval=True)
        seen["picks"].append(pick)
        if READY[pick] == prepared_intake.PRINT_NOW_LABEL:
            receipt.update(status="START_REQUESTED", bed_clear_approval={
                "job_json": str(gcode.parent / "JOB.json"), "gcode": str(gcode), "via": "button"})
        (Path(root) / f"{receipt['intake_id']}.json").write_text(json.dumps(receipt),
                                                                 encoding="utf-8")
        await adapter.send(chat_id=event.source.chat_id, content="Print started.")
        return {"action": "skip", "reason": "test intake"}

    monkeypatch.setattr(prepared_intake, "prepare_link", fake_prepare)
    return seen


# -- /api/v1/events (#1755) -----------------------------------------------------


def test_events_route_needs_a_session_resyncs_a_reconnect_and_sends_no_secrets(tmp_path,
                                                                                monkeypatch):
    token = "events-access-token"
    data = load_settings(tmp_path)
    monkeypatch.setattr(_config, "_override", data)
    srv = webui_server.make_server(data, environ={"WEBUI_ACCESS_TOKEN": token}, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    api_v1.reset_for_tests()
    try:
        port = srv.server_address[1]
        assert call(port, "GET", "/api/v1/events")[0] == 401
        auth = {"X-WebUI-Token": token}
        status, headers, payload = call(port, "GET", "/api/v1/events", headers=auth)
        assert status == 200
        assert headers["Content-Type"].startswith("text/event-stream")
        assert payload.decode().endswith(": heartbeat\n\n")

        start = api_v1.current_seq()
        form = urllib.parse.urlencode({"_csrf": srv.session_store.form_token,
                                       "text": "my printer password is hunter2"})
        assert call(port, "POST", "/chat", body=form, headers=auth)[0] == 303
        api_v1.publish("printer-api-key")
        status, _h, payload = call(port, "GET", f"/api/v1/events?since={start}", headers=auth)
        body = payload.decode()
        assert status == 200 and "event: chat" in body and "event: update" in body
        for secret in ("hunter2", "password", "api-key", token):
            assert secret not in body
        assert body.endswith(": heartbeat\n\n")

        # A reconnect sends Last-Event-ID: only later frames come back.
        last = max(int(seq) for seq in re.findall(r"^id: (\d+)$", body, re.M))
        status, _h, payload = call(port, "GET", f"/api/v1/events?since={start}",
                                   headers={**auth, "Last-Event-ID": str(last)})
        resumed = payload.decode()
        assert all(int(seq) > last for seq in re.findall(r"^id: (\d+)$", resumed, re.M))
        assert resumed.endswith(": heartbeat\n\n")
        # A cursor from before a restart, or one the buffer no longer
        # holds, gets one resync instead of silence or a replay.
        ahead = str(api_v1.current_seq() + 1000)
        status, _h, payload = call(port, "GET", "/api/v1/events",
                                   headers={**auth, "Last-Event-ID": ahead})
        assert "event: resync" in payload.decode() and "event: chat" not in payload.decode()
        for _ in range(api_v1.KEEP + 1):
            api_v1.publish("chat")
        status, _h, payload = call(port, "GET", "/api/v1/events",
                                   headers={**auth, "Last-Event-ID": str(start)})
        assert "event: resync" in payload.decode() and "event: chat" not in payload.decode()
    finally:
        api_v1.reset_for_tests()
        service = getattr(srv, "chat_service", None)
        if service is not None:
            service.close()
        srv.shutdown()


# -- /chat (#1763) -----------------------------------------------------------------


def test_two_open_prompts_both_answer_through_chat_choice(chat, monkeypatch):
    srv, port, _data = chat
    seen = {}

    async def fake_prepare(event, adapter, state, root, reuse=None, **kwargs):
        key = runtime.session_key(event.source)
        seen["answers"] = await asyncio.gather(
            link_intake.ask(adapter, event.source, key, "Which color?", ["Black", "White"]),
            link_intake.ask(adapter, event.source, key, "Which plate first?",
                            ["Plate 1", "Plate 2"]))
        await adapter.send(chat_id=event.source.chat_id, content="Both answered.")
        return {"action": "skip", "reason": "test intake"}

    monkeypatch.setattr(prepared_intake, "prepare_link", fake_prepare)
    me = browser(port)
    say(srv, port, me, LINK)
    page = wait_chat(port, me, lambda p: len(answer_forms(p)) >= 6)
    older = [form for form in answer_forms(page) if form["button"] == "White"]
    newer = [form for form in answer_forms(page) if form["button"] == "Plate 2"]
    assert len(older) == len(newer) == 1
    assert older[0]["fields"]["clarify_id"] != newer[0]["fields"]["clarify_id"]
    # The older question first: answering it leaves the newer one working.
    status, headers, _p = press(port, me, older[0])
    assert status == 303 and headers["Location"] == "/chat"
    page = wait_chat(port, me, lambda p: "White" not in [f["button"] for f in answer_forms(p)])
    assert ([f["button"] for f in answer_forms(page)]
            == ["Plate 1", "Plate 2", link_intake.CANCEL_LABEL])
    status, _h, _p = press(port, me, newer[0])
    assert status == 303
    page = wait_chat(port, me, lambda p: "Both answered." in p)
    assert answer_forms(page) == []
    assert seen["answers"] == [1, 1]


def test_a_sliced_gcode_in_chat_is_a_download_only_its_own_browser_gets(chat, tmp_path,
                                                                         monkeypatch):
    srv, port, _data = chat

    async def fake_prepare(event, adapter, state, root, reuse=None, **kwargs):
        gcode, _receipt = _sliced(tmp_path, root, event)
        await adapter.send(chat_id=event.source.chat_id, content="Your sliced file.",
                           files=[str(gcode)])
        return {"action": "skip", "reason": "test intake"}

    monkeypatch.setattr(prepared_intake, "prepare_link", fake_prepare)
    me = browser(port)
    say(srv, port, me, LINK)
    page = wait_chat(port, me, lambda p: "/workflow/download/" in p)
    match = re.search(r'<a href="(/workflow/download/[^"]+)">plate_1\.gcode</a>', page)
    assert match, page[-800:]
    status, headers, payload = call(port, "GET", match.group(1), headers=me)
    assert status == 200 and payload == GCODE.encode()
    assert headers["Content-Disposition"] == 'attachment; filename="plate_1.gcode"'
    other = browser(port)
    assert call(port, "GET", match.group(1), headers=other)[0] == 404
    assert "/workflow/download/" not in wait_chat(port, other, lambda p: True)


def test_ready_buttons_are_the_intake_labels_and_one_press_answers_once(chat, ready_intake,
                                                                        monkeypatch):
    srv, port, _data = chat
    me = browser(port)
    service = webui_server.chat_service_for(srv)
    real_answer = service.adapter.answer_choice
    answered = []

    async def counted(clarify_id, index, **kwargs):
        label = await real_answer(clarify_id, index, **kwargs)
        answered.append(label)
        return label

    monkeypatch.setattr(service.adapter, "answer_choice", counted)
    say(srv, port, me, LINK)
    page = wait_chat(port, me, lambda p: len(answer_forms(p)) == len(READY))
    forms = answer_forms(page)
    assert [form["button"] for form in forms] == READY
    assert prepared_intake.BED_CLEAR_NOTE in page
    # A double click and a resubmit after a reconnect: the same press three times.
    results = []

    def press_print_now():
        results.append(press(port, me, forms[0]))

    clicks = [threading.Thread(target=press_print_now) for _ in range(2)]
    for click in clicks:
        click.start()
    for click in clicks:
        click.join(timeout=20)
    press_print_now()
    assert sorted(status for status, _h, _p in results) == [200, 200, 303]
    for status, _h, payload in results:
        if status == 200:
            assert "wasn&#x27;t accepted" in payload.decode()
    assert [label for label in answered if label] == [prepared_intake.PRINT_NOW_LABEL]
    wait_chat(port, me, lambda p: "Print started." in p)
    assert ready_intake["picks"] == [0]


def test_an_attached_stl_starts_a_print_intake_not_an_edit(chat, monkeypatch):
    srv, port, _data = chat
    seen = []

    async def fake_prepare(event, adapter, state, root, reuse=None, **kwargs):
        seen.append(event)
        await adapter.send(chat_id=event.source.chat_id, content="Intake started.")
        return {"action": "skip", "reason": "test intake"}

    monkeypatch.setattr(prepared_intake, "prepare_link", fake_prepare)
    me = browser(port)
    body, ctype = multipart(srv.session_store.form_token, "widget.stl",
                            b"solid widget\nendsolid widget\n")
    status, headers, _p = call(port, "POST", "/chat/attach", body=body, headers=me,
                               content_type=ctype)
    assert status == 303 and headers["Location"] == "/chat"
    page = wait_chat(port, me, lambda p: "Intake started." in p)
    assert "widget.stl" in page
    # The intake got the file as a file dropped in chat: no edit command,
    # and not the hand-off a design edit makes.
    [event] = seen
    assert [Path(p).name for p in event.media_urls] == ["widget.stl"]
    assert event.text == "" and event.message_id.startswith("web-")
    assert "design_handoff" not in event.metadata


def test_without_javascript_the_confirm_completes_by_post_and_redirect(chat, ready_intake):
    srv, port, data = chat
    me = browser(port)
    say(srv, port, me, LINK)
    page = wait_chat(port, me, lambda p: len(answer_forms(p)) == len(READY))
    [print_now] = [form for form in answer_forms(page)
                   if form["button"] == prepared_intake.PRINT_NOW_LABEL]
    assert print_now["method"] == "post"
    assert set(print_now["fields"]) == {"_csrf", "clarify_id", "index"}
    status, headers, _p = press(port, me, print_now)
    assert status == 303 and headers["Location"] == "/chat"
    page = wait_chat(port, me, lambda p: "Print started." in p)
    assert answer_forms(page) == []
    [receipt] = workflow._receipts(data)
    assert receipt["status"] == "START_REQUESTED"
    assert receipt["bed_clear_approval"]["via"] == "button"
    assert ready_intake["picks"] == [0]
