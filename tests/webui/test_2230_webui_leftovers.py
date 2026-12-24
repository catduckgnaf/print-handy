"""Issue #2230 section 5: Web UI rebuild criteria carried over from #1771.

Each test goes through the running Web UI server the way a browser or an
API client reaches it. The print intake is doubled at
``prepared_intake.prepare_link`` (as in tests/webui/test_1771_chat_routes.py)
and the design pipeline at the model call (as in
tests/test_webui_design_conversation.py); nothing here contacts a printer,
a slicer or any outside service.
"""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

from print_handy import healthcheck, settings
from print_handy.core import prepared_intake, printer_state
from print_handy.runtime import _config
from print_handy.webui import api_v1, dashboard, routes, status
from print_handy.webui import server as webui_server

from tests import test_webui_design_conversation as design_flow
from tests.test_webui_design_conversation import (
    Browser,
    current_session,
    open_question,
    start_design,
    thread_text,
)
from tests.test_webui_workflow import call, load_settings, multipart
from tests.webui import test_1771_chat_routes as chat_routes
from tests.webui.test_1771_chat_routes import READY, answer_forms, browser, press, say, wait_chat

# The fixtures of the two suites this one extends, under their own names.
chat = chat_routes.chat
ready_intake = chat_routes.ready_intake
flow_cfg = design_flow.flow_cfg
pipeline = design_flow.pipeline
server = design_flow.server

LINK = "https://www.printables.com/model/123456-chat-widget"
OTHER_LINK = "https://www.printables.com/model/654321-second-part"
FIRST = "Intake started for model 123456."
SECOND = "Intake started for model 654321."
OK_CHECKS = [{"label": "settings", "status": "ok", "detail": "fine"}]


def _serve(data, **funcs):
    srv = webui_server.make_server(data, environ={}, port=0, **funcs)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _stop(srv):
    service = getattr(srv, "chat_service", None)
    if service is not None:
        service.close()
    srv.shutdown()
    srv.server_close()


def _tag(text):
    """A plain word for one message: its model number, or ``a file``."""
    match = re.search(r"/model/(\d+)", text or "")
    return f"model {match.group(1)}" if match else "a file"


def _reply_intake(monkeypatch, seen=None):
    """A doubled intake that answers each message with one line naming it."""

    async def fake_prepare(event, adapter, state, root, reuse=None, **kwargs):
        if seen is not None:
            seen.append(event)
        await adapter.send(chat_id=event.source.chat_id,
                           content=f"Intake started for {_tag(event.text)}.")
        return {"action": "skip", "reason": "test intake"}

    monkeypatch.setattr(prepared_intake, "prepare_link", fake_prepare)


def _ids(body):
    return [int(seq) for seq in re.findall(r"^id: (\d+)$", body, re.M)]


def _conversation_buttons(page):
    """(value, title, current) for each saved conversation button, in page order."""
    nav = page[page.index('<nav class="chat-list"'):]
    nav = nav[:nav.index("</nav>")]
    return [(value, title, bool(current)) for value, current, title in re.findall(
        r'<button type="submit" name="conv" value="([^"]*)"( aria-current="true")?>(.*?)</button>',
        nav) if value != "new"]


def _set_cookies(headers_list):
    return [value for name, value in headers_list if name.lower() == "set-cookie"]


