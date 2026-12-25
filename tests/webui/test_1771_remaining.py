"""Behavior landed for the rest of #1771 that does not need a device or a browser audit."""
import ast
from pathlib import Path

from print_handy.webui import catalog, chat, shell


def test_every_catalog_call_declares_a_level():
    tree = ast.parse(Path(catalog.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_field":
            assert any(kw.arg == "level" for kw in node.keywords)
    for field in catalog.CATALOG:
        assert field.level in {"basic", "advanced"}
        assert "[" not in field.help and "[[" not in field.help
    for note in catalog.GROUP_FILE_ONLY_NOTES.values():
        assert "[" not in note


def test_chat_poll_does_not_reload_the_page():
    class Service:
        def busy(self):
            return True

        def open_prompt(self):
            return None

        def entries(self):
            return [{"seq": 7, "kind": "operator", "content": "hello"}]

    page = chat.render_chat_page(Service(), form_token="t")
    assert "location.reload" not in page
    assert 'id="live-region"' in page
    assert 'class="chat-composer"' in page
    assert "fetch('/chat/state'" in page
    assert "innerHTML" not in page
    live = chat.render_live_region(Service(), form_token="t")
    assert live.startswith('<div id="live-region">')
    assert "<form" not in live


def test_files_tab_is_in_the_header():
    assert ("/sliced", "Files") in shell.NAV
    assert "/upload" in shell.NAV_GROUPS["/sliced"][1]
    assert "/sliced" not in shell.NAV_GROUPS["/designs"][1]


def test_two_open_prompts_both_have_buttons():
    class Service:
        def busy(self):
            return False

        def open_prompt(self):
            return self.open_prompts()[-1]

        def open_prompts(self):
            return [
                {"clarify_id": "a", "question": "First?", "choices": ["Slice and print now"]},
                {"clarify_id": "b", "question": "Second?", "choices": ["Cancel print request"]},
            ]

        def entries(self):
            return []

    page = chat.render_chat_page(Service(), form_token="t")
    assert page.count('action="/chat/choice"') == 2
    assert "Slice and print now" in page and "Cancel print request" in page
    assert page.index("Slice and print now") < page.index("Cancel print request")
    assert 'class="chat-composer"' in page
    assert page.index('id="live-region"') < page.index('class="chat-composer"')


def test_events_heartbeat_resync_and_drop_secret_topics():
    from print_handy.webui import api_v1

    api_v1.reset_for_tests()
    api_v1.publish("chat")
    api_v1.publish("session-token")
    body = api_v1.frames(since=None)
    assert "event: chat" in body
    assert "event: update" in body
    assert "token" not in body
    assert body.endswith(": heartbeat\n\n")
    assert body.index("event: chat") < body.index("event: update")
    api_v1.reset_for_tests()
    for _ in range(api_v1.KEEP + 1):
        api_v1.publish("chat")
    missed = api_v1.frames(since=0)
    assert "event: resync" in missed
    assert ": heartbeat" in missed


def test_running_low_renders_the_same_numbers_and_an_empty_state():
    from print_handy.webui.data_page import running_low

    payload = {"filament_forecast": {
        "state": "ok",
        "rows": [{"material": "PLA", "color": "Black", "on_hand_g": 866,
                  "reason": "about 12 days left", "used_30_g": 100, "used_90_g": 300,
                  "low": True}],
        "restock": {"rows": [{
            "material": "PLA", "color": "Black", "suggest_g": 400,
            "suggest_reason": "30 days on hand", "price_per_kg": 20,
            "price_source": "spool", "purchase_url": "https://shop.example/pla",
            "ordered": False, "pinned": False, "low": True,
        }], "total": 8.0, "total_label": "partial", "currency_note": ""},
    }}
    html = running_low(payload, form_token="tok")
    assert "866 g on hand" in html
    assert "about 12 days left" in html
    assert "400 g" in html and "20 per kg" in html
    assert "https://shop.example/pla" in html
    assert "Total 8.00 (partial)" in html
    assert 'action="/data/restock"' in html
    assert 'href="/data/restock.csv"' in html
    empty = running_low({"filament_forecast": {"state": "off", "rows": [], "restock": {}}})
    assert "Spoolman is not set up" in empty
    assert "0 g" not in empty


def test_designs_poll_follows_events_without_a_reload():
    from print_handy.webui.page_poll import swap_poll_script

    script = swap_poll_script(3, "/chat/state?view=design", "/chat?view=design", ["thread"], event_seq=41)
    # The stream has its own seq: the page subscribes from the stream's
    # seq at render time, not the transcript seq (see the replay
    # regression test below).
    assert "EventSource('/api/v1/events?since=41')" in script
    assert "location.reload" not in script
    assert "fetch('/chat/state?view=design'" in script


def test_gcode_link_is_receipt_scoped_and_preview_is_not_for_another_scope(tmp_path):
    from print_handy import settings
    from print_handy.webui import designs, transcript, workflow

    local = tmp_path / "local.yaml"
    local.write_text(f"paths:\n  state_home: {tmp_path}/hermes\nwebui:\n  enabled: true\n")
    data = settings.load(local=local, environ={})
    plate = tmp_path / "plate_1.gcode"
    plate.write_text("; gcode\n", encoding="utf-8")
    root = settings.state_dir(data) / "model-link-intakes"
    root.mkdir(parents=True)
    (root / "job.json").write_text(
        '{"intake_id": "in1", "platform": "webui", "thread_id": "s' + "ab" * 16
        + '", "gcodes": ["' + str(plate) + '"]}\n',
        encoding="utf-8")
    assert workflow.download_url_for_path(data, plate) == "/workflow/download/in1/0"
    html = transcript.render_log(
        [{"kind": "file", "url": "/workflow/download/in1/0", "name": "plate_1.gcode"},
         {"kind": "image", "url": "/designs/abc/preview?turn=1", "caption": "Turn 1"}])
    assert '<a href="/workflow/download/in1/0">plate_1.gcode</a>' in html
    assert '<img src="/designs/abc/preview?turn=1"' in html
    browser = "s" + "ab" * 16
    other = "s" + "cd" * 16
    session = {"owner_key": f"webui:{browser}d1:webui"}
    assert designs.turn_preview_allowed(session, browser)
    assert not designs.turn_preview_allowed(session, other)
    assert designs.turn_preview_allowed({"owner_key": "discord:1:user"}, other) is True


def test_main_transcript_survives_restart_and_keeps_the_newest_rows(tmp_path):
    from print_handy import settings
    from print_handy.bot.web import OUTBOX_LIMIT, WebChatService

    local = tmp_path / "local.yaml"
    local.write_text(
        f"paths:\n  state_home: {tmp_path}/hermes\nwebui:\n  enabled: true\n  chat_enabled: false\n")
    data = settings.load(local=local, environ={})
    scope = "s" + "ab" * 16
    first = WebChatService(data)
    try:
        first._append({"kind": "operator", "content": "keep me"}, scope)
    finally:
        first.close()
    second = WebChatService(data)
    try:
        assert any(row.get("content") == "keep me" for row in second.entries(scope=scope))
        rows = second.conversation_rows(scope)
        assert rows[0]["title"] == "keep me"
        for index in range(OUTBOX_LIMIT + 5):
            second._append({"kind": "operator", "content": f"n{index}"}, scope)
        kept = [row for row in second.entries(scope=scope) if str(row.get("content", "")).startswith("n")]
        assert len(kept) == OUTBOX_LIMIT
        assert kept[-1]["content"] == f"n{OUTBOX_LIMIT + 4}"
        assert all(row.get("content") != "keep me" for row in second.entries(scope=scope))
    finally:
        second.close()


def test_chat_modules_do_not_import_a_slicer_or_printer():
    root = Path(__file__).resolve().parents[2] / "print_handy" / "webui"
    for path in sorted(root.glob("chat*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert "slicer" not in (name or "")
                assert "printer" not in (name or "").split(".")


def test_new_chat_switches_conversation(tmp_path):
    import http.client
    import threading
    import urllib.parse

    from print_handy import settings
    from print_handy.webui import server as webui_server

    local = tmp_path / "local.yaml"
    local.write_text(
        f"paths:\n  state_home: {tmp_path}/hermes\nwebui:\n  enabled: true\n  port: 8765\n")
    data = settings.load(local=local, environ={})
    srv = webui_server.make_server(data, environ={}, port=0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        port = srv.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/chat")
        response = conn.getresponse()
        page = response.read().decode("utf-8", "replace")
        cookie = response.getheader("Set-Cookie") or ""
        conn.close()
        assert "New chat" in page and 'action="/chat/conversations"' in page
        assert "Start print intake" in page and 'action="/chat/attach"' in page
        token = srv.session_store.form_token
        body = urllib.parse.urlencode({"_csrf": token, "conv": "new"})
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", "/chat/conversations", body=body, headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": cookie.split(";", 1)[0],
        })
        response = conn.getresponse()
        response.read()
        cookies = [value for name, value in response.getheaders() if name.lower() == "set-cookie"]
        conn.close()
        assert response.status == 303
        assert any("webui_chat_conv=" in value for value in cookies)
    finally:
        srv.shutdown()


def _subscribed_since(script):
    import re
    match = re.search(r"EventSource\('/api/v1/events\?since=(\d+)'\)", script)
    assert match, "the page must subscribe from a fixed event seq"
    return match.group(1)


def test_a_poll_page_does_not_replay_events_from_before_it_was_rendered():
    """A pending page once reloaded on every load: it subscribed with the
    transcript seq, so earlier stream events replayed as a fresh 'chat'."""
    from print_handy.webui import api_v1, chat
    from print_handy.webui.page_poll import swap_poll_script

    def design_poll():
        return swap_poll_script(1, "/chat/state?view=design", "/chat?view=design", ["thread"])

    api_v1.reset_for_tests()
    for _ in range(5):
        api_v1.publish("chat")
    for script in (design_poll(), chat.poll_script(1)):
        body = api_v1.frames(since=_subscribed_since(script))
        assert "event: chat" not in body and "event: resync" not in body
    api_v1.publish("chat")
    later = api_v1.frames(since=_subscribed_since(design_poll()))
    assert "event: chat" not in later  # rendered after the sixth event
    assert "event: chat" in api_v1.frames(since="5")
    api_v1.reset_for_tests()


def test_a_reconnect_resumes_from_last_event_id_not_the_first_since():
    from print_handy.webui import api_v1

    api_v1.reset_for_tests()
    for _ in range(3):
        api_v1.publish("chat")
    resumed = api_v1.frames(since="0", header_since="3")
    assert "event: chat" not in resumed
    assert resumed.endswith(": heartbeat\n\n")
    api_v1.reset_for_tests()


def _two_saved_conversations(tmp_path):
    """Conversation A saved with seqs 1-2, B with 3-5, then the process ends."""
    from print_handy import settings
    from print_handy.bot.web import WebChatService

    local = tmp_path / "local.yaml"
    local.write_text(
        f"paths:\n  state_home: {tmp_path}/hermes\nwebui:\n  enabled: true\n  chat_enabled: false\n")
    data = settings.load(local=local, environ={})
    a, b = "s" + "ab" * 16, "s" + "cd" * 16
    first = WebChatService(data)
    try:
        for index in range(2):
            first._append({"kind": "operator", "content": f"a{index}"}, a)
        for index in range(3):
            first._append({"kind": "operator", "content": f"b{index}"}, b)
        assert [row["seq"] for row in first.entries(scope=a)] == [1, 2]
        assert [row["seq"] for row in first.entries(scope=b)] == [3, 4, 5]
    finally:
        first.close()
    return data, a, b


def _append_after_restart(data, a, b):
    from print_handy.bot.web import WebChatService

    second = WebChatService(data)
    try:
        second._append({"kind": "operator", "content": "after restart"}, a)
        a_rows = second.entries(scope=a)
        b_rows = second.entries(scope=b)
        new = [row for row in a_rows if row.get("content") == "after restart"][0]
        assert new["seq"] > 5
        seqs = [row["seq"] for row in a_rows + b_rows]
        assert len(seqs) == len(set(seqs))
        # The since cursor still returns only later rows, oldest first.
        assert [row["content"] for row in second.entries(since=2, scope=a)] == ["after restart"]
        assert [row["seq"] for row in a_rows] == sorted(row["seq"] for row in a_rows)
    finally:
        second.close()


def test_a_restart_never_reuses_a_seq_another_saved_conversation_holds(tmp_path):
    """Review on #2025: loading A first after a restart handed out seq 3, which B held."""
    data, a, b = _two_saved_conversations(tmp_path)
    _append_after_restart(data, a, b)


def test_a_lost_seq_mark_is_rebuilt_from_every_saved_conversation(tmp_path):
    data, a, b = _two_saved_conversations(tmp_path)
    marks = list((tmp_path / "hermes").rglob("seq.json"))
    assert marks, "the seq mark is saved beside the transcripts"
    for mark in marks:
        mark.unlink()
    _append_after_restart(data, a, b)


def test_an_event_cursor_from_before_a_restart_gets_a_resync():
    """The event counter restarts with the process; an old Last-Event-ID is ahead of it."""
    from print_handy.webui import api_v1

    api_v1.reset_for_tests()
    api_v1.publish("chat")
    api_v1.publish("chat")
    body = api_v1.frames(since=None, header_since="50")
    assert "event: resync" in body and "id: 2\n" in body
    assert "event: chat" not in body
    current = api_v1.frames(since=None, header_since="2")
    assert "event: resync" not in current and "event: chat" not in current
    api_v1.reset_for_tests()
