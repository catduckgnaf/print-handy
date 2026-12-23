"""The versioned read API (#1755), requested through the running Web UI.

Every ``/api/v1`` read goes over HTTP to ``make_server``, behind the access
token, the way a client reaches it. The shape checks name each top-level key
and its type, so a renamed or dropped key fails here. A new key does not: an
added field is not a breaking change for a reader. Values that change from
run to run (host, version, instance id, times) are checked by type only.
"""
import http.client
import json
import threading
from pathlib import Path

import pytest

from print_handy import settings
from print_handy.webui import api_v1, status
from print_handy.webui import routes
from print_handy.webui import server as webui_server

TOKEN = "test-v1-access-token-31337"
URL_PASSWORD = "test-v1-url-password-5772"
SERIAL = "00M00A000000000"
# Every credential Print Handy reads from the environment that a v1 body could
# plausibly echo: the Web UI token, the chat bot tokens and the printer keys.
ENVIRON = {
    "WEBUI_ACCESS_TOKEN": TOKEN,
    "DISCORD_BOT_TOKEN": "test-v1-discord-token-2718",
    "TELEGRAM_BOT_TOKEN": "test-v1-telegram-token-1618",
    "MATRIX_ACCESS_TOKEN": "test-v1-matrix-token-1414",
    "BAMBU_LAN_PASSWORD": "test-v1-bambu-code-1732",
    "PRUSA_LINK_API_KEY": "test-v1-prusa-key-2236",
    "LLM_API_KEY": "test-v1-llm-key-2645",
}
CREDENTIAL_WORDS = ("password", "secret", "token", "api_key", "apikey",
                    "private_key", "credential")
AUTH = {webui_server.TOKEN_HEADER: TOKEN}
OK_CHECKS = [{"label": "settings", "status": "ok", "detail": "fine"}]

NUMBER = "number"  # int or float, never bool
OPTIONAL_DICT = (dict, type(None))

V1_ROUTES = ["status", "printers", "data", "readyz", "chat/state"]

# Top-level keys and value types of each route's ``data``. Nested values keep
# their own tests (tests/test_webui_status.py, tests/test_print_stats_wrapped.py).
STATUS_SCHEMA = {
    "version": str, "host": str, "ok": bool, "instance_id": str,
    "controls_enabled": bool, "printer": dict, "bot": dict, "listener": dict,
    "printers": list, "spoolman": dict, "services": dict, "doctor": list,
    "slice_failures": list, "printer_address": dict, "components": dict,
}
PRINTERS_SCHEMA = {
    "ok": bool, "version": str, "instance_id": str, "controls_enabled": bool,
    "printers": list,
}
PRINTER_ROW_SCHEMA = {
    "id": str, "name": str, "model": str, "vendor": str, "connection": str,
    "default": bool, "controls_enabled": bool, "temperature_limits_c": dict,
}
READYZ_SCHEMA = {"ready": bool, "spoolman": dict, "slicer": dict, "printers": dict}
DATA_SCHEMA = {
    "ok": bool, "year": (int, type(None)), "years_available": list, "timezone": str,
    "total_prints": int, "completed": int, "failed": int, "canceled": int,
    "in_progress": int, "finished": int, "decided": int, "unknown_outcome": int,
    "undated_prints": int, "unattributed_prints": int, "night_prints": int,
    "risk_flagged": int, "watchdog_flagged": int, "stale_printing_records": int,
    "duration_records": int, "filament_records": int, "estimated_filament_records": int,
    "derived_filament_records": int,
    "success_rate": NUMBER, "failure_rate": NUMBER, "average_print_seconds": NUMBER,
    "total_hours": NUMBER, "total_print_duration_seconds": NUMBER,
    "total_filament_used_g": NUMBER, "total_filament_used_kg": NUMBER,
    "total_estimated_filament_g": NUMBER, "completed_filament_used_g": NUMBER,
    "derived_filament_g": NUMBER,
    "success_rate_note": str, "stale_printing_note": str, "derived_note": str,
    "totals_caveat": str, "per_color_state": str,
    "breakdowns": dict, "by_hour": dict, "by_weekday": dict, "monthly": dict,
    "monthly_outcomes": dict, "counts_by_status": dict, "outcomes": dict,
    "failures": dict, "costs": dict, "cost_backfill": dict, "enrichments": dict,
    "repeats": dict, "per_color_grams": dict, "filters": dict, "filter_options": dict,
    "maintenance": dict, "spoolman_lifetime": dict, "filament_forecast": dict,
    "longest_print": OPTIONAL_DICT, "worst_spaghetti": OPTIONAL_DICT,
    "selection": OPTIONAL_DICT,
    "printers": list, "recent_prints": list, "top_by_duration": list,
    "top_by_filament": list, "failure_causes": list, "pasta_print_numbers": list,
    "skipped_records": list, "skipped_event_lines": list,
}
CHAT_STATE_SCHEMA = {"seq": int, "pending": bool}
# The pinned shape of every v1 read. A read registered in api_v1.READS with
# no entry here fails test_every_registered_v1_read_has_a_pinned_shape.
SCHEMAS = {
    "status": STATUS_SCHEMA, "printers": PRINTERS_SCHEMA, "data": DATA_SCHEMA,
    "readyz": READYZ_SCHEMA, "chat/state": CHAT_STATE_SCHEMA,
}