def _post_with_cookies(port, path, fields, cookie):
    """POST a form and return (status, Location, every Set-Cookie)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("POST", path, body=urllib.parse.urlencode(fields), headers={
            "Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie})
        response = conn.getresponse()
        response.read()
        return response.status, response.getheader("Location"), _set_cookies(
            response.getheaders())
    finally:
        conn.close()


# -- #1755 / #1763: the event stream -------------------------------------------


def test_event_frames_come_in_seq_order_and_resume_after_since(chat):
    """GET /api/v1/events sends frames oldest first with rising ids, and a
    ``since`` cursor gets only the frames after it."""
    _srv, port, _data = chat
    api_v1.reset_for_tests()
    try:
        for topic in ("chat", "printer", "chat", "job", "chat"):
            api_v1.publish(topic)
        status_code, _h, payload = call(port, "GET", "/api/v1/events?since=0")
        body = payload.decode()
        assert status_code == 200
        assert _ids(body) == [1, 2, 3, 4, 5]
        assert re.findall(r"^event: (\S+)$", body, re.M) == [
            "chat", "printer", "chat", "job", "chat"]
        _code, _h, payload = call(port, "GET", "/api/v1/events?since=3")
        resumed = payload.decode()
        assert _ids(resumed) == [4, 5]
        assert re.findall(r"^event: (\S+)$", resumed, re.M) == ["job", "chat"]
        assert resumed.endswith(": heartbeat\n\n")
        # Up to date: no frame, still the heartbeat.
        _code, _h, payload = call(port, "GET", "/api/v1/events?since=5")
        assert payload.decode() == ": heartbeat\n\n"
    finally:
        api_v1.reset_for_tests()


def test_the_chat_page_falls_back_to_the_state_poll_and_never_reloads(chat, monkeypatch):
    """With the stream unused, the two routes the page's poll fetches are
    enough to show a reply: /chat/state moves and /chat/live carries it."""
    srv, port, _data = chat
    release = threading.Event()

    async def fake_prepare(event, adapter, state, root, reuse=None, **kwargs):
        await asyncio.to_thread(release.wait, 30)
        await adapter.send(chat_id=event.source.chat_id, content="Intake started.")
        return {"action": "skip", "reason": "test intake"}

    monkeypatch.setattr(prepared_intake, "prepare_link", fake_prepare)
    me = browser(port)

    def state():
        status_code, _h, payload = call(port, "GET", "/chat/state", headers=me)
        assert status_code == 200
        return json.loads(payload)

    try:
        say(srv, port, me, LINK)
        page = wait_chat(port, me, lambda p: "EventSource" in p)
        waiting = state()
        assert set(waiting) == {"seq", "pending"} and waiting["pending"] is True
        assert "location.reload" not in page
        # A browser with JavaScript never refreshes the page: the only
        # refresh is the no-JavaScript one.
        assert page.count('http-equiv="refresh"') == 1
        assert '<noscript><meta http-equiv="refresh"' in page
        # The stream is opened inside a try and the poll timer starts either way.
        assert "try{var es=new EventSource('/api/v1/events?since=" in page
        assert "}catch(e){}setTimeout(tick,wait);" in page
        assert "fetch('/chat/state'" in page and "fetch('/chat/live'" in page
        _code, _h, payload = call(port, "GET", "/chat/live", headers=me)
        assert "Intake started." not in payload.decode()
    finally:
        release.set()
    # What the poll does: read the state until it moves, then the fragment.
    deadline = time.time() + 15
    after = state()
    while after["pending"] and time.time() < deadline:
        time.sleep(0.05)
        after = state()
    assert after["pending"] is False and after["seq"] > waiting["seq"]
    status_code, headers, payload = call(port, "GET", "/chat/live", headers=me)
    live = payload.decode()
    assert status_code == 200 and headers["Content-Type"].startswith("text/html")
    assert live.startswith('<div id="live-region">')
    assert "Intake started." in live
    # The fragment is the transcript only: no composer to wipe typed text.
    assert "chat-composer" not in live and "<textarea" not in live


def test_no_chat_module_or_chat_view_carries_a_page_reload(server, flow_cfg, pipeline):
    root = Path(webui_server.__file__).resolve().parent
    sources = sorted(root.glob("chat*.py")) + [root / "transcript.py"]
    assert [path.name for path in sources] == ["chat.py", "chat_handlers.py", "transcript.py"]
    for path in sources:
        assert "location.reload" not in path.read_text(encoding="utf-8"), path.name
    # The Chat page's design view while a turn is pending, as served.
    me = Browser(server)
    me.page()
    me.say("a 40 mm cable clip")
    page = me.page()
    assert "location.reload" not in page
    start_design(server, Browser(server))  # lets the pending turn settle before teardown


# -- #1763: routing ------------------------------------------------------------


def test_get_designs_redirects_into_the_chat_design_view(chat):
    _srv, port, _data = chat
    route, _capture = routes.resolve("GET", "/designs")
    assert (route.pattern, route.policy) == ("/designs", routes.SESSION)
    status_code, headers, _payload = call(port, "GET", "/designs")
    assert status_code == 303
    assert headers["Location"] == "/chat?view=design"
    status_code, _headers, payload = call(port, "GET", headers["Location"])
    assert status_code == 200 and b'class="design-workshop"' in payload


@pytest.mark.parametrize(("path", "location"), [
    ("/designs", "/chat?view=design"),
    ("/workflow", "/chat"),
    ("/workflow/state", "/chat/state"),
])
def test_the_retired_addresses_redirect_into_chat(chat, path, location):
    _srv, port, _data = chat
    route, _capture = routes.resolve("GET", path)
    assert (route.pattern, route.policy) == (path, routes.SESSION)
    status_code, headers, _payload = call(port, "GET", path)
    assert (status_code, headers["Location"]) == (303, location)
    assert call(port, "GET", location)[0] == 200


@pytest.mark.parametrize(("path", "fields", "expected", "location"), [
    # A message box with nothing typed, and a press that names no question,
    # go back to the page they came from, as they always have.
    ("/designs", {"text": ""}, 303, "/chat?view=design"),
    ("/designs/choice", {}, 303, "/chat?view=design"),
    ("/designs/new", {}, 303, "/chat?view=design"),
    ("/workflow/link", {"url": ""}, 303, "/chat"),
    ("/workflow/choice", {}, 303, "/chat"),
    # A start that names no inbox file is the page with its explanation.
    ("/workflow/start", {"name": "missing.stl"}, 200, None),
])
def test_the_old_post_routes_still_answer_through_their_handlers(chat, path, fields,
                                                                 expected, location):
    srv, port, _data = chat
    route, _capture = routes.resolve("POST", path)
    assert route.pattern == path and route.policy == routes.SESSION_CSRF
    me = browser(port)
    body = urllib.parse.urlencode({"_csrf": srv.session_store.form_token, **fields})
    status_code, headers, payload = call(port, "POST", path, body=body, headers=me)
    assert status_code == expected, payload[:300]
    assert headers.get("Location") == location
    if path == "/workflow/start":
        assert b"no longer in the inbox" in payload
    # Without the form token the same route refuses: it is the gated handler.
    status_code, _headers, _payload = call(
        port, "POST", path, body=urllib.parse.urlencode(fields), headers=me)
    assert status_code == 403


# -- #1763: one confirmation, once ---------------------------------------------


def test_print_now_reaches_the_answer_once_across_a_reconnect(chat, ready_intake, monkeypatch):
    """The page a browser held before it lost the connection still carries
    the Ready buttons. Pressing Print now there after the first press was
    accepted (the reconnect resubmit) answers nothing."""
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
    stale = wait_chat(port, me, lambda p: len(answer_forms(p)) == len(READY))
    forms = answer_forms(stale)
    assert [form["button"] for form in forms] == [
        prepared_intake.PRINT_NOW_LABEL, "Slice and Download",
        prepared_intake.SCALE_LABEL, "Cancel print request"]
    assert prepared_intake.PRINT_NOW_LABEL == "Slice and print now"
    status_code, headers, _payload = press(port, me, forms[0])
    assert status_code == 303 and headers["Location"] == "/chat"
    wait_chat(port, me, lambda p: "Print started." in p)
    # The stream reconnects and the client refetches: no button is offered again.
    _code, _h, payload = call(port, "GET", "/chat/live", headers=me)
    assert answer_forms(payload.decode()) == []
    # The stale page's form, sent again after the reconnect.
    status_code, _headers, payload = press(port, me, forms[0])
    assert status_code == 200 and "wasn&#x27;t accepted" in payload.decode()
    assert [label for label in answered if label] == [prepared_intake.PRINT_NOW_LABEL]
    assert ready_intake["picks"] == [0]


# -- #1763: conversations ------------------------------------------------------


def test_new_chat_and_the_conversation_list_switch_between_saved_transcripts(chat, monkeypatch):
    srv, port, _data = chat
    _reply_intake(monkeypatch)
    me = browser(port)
    token = srv.session_store.form_token
    say(srv, port, me, LINK)
    page = wait_chat(port, me, lambda p: FIRST in p)
    assert _conversation_buttons(page) == [("main", LINK[:48], True)]

    status_code, location, cookies = _post_with_cookies(
        port, "/chat/conversations", {"_csrf": token, "conv": "new"}, me["Cookie"])
    assert status_code == 303 and location == "/chat"
    [conv_cookie] = [value.split(";")[0] for value in cookies
                     if value.startswith("webui_chat_conv=")]
    conv = conv_cookie.split("=", 1)[1]
    assert re.fullmatch(r"[0-9a-f]{8}", conv)
    side = {"Cookie": f"{me['Cookie']}; {conv_cookie}"}
    page = wait_chat(port, side, lambda p: True)
    assert "Intake started for" not in page  # a new chat starts empty
    say(srv, port, side, OTHER_LINK)
    page = wait_chat(port, side, lambda p: SECOND in p)
    assert FIRST not in page
    assert _conversation_buttons(page) == [("main", LINK[:48], False),
                                           (conv, OTHER_LINK[:48], True)]

    # Opening a saved conversation from the list sets its cookie; Main clears it.
    status_code, _location, cookies = _post_with_cookies(
        port, "/chat/conversations", {"_csrf": token, "conv": conv}, me["Cookie"])
    assert status_code == 303
    assert any(value.startswith(f"webui_chat_conv={conv};") for value in cookies)
    status_code, _location, cookies = _post_with_cookies(
        port, "/chat/conversations", {"_csrf": token, "conv": "main"}, side["Cookie"])
    assert status_code == 303
    assert any(value.startswith("webui_chat_conv=;") and "Max-Age=0" in value
               for value in cookies)
    main = wait_chat(port, me, lambda p: True)
    assert FIRST in main
    assert SECOND not in main
    assert _conversation_buttons(main) == [("main", LINK[:48], True),
                                           (conv, OTHER_LINK[:48], False)]
    # A value that is no conversation id changes nothing.
    status_code, location, cookies = _post_with_cookies(
        port, "/chat/conversations", {"_csrf": token, "conv": "../x"}, me["Cookie"])
    assert status_code == 303 and location == "/chat"
    assert not any(value.startswith("webui_chat_conv=") for value in cookies)


def test_the_chat_page_shows_the_saved_transcript_after_a_restart(tmp_path, monkeypatch):
    """The main transcript and a side conversation both come back, through
    GET /chat, from a server started fresh on the same state folder."""
    data = load_settings(tmp_path)
    monkeypatch.setattr(_config, "_override", data)
    monkeypatch.setattr(printer_state, "load", lambda **kwargs: {})
    _reply_intake(monkeypatch)
    first = _serve(data)
    try:
        port = first.server_address[1]
        me = browser(port)
        token = first.session_store.form_token
        say(first, port, me, LINK)
        wait_chat(port, me, lambda p: FIRST in p)
        _status, _location, cookies = _post_with_cookies(
            port, "/chat/conversations", {"_csrf": token, "conv": "new"}, me["Cookie"])
        [conv_cookie] = [value.split(";")[0] for value in cookies
                         if value.startswith("webui_chat_conv=")]
        side = {"Cookie": f"{me['Cookie']}; {conv_cookie}"}
        say(first, port, side, OTHER_LINK)
        wait_chat(port, side, lambda p: SECOND in p)
    finally:
        _stop(first)
    second = _serve(data)
    try:
        port = second.server_address[1]
        page = wait_chat(port, me, lambda p: True)
        assert FIRST in page
        assert SECOND not in page
        assert [title for _value, title, _current in _conversation_buttons(page)] == [
            LINK[:48], OTHER_LINK[:48]]
        page = wait_chat(port, side, lambda p: True)
        assert SECOND in page
        # Another browser sees neither transcript nor the list entries.
        other = wait_chat(port, browser(port), lambda p: True)
        assert "Intake started for" not in other and OTHER_LINK[:48] not in other
    finally:
        _stop(second)


# -- #1765: the Status page ----------------------------------------------------


def _heartbeat():
    """A bot that is running and connected, so only the printer is in question."""
    return {"heartbeat_at": time.time(), "pid": os.getpid(), "mode": "standalone",
            "connected": True, "user": "printhandy#0001", "handlers": 12}


def _status_page(tmp_path, monkeypatch, printers="", listener_running=False, **funcs):
    """GET / on a server whose snapshot is the production one.

    Only the outside world is faked: the bot heartbeat, the Spoolman probe
    and the doctor rows. The listener heartbeat is the real file, absent
    unless ``listener_running`` writes it as a running listener does.
    """
    local = tmp_path / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp_path}/hermes\n"
                     "webui:\n  enabled: true\n  port: 8765\n" + printers, encoding="utf-8")
    data = settings.load(local=local, environ={})
    if listener_running:
        healthcheck.beat(data=data)
    # The screen probe is not the subject and must never go looking for a printer.
    monkeypatch.setattr(dashboard, "_screen_available", lambda *_args, **_kwargs: False)
    funcs.setdefault("spools_view_func", lambda printer_id: (
        200, {"ok": True, "id": printer_id, "slots": [], "shelf": [], "spools": [],
              "conflicts": []}))

    def snapshot():
        return status.snapshot(data, environ={}, heartbeat=_heartbeat(),
                               probe=lambda _url: (True, "HTTP 200"), checks=OK_CHECKS)

    srv = _serve(data, snapshot_func=snapshot, **funcs)
    try:
        status_code, _headers, payload = call(srv.server_address[1], "GET", "/")
    finally:
        _stop(srv)
    assert status_code == 200
    return payload.decode("utf-8", "replace"), snapshot()


def _headline(page):
    start = page.index('<div class="overall-head"><h2>')
    card = page[start:page.index("</section>", start)]
    return re.search(r"<h2>(.*?)</h2>", card).group(1), card


GARAGE = ("printers:\n  - id: garage\n    model: klipper.generic\n"
          "    moonraker_url: http://192.0.2.13:7125\n")


def _idle(printer_id):
    return 200, {"ok": True, "id": printer_id, "name": "Garage", "model": "klipper.generic",
                 "status": {"state": "idle", "filename": "", "progress": None,
                            "hotend_c": 24.0, "bed_c": 23.0, "detail": ""}}


def test_get_status_with_no_printer_address_is_not_all_good_and_links_to_the_fix(tmp_path,
                                                                                monkeypatch):
    """A fresh install: no address, so the printer's listener is not running
    and the snapshot is not ok. The headline card still links to where the
    address is set, not only to the Advanced fold."""
    page, snap = _status_page(tmp_path, monkeypatch)
    assert snap["printer_address"] == {"configured": False, "fix": "/printers#add"}
    assert snap["listener"]["required"] is True and snap["listener"]["ok"] is False
    assert snap["ok"] is False
    headline, card = _headline(page)
    assert headline == "Attention needed"
    assert "All good" not in page
    fix = '<a href="/printers#add">Add the printer address</a>'
    more = '<a href="#status-advanced">See what needs attention</a>'
    # The fix first, then the way to everything else that needs attention.
    assert card.count(fix) == 1 and card.count(more) == 1
    assert card.index(fix) < card.index(more)
    # The printer with no address is one row with one action: no progress
    # ring, no temperature tiles and no dash placeholders.
    assert page.count('class="card dash-card dash-unavailable"') == 1
    start = page.index('<section class="card dash-card dash-unavailable">')
    row = page[start:page.index("</section>", start)]
    assert '<p class="job-line">Printer unavailable</p>' in row
    assert row.count("<a ") == 1 and 'href="/printers"' in row
    assert "ring" not in row and "temp-box" not in row and "tile" not in row
    assert "—" not in row and "&mdash;" not in row and "&#8212;" not in row
    assert 'class="ring-wrap' not in page


def test_get_status_names_the_missing_address_when_nothing_else_is_wrong(tmp_path, monkeypatch):
    # A connection with a listener that is running, and still no address.
    page, snap = _status_page(tmp_path, monkeypatch, listener_running=True)
    assert snap["printer_address"]["configured"] is False and snap["ok"] is True
    headline, card = _headline(page)
    assert headline == "No printer address"
    assert '<a href="/printers#add">Add the printer address</a>' in card
    assert "#status-advanced" not in card and "All good" not in page


def test_get_status_with_an_address_and_everything_running_says_all_good(tmp_path,
                                                                         monkeypatch):
    """The control: the same route says All good once the address is set,
    the listener beats and the printer answers, and shows the live card."""
    page, snap = _status_page(tmp_path, monkeypatch, printers=GARAGE,
                              listener_running=True, printer_status_func=_idle)
    assert snap["printer_address"]["configured"] is True and snap["ok"] is True
    headline, card = _headline(page)
    assert headline == "All good"
    assert "No printer address" not in page and "/printers#add" not in card
    assert "dash-unavailable" not in page


def test_get_status_with_an_address_and_a_stopped_listener_says_attention(tmp_path,
                                                                          monkeypatch):
    # With the address set, the general headline carries no address link.
    page, snap = _status_page(tmp_path, monkeypatch, printers=GARAGE,
                              printer_status_func=_idle)
    assert snap["printer_address"]["configured"] is True and snap["ok"] is False
    headline, card = _headline(page)
    assert headline == "Attention needed"
    assert '<a href="#status-advanced">See what needs attention</a>' in card
    assert "No printer address" not in page and "/printers#add" not in card


# -- #1768: Files ---------------------------------------------------------------


def test_inbox_start_in_chat_starts_a_print_intake_on_the_chat_page(chat, monkeypatch):
    srv, port, _data = chat
    seen = []
    _reply_intake(monkeypatch, seen)
    me = browser(port)
    token = srv.session_store.form_token
    body, ctype = multipart(token, "inboxed.stl", b"solid x\nendsolid x\n")
    status_code, _h, _p = call(port, "POST", "/upload", body=body, headers=me,
                               content_type=ctype)
    assert status_code == 200
    _code, _h, payload = call(port, "GET", "/upload", headers=me)
    page = payload.decode()
    start = page.index('<form method="post" action="/chat/inbox"')
    form = page[start:page.index("</form>", start)]
    assert "<button type=\"submit\">Start in chat</button>" in form
    assert 'name="name" value="inboxed.stl"' in form
    # The inbox offers no form that posts into the old workflow page.
    assert 'action="/workflow' not in page
    body = urllib.parse.urlencode({"_csrf": token, "name": "inboxed.stl"})
    status_code, headers, _p = call(port, "POST", "/chat/inbox", body=body, headers=me)
    assert status_code == 303 and headers["Location"] == "/chat"
    wait_chat(port, me, lambda p: "Intake started for a file." in p)
    # The intake got the file as a file dropped in chat: a print intake.
    [event] = seen
    assert [Path(p).name for p in event.media_urls] == ["inboxed.stl"]
    assert event.text == "" and "design_handoff" not in event.metadata
    # A name that is not in the inbox starts nothing.
    body = urllib.parse.urlencode({"_csrf": token, "name": "../local.yaml"})
    status_code, headers, _p = call(port, "POST", "/chat/inbox", body=body, headers=me)
    assert status_code == 303 and headers["Location"] == "/upload"
    assert len(seen) == 1


def _catalog_links(page):
    """Each catalog row's link, by design id."""
    listing = page[page.index('<div id="design-list">'):]
    return {sid: href.replace("&amp;", "&") for href, sid in re.findall(
        r'<a href="(/chat\?view=design&amp;thread=([0-9A-Za-z_-]+))">', listing)}


