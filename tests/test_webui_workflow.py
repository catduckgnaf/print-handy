"""#1450, #2331: the retired Workflow page's routes run the link/upload intake in Chat.

Both entries (a pasted link, an uploaded file, plus an inbox file
started from the Upload page) go through the real server routes and
the real WebChatService/BotCore routing, with prepared_intake doubled
the way tests/bot/test_web_chat.py doubles it: the double asks its
questions through the real prompt machinery and writes the receipt the
real intake writes (bound to the session's thread, naming the sliced
file), so the page's buttons, its reattachment, and its download are
exercised end to end. The intake's own internals (and the real
bed-clear record) are the pipeline suites' subject.
"""
from __future__ import annotations

import concurrent.futures
import http.client
import json
import re
import threading
import time
import urllib.parse
from pathlib import Path
from unittest import mock

import pytest

from print_handy import settings
from print_handy.webui import server as webui_server
from print_handy.webui import upload, workflow

GCODE = "G28\nG1 X10 Y10 E1\n"
START_LABEL = "Start this exact plate? (bed is clear)"
MENU = [START_LABEL, "Send the files here", "Done, don't print"]
LINK = "https://www.printables.com/model/123456-workflow-widget"
STL = b"solid widget\nendsolid widget\n"


def load_settings(tmp, extra=""):
    local = Path(tmp) / "local.yaml"
    local.write_text(
        f"paths:\n  state_home: {tmp}/hermes\n"
        "webui:\n  enabled: true\n  port: 8765\n" + extra)
    return settings.load(local=local, environ={})


