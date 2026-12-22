"""Versioned read API and the process-local event stream (#1755).

``GET /api/v1/<name>`` returns ``{"ok": true, "data": <same body>}``
from the functions the pages already call. JPEG snapshots and the HTML
cost page are not wrapped. There is no v1 write route.

``GET /api/v1/events`` is Server-Sent Events. A frame is a topic and a
seq, never a secret and never a message body. The client refetches a
read route when a frame arrives. A ``since`` or ``Last-Event-ID``
behind the buffer, or ahead of this process's counter (the server
restarted, and the counter with it), gets one ``resync`` frame. Every response includes
a heartbeat comment so a reconnecting client is not left in silence.
"""
from __future__ import annotations

import json
import threading
from urllib.parse import parse_qs, urlparse

_lock = threading.Lock()
_seq = 0
_events: list[tuple[int, str]] = []
KEEP = 200


def publish(topic: str) -> int:
    """Record one topic. The payload later sent is only this topic and its seq."""
    global _seq
    name = str(topic or "update")
    if any(mark in name for mark in ("token", "password", "secret", "key")):
        name = "update"
    with _lock:
        _seq += 1
        current = _seq
        _events.append((current, name))
        del _events[:-KEEP]
        return current


def current_seq() -> int:
    """The newest event seq. A page passes it as ``since`` so only later events count."""
    with _lock:
        return _seq


def reset_for_tests() -> None:
    global _seq
    with _lock:
        _seq = 0
        _events.clear()


def _since(header, query):
    """The event cursor. ``Last-Event-ID`` wins: a browser sends it on each
    reconnect, newer than the ``since`` the page was first rendered with,
    so frames already delivered are not sent again."""
    raw = header if header not in (None, "") else query
    if raw in (None, ""):
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def frames(*, since, header_since=None) -> str:
    """SSE text for one response: missed events, or a resync, then a heartbeat."""
    cursor = _since(header_since, since)
    with _lock:
        current = _seq
        events = list(_events)
    lines = []
    if cursor is not None and cursor > current:
        # A cursor ahead of this process: the counter restarted with the
        # server, so the client's Last-Event-ID is from the old process.
        # A resync moves it to the current seq instead of hiding every new
        # event until the new counter passes the old one.
        lines.append(_frame(current, "resync"))
    elif cursor is not None and events and cursor < events[0][0] - 1:
        lines.append(_frame(current, "resync"))
    else:
        for seq, topic in events:
            if cursor is None or seq > cursor:
                lines.append(_frame(seq, topic))
    lines.append(": heartbeat\n\n")
    return "".join(lines)


def _frame(seq: int, topic: str) -> str:
    data = json.dumps({"seq": seq, "topic": topic}, sort_keys=True)
    return f"id: {seq}\nevent: {topic}\ndata: {data}\n\n"


def _query(handler, name):
    return (parse_qs(urlparse(handler.path).query).get(name) or [None])[0]


def events_route(handler):
    """GET /api/v1/events. Session auth is the route policy, already checked."""
    body = frames(since=_query(handler, "since"),
                  header_since=handler.headers.get("Last-Event-ID"))
    handler._send(200, body, "text/event-stream; charset=utf-8",
                  headers=[("Cache-Control", "no-store"), ("X-Accel-Buffering", "no")])


def _envelope(body):
    return {"ok": True, "data": body}


def _read_status(handler):
    return 200, handler.server.api_snapshot_func()


def _read_printers(handler):
    return 200, handler.server.roster_func()


def _read_readyz(handler):
    return 200, handler.server.readiness_func() or {}


def _read_data(handler):
    from . import data as data_module
    from .data_handlers import selection_params

    year, error = handler._year_param()
    if error:
        return error[0], error[1]
    user, printer = selection_params(handler)
    return data_module.data_view(handler.server.settings_data, year=year,
                                 user=user, printer=printer)


def _read_chat_state(handler):
    from . import chat as chat_module

    service = None
    if handler._web_chat_enabled():
        service = handler._chat_view(issue=False)
    return 200, chat_module.chat_state(service)


# Every v1 read, in index order: the name after /api/v1/ and the function
# that returns (status, body). A 200 body is wrapped in the envelope; any
# other status is sent as the error body it is. The index and the 404 text
# are built from this table, and tests/webui/test_api_v1.py requires a
# pinned shape for each name in it, so a read added here without one fails.
READS = {
    "status": _read_status,
    "printers": _read_printers,
    "data": _read_data,
    "readyz": _read_readyz,
    "chat/state": _read_chat_state,
}


def api_v1_get(handler, rest):
    """GET /api/v1/* other than the event stream."""
    tail = (rest or "").strip("/")
    if tail in ("", "index"):
        handler._json(200, _envelope({"routes": list(READS)}))
        return
    read = READS.get(tail)
    if read is None:
        names = list(READS)
        handler._json(404, {"ok": False,
                            "reason": "no /api/v1 read for that path. "
                                      f"Try {', '.join(names[:-1])} or {names[-1]}."})
        return
    code, payload = read(handler)
    handler._json(code, _envelope(payload) if code == 200 else payload)