def test_a_design_in_the_catalog_opens_that_design_in_chat(server, flow_cfg, pipeline):
    me = Browser(server)
    start_design(server, me)
    old = current_session(flow_cfg, me)
    me.post("/designs/new")
    me.say("a 30 mm cube")
    open_question(server, me, "the new design's question")
    new = current_session(flow_cfg, me)
    assert new["id"] != old["id"]

    page = me.page()
    links = _catalog_links(page)
    assert set(links) == {old["id"], new["id"]}
    assert links[old["id"]] != links[new["id"]]
    # No config syntax on the page: no table name and no key = value line.
    # The conversation is left out: it quotes the design's own source.
    visible = re.sub(r"<script.*?</script>|<style.*?</style>", "",
                     page.replace(thread_text(page), ""), flags=re.S)
    visible = re.sub(r"<[^>]+>", " ", visible)
    assert not re.search(r"\[\[?[a-z_]+(\.[a-z_]+)*\]\]?", visible)
    assert not re.search(r"\b[a-z_.]+\s*=\s*\S", visible)
    assert "PRINT_HANDY__" not in visible and ".yaml" not in visible

    # The open design's row is the chat design view, showing that design.
    status_code, payload = me.request("GET", links[new["id"]])
    assert status_code == 200
    assert "a 30 mm cube" in thread_text(payload.decode())
    # The other row goes to that design, not to whatever thread is open.
    conn = http.client.HTTPConnection("127.0.0.1", me.port, timeout=15)
    try:
        conn.request("GET", links[old["id"]], headers={
            "Cookie": "; ".join(f"{k}={v}" for k, v in me.cookies.items())})
        response = conn.getresponse()
        response.read()
        assert response.status == 303
        assert response.getheader("Location") == f"/designs/{old['id']}"
        # A GET never changes which thread this browser has open.
        assert not any(value.startswith("webui_design=")
                       for value in _set_cookies(response.getheaders()))
    finally:
        conn.close()
    assert current_session(flow_cfg, me)["id"] == new["id"]
    detail = me.page(f"/designs/{old['id']}")
    assert "Design turn 1" in detail
    assert f'action="/designs/{old["id"]}/continue"' in detail
    # Continue (the session+csrf form) is what brings it into chat.
    me.post(f"/designs/{old['id']}/continue")
    assert current_session(flow_cfg, me)["id"] == old["id"]
    status_code, payload = me.request("GET", links[old["id"]])
    assert status_code == 200 and "Design turn 1" in thread_text(payload.decode())

    # Another browser did not start it: its link shows where it carries on.
    visitor = Browser(server)
    visitor.page()
    status_code, payload = visitor.request("GET", f"/designs/{old['id']}")
    assert status_code == 200 and b"carries on there" in payload
    # A design that is no longer kept is the design view with a note.
    status_code, payload = me.request("GET", "/chat?view=design&thread=gone000000")
    assert status_code == 200 and b"That design is no longer kept here." in payload