@pytest.fixture()
def harness(tmp_path, monkeypatch):
    """A running server plus the doubled intake, on tmp state."""
    from print_handy.core import prepared_intake, printer_state
    from print_handy.runtime import _config

    data = load_settings(tmp_path)
    data["paths"]["archive"] = str(tmp_path / "archive")
    monkeypatch.setattr(_config, "_override", data)
    seen = {"answers": [], "starts": [], "events": []}

    async def fake_prepare(event, adapter_arg, state, root, reuse=None, **kwargs):
        from print_handy.bot import runtime
        from print_handy.core import link_intake
        source = event.source
        key = runtime.session_key(source)
        seen["events"].append(event)
        root = Path(root)
        iid = f"wf-{event.message_id}"
        color = await link_intake.ask(adapter_arg, source, key,
                                      "Which color?", ["Black", "White"])
        seen["answers"].append(color)
        # Plates are written under the job archive, as the real intake does.
        folder = tmp_path / "archive" / "job" / iid
        folder.mkdir(parents=True, exist_ok=True)
        root.mkdir(parents=True, exist_ok=True)
        gcode = folder / "plate_1.gcode"
        gcode.write_text(GCODE, encoding="utf-8")
        receipt = {"intake_id": iid, "url": "test", "status": "SLICED",
                   "sliced": True, "uploaded": False, "started": False,
                   "chat_id": source.chat_id, "thread_id": source.thread_id,
                   "platform": "webui", "gcodes": [str(gcode)],
                   "deliveries": []}
        (root / f"{iid}.json").write_text(json.dumps(receipt), encoding="utf-8")
        pick = await link_intake.ask(adapter_arg, source, key,
                                     "Sliced. What now?", MENU)
        seen["answers"].append(pick)
        if pick == 0:
            receipt["bed_clear_approval"] = {
                "job_json": str(folder / "JOB.json"), "gcode": str(gcode),
                "via": "button"}
            receipt["status"] = "START_REQUESTED"
            seen["starts"].append(str(gcode))
        elif pick == 1:
            receipt["deliveries"] = [{"method": "discord", "complete": True}]
            receipt["status"] = "SLICED_NOT_STARTED"
        else:
            receipt["status"] = "SLICED_NOT_STARTED"
        (root / f"{iid}.json").write_text(json.dumps(receipt), encoding="utf-8")
        if pick == 1:
            await adapter_arg.send(chat_id=source.chat_id, content="Your sliced file.",
                                   files=[str(gcode)])
        await adapter_arg.send(chat_id=source.chat_id, content="All done.")
        return {"action": "skip", "reason": "test intake"}

    srv = webui_server.make_server(data, environ={}, port=0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    with mock.patch.object(prepared_intake, "prepare_link", fake_prepare), \
            mock.patch.object(printer_state, "load", return_value={}):
        yield srv, srv.server_address[1], seen, data
    srv.shutdown()


def call(port, method, path, body=None, headers=None, content_type=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = dict(headers or {})
    if body is not None:
        hdrs["Content-Type"] = content_type or "application/x-www-form-urlencoded"
    conn.request(method, path, body=body, headers=hdrs)
    response = conn.getresponse()
    payload = response.read()
    status, out_headers = response.status, dict(response.getheaders())
    conn.close()
    return status, out_headers, payload


def browser(port):
    """A browser session: the cookie the first chat page issues."""
    status, headers, _page = call(port, "GET", "/chat")
    assert status == 200
    cookie = headers.get("Set-Cookie") or ""
    assert cookie.startswith(webui_server.CHAT_COOKIE + "=")
    return {"Cookie": cookie.split(";")[0]}


def wait_page(port, headers, needle, timeout=15.0):
    deadline = time.time() + timeout
    page = ""
    while time.time() < deadline:
        status, _h, payload = call(port, "GET", "/chat", headers=headers)
        page = payload.decode("utf-8", "replace")
        if needle in page:
            return page
        time.sleep(0.05)
    raise AssertionError(f"{needle!r} never appeared; page tail: {page[-800:]}")


def answer_current_question(port, srv, headers, index, route="/workflow/choice"):
    """Press one button of the open question, through the old route by default."""
    page = wait_page(port, headers, 'action="/chat/choice"')
    match = re.search(r'name="clarify_id" value="([^"]+)"', page)
    assert match, page[-800:]
    body = urllib.parse.urlencode({"_csrf": srv.session_store.form_token,
                                   "clarify_id": match.group(1), "index": index})
    status, out, _p = call(port, "POST", route, body=body, headers=headers)
    assert (status, out["Location"]) == (303, "/chat")


def multipart(token, filename, content):
    """A file form's body and content type; a None token or filename leaves that field out."""
    boundary = "----workflowtestboundary"
    body = b""
    if token is not None:
        body += (f"--{boundary}\r\n"
                 f'Content-Disposition: form-data; name="_csrf"\r\n\r\n{token}\r\n').encode()
    if filename is not None:
        body += (f"--{boundary}\r\n"
                 f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                 "Content-Type: application/octet-stream\r\n\r\n").encode() + content + b"\r\n"
    return body + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def post_form(port, path, headers, **fields):
    return call(port, "POST", path, body=urllib.parse.urlencode(fields), headers=headers)


def put_in_inbox(data, name="inboxed.stl"):
    folder = upload.inbox_dir(data)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(STL)


def inbox_names(data):
    return [row[0] for row in upload.list_inbox(data)]


def drive_to_menu(port, srv, headers, route="/workflow/choice"):
    """Answer the color question; land on the final download-or-print menu."""
    wait_page(port, headers, "Which color?")
    answer_current_question(port, srv, headers, 1, route=route)
    wait_page(port, headers, "Sliced. What now?")
    page = wait_page(port, headers, "Send the files here")
    assert "Done, don&#x27;t print" in page or "Done, don't print" in page
    return page


# -- the two endings, one per entry -------------------------------------------


def test_link_entry_download_ending(harness):
    srv, port, seen, data = harness
    me = browser(port)
    status, _h, page = call(port, "GET", "/sources", headers=me)
    assert 'action="/workflow/link"' in page.decode()
    body = urllib.parse.urlencode(
        {"_csrf": srv.session_store.form_token,
         "url": "https://www.printables.com/model/123456-workflow-widget"})
    status, headers, _p = call(port, "POST", "/workflow/link", body=body, headers=me)
    assert (status, headers["Location"]) == (303, "/chat")
    drive_to_menu(port, srv, me)
    answer_current_question(port, srv, me, 1)  # Send the files here
    page = wait_page(port, me, "/workflow/download/")
    match = re.search(r'href="(/workflow/download/[^"]+)"', page)
    assert match, page[-800:]
    status, headers, payload = call(port, "GET", match.group(1), headers=me)
    assert status == 200 and payload == GCODE.encode()
    assert headers["Content-Disposition"] == 'attachment; filename="plate_1.gcode"'
    [receipt] = workflow._receipts(data)
    assert receipt["deliveries"] and "bed_clear_approval" not in receipt
    assert seen["starts"] == []
    assert seen["answers"] == [1, 1]  # both presses went through /workflow/choice


@pytest.mark.parametrize("entry", ["link", "file"])
def test_chat_itself_runs_the_whole_journey(harness, entry):
    """Start, answer and download through Chat's own forms, no old address but the download."""
    srv, port, seen, _data = harness
    me = browser(port)
    token = srv.session_store.form_token
    page = call(port, "GET", "/chat", headers=me)[2].decode()
    if entry == "link":
        assert 'action="/chat" class="chat-composer"' in page
        status, headers, _p = post_form(port, "/chat", me, _csrf=token, text=LINK)
    else:
        assert 'action="/chat/attach"' in page
        body, ctype = multipart(token, "widget.stl", STL)
        status, headers, _p = call(port, "POST", "/chat/attach", body=body, headers=me,
                                   content_type=ctype)
    assert (status, headers["Location"]) == (303, "/chat")
    drive_to_menu(port, srv, me, route="/chat/choice")
    answer_current_question(port, srv, me, 1, route="/chat/choice")  # Send the files here
    page = wait_page(port, me, "/workflow/download/")
    url = re.search(r'href="(/workflow/download/[^"]+)"', page).group(1)
    status, _h, payload = call(port, "GET", url, headers=me)
    assert status == 200 and payload == GCODE.encode()
    assert seen["answers"] == [1, 1] and seen["starts"] == []
    [event] = seen["events"]
    assert [Path(p).name for p in event.media_urls] == ([] if entry == "link" else ["widget.stl"])


def test_upload_entry_send_to_printer_ending(harness):
    srv, port, seen, data = harness
    me = browser(port)
    body, ctype = multipart(srv.session_store.form_token, "widget.stl", b"solid widget\nendsolid widget\n")
    status, headers, _p = call(port, "POST", "/workflow/upload", body=body,
                               headers=me, content_type=ctype)
    assert (status, headers["Location"]) == (303, "/chat")
    drive_to_menu(port, srv, me)
    answer_current_question(port, srv, me, 0)  # Start: the bed-clear button
    wait_page(port, me, "All done.")
    [receipt] = workflow._receipts(data)
    assert receipt["bed_clear_approval"]["via"] == "button"
    assert seen["starts"] == receipt["gcodes"]
    # The intake event carried the uploaded file, like a file dropped in chat.
    [event] = seen["events"]
    assert [Path(p).name for p in event.media_urls] == ["widget.stl"]


@pytest.mark.parametrize("route", ["/chat/inbox", "/workflow/start"])
def test_inbox_file_starts_from_the_upload_page(harness, tmp_path, route):
    srv, port, seen, data = harness
    me = browser(port)
    body, ctype = multipart(srv.session_store.form_token, "inboxed.stl", b"solid x\nendsolid x\n")
    status, _h, _p = call(port, "POST", "/upload", body=body, headers=me,
                          content_type=ctype)
    assert status == 200
    status, _h, page = call(port, "GET", "/upload", headers=me)
    assert 'action="/chat/inbox"' in page.decode()
    body = urllib.parse.urlencode({"_csrf": srv.session_store.form_token, "name": "inboxed.stl"})
    status, headers, _p = call(port, "POST", route, body=body, headers=me)
    assert (status, headers["Location"]) == (303, "/chat")
    drive_to_menu(port, srv, me)
    answer_current_question(port, srv, me, 2)  # Done, don't print
    wait_page(port, me, "All done.")
    assert seen["starts"] == []
    [event] = seen["events"]
    assert [Path(p).name for p in event.media_urls] == ["inboxed.stl"]


# -- reattachment and guards ----------------------------------------------------


def test_leaving_and_returning_reattaches(harness):
    srv, port, seen, data = harness
    me = browser(port)
    body = urllib.parse.urlencode(
        {"_csrf": srv.session_store.form_token,
         "url": "https://www.printables.com/model/123456-workflow-widget"})
    call(port, "POST", "/workflow/link", body=body, headers=me)
    first = wait_page(port, me, "Which color?")
    # A fresh page load shows the same open question, not a restart.
    again = wait_page(port, me, "Which color?")
    assert 'action="/chat/choice"' in again
    assert first.count("Which color?") >= 1 and again.count("Which color?") >= 1
    # A second start while one is running is refused, with the reason.
    status, _h, page = call(port, "POST", "/workflow/link", body=body, headers=me)
    assert status == 200 and "already running" in page.decode()
    assert len(seen["events"]) == 1
    # Finish, leave, return: the downloads are still there.
    drive_to_menu(port, srv, me)
    answer_current_question(port, srv, me, 1)
    wait_page(port, me, "/workflow/download/")
    wait_page(port, me, "/workflow/download/")


def test_download_belongs_to_the_session_that_sliced(harness):
    srv, port, seen, data = harness
    me = browser(port)
    body = urllib.parse.urlencode(
        {"_csrf": srv.session_store.form_token,
         "url": "https://www.printables.com/model/123456-workflow-widget"})
    call(port, "POST", "/workflow/link", body=body, headers=me)
    drive_to_menu(port, srv, me)
    answer_current_question(port, srv, me, 1)
    page = wait_page(port, me, "/workflow/download/")
    url = re.search(r'href="(/workflow/download/[^"]+)"', page).group(1)
    other = browser(port)  # a second browser: a different session scope
    status, _h, _p = call(port, "GET", url, headers=other)
    assert status == 404
    status, _h, _p = call(port, "GET", "/workflow/download/nope/0", headers=me)
    assert status == 404
    status, _h, _p = call(port, "GET", url + "9", headers=me)
    assert status == 404


def test_an_open_workflow_tab_polls_the_chat_state(harness):
    srv, port, seen, data = harness
    me = browser(port)
    status, headers, _p = call(port, "GET", "/workflow/state", headers=me)
    assert (status, headers["Location"]) == (303, "/chat/state")
    status, _h, payload = call(port, "GET", headers["Location"], headers=me)
    assert status == 200 and set(json.loads(payload)) == {"seq", "pending"}


def test_refusals_of_the_old_routes_show_on_the_chat_page(harness):
    srv, port, seen, data = harness
    me = browser(port)
    token = srv.session_store.form_token
    body = urllib.parse.urlencode({"_csrf": token, "clarify_id": "closed", "index": 0})
    status, _h, page = call(port, "POST", "/workflow/choice", body=body, headers=me)
    assert status == 200 and b'class="error"' in page and b"chat-composer" in page
    body = urllib.parse.urlencode({"_csrf": token, "name": "missing.stl"})
    status, _h, page = call(port, "POST", "/workflow/start", body=body, headers=me)
    assert status == 200 and b"no longer in the inbox" in page and b"chat-composer" in page
    body, ctype = multipart(token, "notes.txt", b"not a model")
    status, _h, page = call(port, "POST", "/workflow/upload", body=body, headers=me, content_type=ctype)
    assert status == 400 and b'<a href="/chat">Back</a>' in page
    assert seen["events"] == []


@pytest.mark.parametrize("token", [None, "not-the-form-token"], ids=["missing", "wrong"])
def test_the_old_routes_refuse_a_missing_or_wrong_form_token(harness, token):
    srv, port, seen, data = harness
    me = browser(port)
    put_in_inbox(data)
    given = {} if token is None else {"_csrf": token}

    def refused(answer):
        status, _h, page = answer
        assert status == 403 and b'<a href="/chat">Back</a>' in page

    refused(post_form(port, "/workflow/link", me, url=LINK, **given))
    refused(post_form(port, "/workflow/start", me, name="inboxed.stl", **given))
    body, ctype = multipart(token, "widget.stl", STL)
    refused(call(port, "POST", "/workflow/upload", body=body, headers=me, content_type=ctype))
    assert inbox_names(data) == ["inboxed.stl"]  # the refused upload was not kept
    # A refused press leaves the question open for a real one.
    post_form(port, "/workflow/link", me, _csrf=srv.session_store.form_token, url=LINK)
    page = wait_page(port, me, "Which color?")
    clarify_id = re.search(r'name="clarify_id" value="([^"]+)"', page).group(1)
    refused(post_form(port, "/workflow/choice", me, clarify_id=clarify_id, index=0, **given))
    drive_to_menu(port, srv, me)
    answer_current_question(port, srv, me, 2)
    wait_page(port, me, "All done.")
    assert seen["answers"] == [1, 2] and len(seen["events"]) == 1


@pytest.mark.parametrize("route", ["/workflow/link", "/workflow/choice", "/workflow/start"])
def test_the_old_form_routes_refuse_a_body_that_is_not_a_small_form(harness, route):
    _srv, port, seen, _data = harness
    me = browser(port)
    for body, ctype, code, reason in (
            (b"{}", "application/json", 415, b"must be application/x-www-form-urlencoded"),
            (b"x" * 70000, None, 413, b"form body too large")):
        status, _h, page = call(port, "POST", route, body=body, headers=me, content_type=ctype)
        assert status == code and reason in page and b'<a href="/chat">Back</a>' in page
    status, _h, page = call(port, "POST", route, body=b"", headers={**me, "Content-Length": "x"})
    assert status == 400 and b"bad Content-Length" in page and b'<a href="/chat">Back</a>' in page
    assert seen["events"] == []


def test_a_running_intake_refuses_a_second_inbox_start_or_upload(harness):
    """The link route's own case is in test_leaving_and_returning_reattaches."""
    srv, port, seen, data = harness
    me = browser(port)
    token = srv.session_store.form_token
    put_in_inbox(data)
    post_form(port, "/workflow/link", me, _csrf=token, url=LINK)
    wait_page(port, me, "Which color?")
    body, ctype = multipart(token, "widget.stl", STL)
    for status, _h, page in (
            post_form(port, "/workflow/start", me, _csrf=token, name="inboxed.stl"),
            call(port, "POST", "/workflow/upload", body=body, headers=me, content_type=ctype)):
        assert status == 200 and b"already running" in page and b"chat-composer" in page
    assert inbox_names(data) == ["inboxed.stl"]
    drive_to_menu(port, srv, me)
    answer_current_question(port, srv, me, 2)
    wait_page(port, me, "All done.")
    assert len(seen["events"]) == 1


def test_the_message_limit_refuses_every_old_start(harness, monkeypatch):
    from print_handy.bot import web
    srv, port, seen, data = harness
    me = browser(port)
    token = srv.session_store.form_token
    put_in_inbox(data)
    monkeypatch.setattr(web, "RATE_LIMIT_PER_MINUTE", 0)
    for status, _h, page in (
            post_form(port, "/workflow/link", me, _csrf=token, url=LINK),
            post_form(port, "/workflow/start", me, _csrf=token, name="inboxed.stl")):
        assert status == 200 and b'class="error"' in page and b"Too many messages" in page
        assert b"chat-composer" in page
    body, ctype = multipart(token, "widget.stl", STL)
    status, _h, page = call(port, "POST", "/workflow/upload", body=body, headers=me, content_type=ctype)
    # The upload itself worked, so the page says where the file is.
    assert status == 200 and b"widget.stl is in the inbox" in page and b"could not be started" in page
    assert sorted(inbox_names(data)) == ["inboxed.stl", "widget.stl"]
    assert seen["events"] == []


def test_a_press_that_does_not_reach_the_bot_leaves_the_question_open(harness):
    srv, port, seen, _data = harness
    me = browser(port)
    token = srv.session_store.form_token
    post_form(port, "/workflow/link", me, _csrf=token, url=LINK)
    page = wait_page(port, me, "Which color?")
    clarify_id = re.search(r'name="clarify_id" value="([^"]+)"', page).group(1)
    service = webui_server.chat_service_for(srv)
    with mock.patch.object(service, "answer", side_effect=concurrent.futures.TimeoutError):
        status, _h, page = post_form(port, "/workflow/choice", me, _csrf=token,
                                     clarify_id=clarify_id, index=0)
    assert status == 200 and b"reach the bot in time" in page and b"chat-composer" in page
    # An index that is no number presses nothing and goes back to Chat.
    status, headers, _p = post_form(port, "/workflow/choice", me, _csrf=token,
                                    clarify_id=clarify_id, index="x")
    assert (status, headers["Location"]) == (303, "/chat")
    drive_to_menu(port, srv, me)
    answer_current_question(port, srv, me, 2)
    wait_page(port, me, "All done.")
    assert seen["answers"] == [1, 2]


def _broken_disk(*_args, **_kwargs):
    raise OSError("no space left")


@pytest.mark.parametrize(("code", "reason", "sent", "patched"), [
    pytest.param(400, "no file was attached", {"filename": None}, {}, id="no-file"),
    pytest.param(400, "the file is empty", {"content": b""}, {}, id="empty-file"),
    pytest.param(400, "could not read the upload form", {"cut": 10}, {}, id="cut-short"),
    pytest.param(400, "bad Content-Length", {"length": "x"}, {}, id="bad-length"),
    pytest.param(415, "uploads must be multipart/form-data", {"form": True}, {}, id="not-multipart"),
    pytest.param(413, "upload too large", {},
                 {"MAX_UPLOAD_BYTES": 1, "MULTIPART_OVERHEAD_BYTES": 1}, id="too-large"),
    pytest.param(507, upload.INBOX_FULL, {}, {"INBOX_QUOTA_BYTES": 1}, id="inbox-full"),
    pytest.param(507, upload.INBOX_FULL, {},
                 {"save_upload": lambda *_a, **_k: (None, upload.INBOX_FULL)}, id="inbox-full-at-save"),
    pytest.param(503, "Try again in a moment", {}, {"UPLOAD_SLOTS": upload._UploadSlots(0)},
                 id="uploads-busy"),
    pytest.param(500, "the upload could not be received", {},
                 {"parse_multipart_stream": _broken_disk}, id="disk-error"),
])
def test_the_old_upload_refuses_and_points_back_to_chat(harness, monkeypatch, code, reason, sent, patched):
    srv, port, seen, data = harness
    me = browser(port)
    token = srv.session_store.form_token
    body, ctype = multipart(token, sent.get("filename", "widget.stl"), sent.get("content", STL))
    headers = dict(me)
    if "cut" in sent:
        body = body[:-sent["cut"]]
    if "length" in sent:
        body, headers["Content-Length"] = b"", sent["length"]
    if "form" in sent:
        body, ctype = urllib.parse.urlencode({"_csrf": token}), None
    for name, value in patched.items():
        monkeypatch.setattr(upload, name, value)
    status, out, page = call(port, "POST", "/workflow/upload", body=body, headers=headers,
                             content_type=ctype)
    assert status == code and reason in page.decode()
    assert b'<a href="/chat">Back</a>' in page
    assert out.get("Retry-After") == ("30" if code == 503 else None)
    assert inbox_names(data) == [] and seen["events"] == []


def test_no_page_links_to_the_retired_workflow_page(harness):
    from print_handy.webui import shell
    srv, port, seen, data = harness
    me = browser(port)
    assert "/workflow" not in dict(shell.NAV)
    assert not [group for group, (_label, pages) in shell.NAV_GROUPS.items() if "/workflow" in pages]
    for path in ("/", "/chat", "/chat?view=design", "/chat/clear", "/sources", "/convert", "/upload",
                 "/sliced"):
        status, _h, page = call(port, "GET", path, headers=me)
        assert status == 200 and b'href="/workflow"' not in page, path
    # Every other page too: only the route table names the address in code.
    package = Path(shell.__file__).resolve().parents[1]
    named = [path.relative_to(package).as_posix() for path in sorted(package.rglob("*.py"))
             if re.search(r"""["'(]/workflow(?:/state)?[?#"'\\)]""", path.read_text(encoding="utf-8"))]
    assert named == ["webui/routes.py"]


@pytest.mark.parametrize(("path", "target"), [("/workflow", "/chat"), ("/workflow/state", "/chat/state")])
def test_the_web_ui_guide_documents_the_redirects(harness, path, target):
    _srv, port, _seen, _data = harness
    guide = (Path(__file__).resolve().parents[1] / "docs" / "WEBUI.md").read_text(encoding="utf-8")
    [row] = [line for line in guide.splitlines() if line.startswith(f"| `GET {path}` |")]
    assert f"Redirects to `{target}`" in row
    assert call(port, "GET", path)[1]["Location"] == target
    assert "Chat and Workflow pages" not in guide


# -- the receipt binding, directly ----------------------------------------------


def _write_receipt(tmp_path, scope, iid="abc", gcode=None):
    root = workflow.intake_root(load_settings(tmp_path))
    root.mkdir(parents=True, exist_ok=True)
    receipt = {"intake_id": iid, "platform": "webui", "thread_id": scope,
               "status": "SLICED_NOT_STARTED",
               "gcodes": [str(gcode)] if gcode else []}
    (root / f"{iid}.json").write_text(json.dumps(receipt), encoding="utf-8")
    return receipt


def test_receipt_lookup_is_scope_bound(tmp_path):
    data = load_settings(tmp_path)
    data["paths"]["archive"] = str(tmp_path / "archive")
    gcode = tmp_path / "archive" / "job" / "intake-abc" / "plate_1.gcode"
    gcode.parent.mkdir(parents=True)
    gcode.write_text(GCODE, encoding="utf-8")
    _write_receipt(tmp_path, "scope-a", gcode=gcode)
    assert workflow.receipt_for(data, "scope-a", "abc")["intake_id"] == "abc"
    assert workflow.receipt_for(data, "scope-b", "abc") is None
    assert workflow.download_target(data, "scope-a", "abc", "0") == gcode
    assert workflow.download_target(data, "scope-b", "abc", "0") is None
    assert workflow.download_target(data, "scope-a", "abc", "1") is None
    assert workflow.download_target(data, "scope-a", "abc", "../0") is None
    assert workflow.content_type(gcode).startswith("text/plain")


def test_sources_page_form_follows_the_chat_switch(tmp_path):
    from print_handy.webui import sources
    page = sources.render_sources_page(form_token="tok", chat_enabled=True)
    assert 'action="/workflow/link"' in page and 'name="_csrf" value="tok"' in page
    page = sources.render_sources_page(form_token="tok", chat_enabled=False)
    assert 'action="/workflow/link"' not in page
    assert "Web chat is not enabled" in page


def test_disabled_chat_disables_the_workflow(tmp_path, monkeypatch):
    from print_handy.runtime import _config
    data = load_settings(tmp_path, extra="  chat_enabled: false\n")
    monkeypatch.setattr(_config, "_override", data)
    srv = webui_server.make_server(data, environ={}, port=0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        port = srv.server_address[1]
        status, headers, _p = call(port, "GET", "/workflow")
        assert (status, headers["Location"]) == (303, "/chat")
        status, _h, page = call(port, "GET", "/chat")
        assert status == 200 and "Web chat is turned off" in page.decode()
        token = srv.session_store.form_token
        put_in_inbox(data)
        body, ctype = multipart(token, "widget.stl", STL)
        for status, _h, page in (
                post_form(port, "/workflow/link", {}, _csrf=token, url=LINK),
                post_form(port, "/workflow/choice", {}, _csrf=token, clarify_id="any", index=0),
                post_form(port, "/workflow/start", {}, _csrf=token, name="inboxed.stl"),
                call(port, "POST", "/workflow/upload", body=body, content_type=ctype)):
            assert status == 200 and "Web chat is turned off" in page.decode()
        assert inbox_names(data) == ["inboxed.stl"]  # the upload was not taken
    finally:
        srv.shutdown()


def test_download_target_serves_only_plate_files(tmp_path):
    """A receipt naming something that is not a plate file resolves nothing
    (review of #1464: the receipt was trusted for the path)."""
    from print_handy.webui import workflow

    secret = tmp_path / "settings.toml"
    secret.write_text("token = 1")
    plate = tmp_path / "plate_1.gcode"
    plate.write_text("G28")
    receipt = {"intake_id": "abc", "gcodes": [str(secret), str(plate)]}
    data = {"paths": {"state_home": tmp_path}}
    with mock.patch.object(workflow, "archive_root", return_value=tmp_path):
        with mock.patch.object(workflow, "receipt_for", return_value=receipt):
            assert workflow.download_target(data, "scope", "abc", "0") is None
            assert workflow.download_target(data, "scope", "abc", "1") == plate.resolve()
            assert workflow.download_target(data, "scope", "abc", "²") is None


def test_download_target_rejects_plate_outside_archive(tmp_path):
    """A receipt cannot expose a plate path outside the configured archive."""
    from print_handy.webui import workflow

    archive = tmp_path / "archive"
    archive.mkdir()
    external = tmp_path / "plate_1.gcode"
    external.write_text("G28")
    receipt = {"intake_id": "abc", "gcodes": [str(external)]}
    data = {"paths": {"state_home": tmp_path}}
    with mock.patch.object(workflow, "archive_root", return_value=archive):
        with mock.patch.object(workflow, "receipt_for", return_value=receipt):
            assert workflow.download_target(data, "scope", "abc", "0") is None


def test_download_serves_a_plate_from_the_job_archive_not_the_receipts_folder(tmp_path):
    """Plates are written under the job archive; the receipts folder holds only receipts."""
    data = load_settings(tmp_path)
    data["paths"]["archive"] = str(tmp_path / "archive")
    plate = tmp_path / "archive" / "benchy" / "intake-abc" / "plate_1.gcode"
    plate.parent.mkdir(parents=True)
    plate.write_text(GCODE, encoding="utf-8")
    _write_receipt(tmp_path, "s", gcode=plate)
    assert workflow.download_target(data, "s", "abc", "0") == plate.resolve()
    # A plate beside the receipts, outside the archive, is not served.
    stray = workflow.intake_root(data) / "job" / "plate_1.gcode"
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_text(GCODE, encoding="utf-8")
    _write_receipt(tmp_path, "s", gcode=stray)
    assert workflow.download_target(data, "s", "abc", "0") is None