def _settings(tmp_path):
    prints = tmp_path / "vault" / "Prints"
    prints.mkdir(parents=True)
    (prints / "print-0001.json").write_text(json.dumps({
        "print_number": 1, "title": "Part", "status": "completed", "printer": "Garage",
        "started_at": "2026-03-02T10:00:00Z", "print_duration_seconds": 1200,
        "filament_used_g": 40}))
    local = tmp_path / "local.yaml"
    # Credentials in configured URLs and a Bambu serial: the bodies may show
    # the endpoints, never these values.
    local.write_text(
        f"paths:\n  state_home: {tmp_path}/hermes\n  records_vault: {tmp_path}/vault\n"
        "webui:\n  enabled: true\n  port: 8765\n"
        "timelapse:\n  data_enabled: true\n"
        f"services:\n  spoolman_url: http://ph:{URL_PASSWORD}@127.0.0.1:7912\n"
        "printers:\n"
        "  - id: garage\n    model: klipper.generic\n"
        f"    moonraker_url: http://ph:{URL_PASSWORD}@192.0.2.13:7125/?token={URL_PASSWORD}\n"
        "  - id: bench\n    model: bambulab.x1c\n    lan_host: 192.0.2.60\n"
        f"    lan_serial: \"{SERIAL}\"\n")
    return settings.load(local=Path(local), environ=ENVIRON)


def _ok_probe(_url):
    return True, "HTTP 200"


@pytest.fixture()
def api(tmp_path, monkeypatch):
    """A running Web UI with the production snapshot and readiness builders.

    Only the outside world is faked: the bot heartbeat, the Spoolman probe and
    spool list, and the doctor rows (which probe configured services)."""
    monkeypatch.setattr("print_handy.core.spoolman_client.list_spools",
                        lambda **_kwargs: [])
    data = _settings(tmp_path)
    srv = webui_server.make_server(
        data, environ=ENVIRON, port=0,
        snapshot_func=lambda: status.snapshot(data, environ=ENVIRON, heartbeat=None,
                                              probe=_ok_probe, checks=OK_CHECKS),
        readiness_func=lambda: status.readiness(data, environ=ENVIRON, probe=_ok_probe))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    port = srv.server_address[1]

    def call(method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request(method, path, headers=AUTH if headers is None else headers)
            response = conn.getresponse()
            body = response.read().decode("utf-8", "replace")
            return response.status, response.getheader("Content-Type"), body, response
        finally:
            conn.close()

    try:
        yield srv, call
    finally:
        srv.shutdown()
        srv.server_close()


def _assert_shape(payload, schema, where):
    assert isinstance(payload, dict), where
    missing = sorted(set(schema) - set(payload))
    assert not missing, f"{where}: missing {missing}"
    for key, kind in schema.items():
        value = payload[key]
        if kind == NUMBER:
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        else:
            # bool is a subclass of int: only a bool entry takes true/false.
            kinds = kind if isinstance(kind, tuple) else (kind,)
            ok = isinstance(value, kind) and (
                bool in kinds or not isinstance(value, bool))
        assert ok, f"{where}.{key}: {type(value).__name__} is not {kind}"


def _get_v1(call, name):
    code, content_type, body, _response = call("GET", f"/api/v1/{name}")
    assert code == 200, (name, body)
    assert content_type == "application/json", name
    payload = json.loads(body)
    assert set(payload) == {"ok", "data"}, name
    assert payload["ok"] is True, name
    return payload["data"], body


def _keys(value):
    """Every dict key anywhere in a JSON value."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield str(key)
            yield from _keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _keys(inner)


def _assert_no_secret(body, srv, where):
    for value in [*ENVIRON.values(), URL_PASSWORD, SERIAL, srv.session_store.form_token]:
        assert value not in body, f"{where} leaks a secret"


def _assert_no_credential_keys(payload, where):
    for key in _keys(payload):
        lowered = key.lower()
        assert not any(word in lowered for word in CREDENTIAL_WORDS), f"{where}: {key}"
        assert not lowered.endswith("_env"), f"{where}: {key}"


@pytest.mark.parametrize(("value", "kind"), [
    (True, int), (False, int), (True, (int, type(None))), (True, NUMBER)])
def test_the_shape_check_refuses_a_boolean_where_a_number_belongs(value, kind):
    # bool is a subclass of int: a count that regressed to true must not pass.
    with pytest.raises(AssertionError):
        _assert_shape({"total_prints": value}, {"total_prints": kind}, "data")


def test_the_shape_check_still_takes_a_boolean_field_and_an_int_field():
    _assert_shape({"ok": True, "total_prints": 0, "year": None},
                  {"ok": bool, "total_prints": int, "year": (int, type(None))}, "data")


def test_the_index_lists_every_v1_read_and_each_one_answers(api):
    _srv, call = api
    for path in ("", "index"):
        data, _body = _get_v1(call, path)
        assert data == {"routes": V1_ROUTES}
    for name in V1_ROUTES:
        _get_v1(call, name)


def test_every_registered_v1_read_has_a_pinned_shape(api):
    """The read table is the only way to a v1 body, and each name in it is
    indexed, pinned in SCHEMAS and checked against that shape over HTTP. A
    read added without a shape, or a shape left behind by a removed read,
    fails here."""
    _srv, call = api
    assert list(api_v1.READS) == V1_ROUTES
    assert sorted(api_v1.READS) == sorted(SCHEMAS)
    index, _body = _get_v1(call, "")
    assert index == {"routes": list(api_v1.READS)}
    for name in api_v1.READS:
        data, _body = _get_v1(call, name)
        _assert_shape(data, SCHEMAS[name], name)


def test_the_route_table_reaches_v1_only_through_the_read_table_and_the_stream():
    # A v1 row declared straight in the route table would skip the read
    # table, and with it the shape check above.
    rows = {(route.method, route.pattern, route.handler, route.policy)
            for route in routes.ROUTES if "/api/v1" in route.pattern}
    assert rows == {("GET", "/api/v1/events", "_api_v1_events", routes.SESSION),
                    ("GET", "/api/v1/*", "_api_v1_get", routes.SESSION)}


def test_a_read_added_to_the_table_is_served_indexed_and_named_in_the_404(api, monkeypatch):
    _srv, call = api
    monkeypatch.setitem(api_v1.READS, "extra", lambda _handler: (200, {"n": 1}))
    index, _body = _get_v1(call, "")
    assert index == {"routes": [*V1_ROUTES, "extra"]}
    data, _body = _get_v1(call, "extra")
    assert data == {"n": 1}
    code, _content_type, body, _response = call("GET", "/api/v1/nope")
    assert code == 404
    assert json.loads(body)["reason"].endswith(
        "Try status, printers, data, readyz, chat/state or extra.")
    # A read that refuses answers with its own error body, not the envelope.
    monkeypatch.setitem(api_v1.READS, "extra",
                        lambda _handler: (400, {"ok": False, "reason": "no"}))
    code, _content_type, body, _response = call("GET", "/api/v1/extra")
    assert code == 400 and json.loads(body) == {"ok": False, "reason": "no"}


def test_each_v1_read_keeps_its_top_level_keys_and_types(api):
    _srv, call = api
    data, _ = _get_v1(call, "status")
    _assert_shape(data, STATUS_SCHEMA, "status")
    data, _ = _get_v1(call, "printers")
    _assert_shape(data, PRINTERS_SCHEMA, "printers")
    assert data["ok"] is True
    assert [row["id"] for row in data["printers"]] == ["garage", "bench"]
    for row in data["printers"]:
        _assert_shape(row, PRINTER_ROW_SCHEMA, f"printers[{row['id']}]")
    data, _ = _get_v1(call, "readyz")
    _assert_shape(data, READYZ_SCHEMA, "readyz")
    assert set(data["printers"]) == {"garage", "bench"}
    data, _ = _get_v1(call, "data")
    _assert_shape(data, DATA_SCHEMA, "data")
    assert data["ok"] is True and data["total_prints"] == 1
    data, _ = _get_v1(call, "chat/state")
    # Exact: the poll state carries numbers only, never message text.
    assert set(data) == set(CHAT_STATE_SCHEMA)
    _assert_shape(data, CHAT_STATE_SCHEMA, "chat/state")


@pytest.mark.parametrize(("name", "old_path"), [
    ("status", "/api/status"),
    ("printers", "/api/printers"),
    ("readyz", "/readyz"),
    ("data", "/api/data"),
    ("chat/state", "/chat/state"),
])
def test_a_v1_read_carries_the_same_body_as_the_existing_route(api, name, old_path):
    _srv, call = api
    code, _content_type, old_body, _response = call("GET", old_path)
    # /readyz answers 503 while a component is down; its body is the same.
    assert code in (200, 503), old_path
    data, _body = _get_v1(call, name)
    assert data == json.loads(old_body)


def test_no_v1_body_carries_a_secret_or_a_credential_key(api):
    srv, call = api
    for name in ["", *V1_ROUTES]:
        data, body = _get_v1(call, name)
        _assert_no_secret(body, srv, name)
        _assert_no_credential_keys(data, name)
    # The refusals and the event stream too.
    for method, path, headers in (
            ("GET", "/api/v1/nope", AUTH),
            ("GET", "/api/v1/status", {}),
            ("GET", "/api/v1/events", AUTH),
            ("POST", "/api/v1/status", AUTH)):
        _code, _content_type, body, _response = call(method, path, headers)
        _assert_no_secret(body, srv, f"{method} {path}")


@pytest.mark.parametrize("path", ["/api/v1/nope", "/api/v1/status/extra", "/api/v1/events/extra"])
def test_an_unknown_v1_path_is_a_json_404_naming_the_reads(api, path):
    _srv, call = api
    code, content_type, body, _response = call("GET", path)
    assert code == 404
    assert content_type == "application/json"
    payload = json.loads(body)
    assert payload["ok"] is False
    for name in V1_ROUTES:
        assert name in payload["reason"]


def test_a_bad_v1_query_is_the_error_shape_not_the_envelope(api):
    _srv, call = api
    code, content_type, body, _response = call("GET", "/api/v1/data?year=soon")
    assert code == 400
    assert content_type == "application/json"
    payload = json.loads(body)
    assert set(payload) == {"ok", "reason"} and payload["ok"] is False


@pytest.mark.parametrize("path", ["/api/v1/status", "/api/v1/chat/state", "/api/v1/events"])
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
def test_a_v1_route_refuses_every_method_but_get(api, method, path):
    _srv, call = api
    code, content_type, body, _response = call(method, path)
    assert code == 405
    assert content_type == "application/json"
    if method == "HEAD":
        assert body == ""
        return
    payload = json.loads(body)
    assert payload["ok"] is False and isinstance(payload["reason"], str)


@pytest.mark.parametrize("path", ["/api/v1/", "/api/v1/status", "/api/v1/data",
                                  "/api/v1/chat/state", "/api/v1/events"])
def test_a_v1_read_needs_the_credential(api, path):
    _srv, call = api
    code, content_type, body, _response = call("GET", path, {})
    assert code == 401
    assert content_type == "application/json"
    assert json.loads(body)["ok"] is False


def test_the_event_stream_route_answers_one_batch_and_closes(api):
    """GET /api/v1/events sends its frames and a heartbeat, then ends (the
    response has a length), so one request reads the whole batch."""
    srv, call = api
    api_v1.reset_for_tests()
    try:
        api_v1.publish("chat")
        api_v1.publish("session-token")
        code, content_type, body, response = call("GET", "/api/v1/events")
        assert code == 200
        assert content_type == "text/event-stream; charset=utf-8"
        assert response.getheader("Cache-Control") == "no-store"
        assert int(response.getheader("Content-Length")) == len(body.encode("utf-8"))
        assert "event: chat" in body and "event: update" in body
        assert "token" not in body
        assert body.endswith(": heartbeat\n\n")
        # A cursor from an older process (ahead of this counter) gets a resync.
        headers = {**AUTH, "Last-Event-ID": "1000000"}
        _code, _content_type, resync, _response = call("GET", "/api/v1/events", headers)
        assert "event: resync" in resync and "event: chat" not in resync
        assert resync.endswith(": heartbeat\n\n")
        _assert_no_secret(body + resync, srv, "events")
    finally:
        api_v1.reset_for_tests()
