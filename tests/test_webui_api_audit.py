"""#1755 / #1771: Web UI /api/* route audit contract and drift guard.

Verifies that every ``/api/*`` route declared in ``print_handy.webui.routes.ROUTES``,
every concrete ``/api/printers/*`` GET sub-route, POST control verb, and POST
spool action, plus the documented non-``/api/`` polling/JSON endpoints match the
parsed tables in ``docs/WEBUI-API-AUDIT.md`` for auth mode, handler, response
shape, error shape, and callers, without modifying any existing ``/api/*``
behavior.
"""
from __future__ import annotations

import pathlib
import re
import unittest

from print_handy.webui import controls, routes, spools

ROOT = pathlib.Path(__file__).resolve().parents[1]
AUDIT_DOC = ROOT / "docs" / "WEBUI-API-AUDIT.md"

EXPECTED_CONTROL_VERBS = (
    *controls.ACTIONS,
    "temperature",
    "target",
    *controls.POWER_ACTIONS,
    "gcode",
    "exclude",
    "nozzle",
)

EXPECTED_SPOOL_ACTIONS = (
    *spools.ACTIONS,
    "purchase/propose",
    "purchase/create",
)

EXPECTED_PRINTER_GET_SUBROUTES = (
    "/api/printers/<id>/status",
    "/api/printers/<id>/spools",
    "/api/printers/<id>/camera/snapshot",
    "/api/printers/<id>/screen/snapshot",
    "/api/printers/<id>/print/<job>",
)

# Exact route-table rows under /api/* in routes.ROUTES.
API_ROUTE_TABLE_AUDIT = (
    {
        "method": "GET",
        "pattern": "/api/status",
        "policy": routes.SESSION,
        "handler": "_api_status",
        "auth_mode": "session (open install, X-WebUI-Token header, or login cookie)",
        "response_shape": "200 application/json snapshot dict {version, host, printer, bot, listener, printers, spoolman, services, doctor, slice_failures, ok, instance_id, controls_enabled, components}; 401/429 {ok: false, reason}",
        "callers": ("ha-print-handy", "external API/curl clients", "tests/test_webui_status.py"),
    },
    {
        "method": "GET",
        "pattern": "/api/printers",
        "policy": routes.SESSION,
        "handler": "_api_printers",
        "auth_mode": "session (open install, X-WebUI-Token header, or login cookie)",
        "response_shape": "200 application/json {ok: true, version, instance_id, controls_enabled, printers: [...]}; 401/429 {ok: false, reason}",
        "callers": ("ha-print-handy", "external API clients", "tests/test_webui_ha_1400.py"),
    },
    {
        "method": "GET",
        "pattern": "/api/data",
        "policy": routes.SESSION,
        "handler": "_data_route",
        "auth_mode": "session + [timelapse] data_enabled",
        "response_shape": "200 application/json {ok: true, ...stats, selection, filters, filter_options, maintenance, spoolman_lifetime}; 400/403 {ok: false, reason}",
        "callers": ("External API clients", "tests/webui/test_data_page_redo.py", "tests/test_webui_1588.py"),
    },
    {
        "method": "GET",
        "pattern": "/api/wrapped",
        "policy": routes.SESSION,
        "handler": "_data_route",
        "auth_mode": "session + [timelapse] wrapped_enabled",
        "response_shape": "200 application/json {ok: true, ...wrapped fields} or {ok: true, sealed: true, year, opens_on, years_available}; 400/403 {ok: false, reason}",
        "callers": ("External API clients", "tests/test_print_stats_wrapped.py", "tests/test_wrapped_pasta_reel.py"),
    },
    {
        "method": "GET",
        "pattern": "/api/wrapped/video-status",
        "policy": routes.SESSION,
        "handler": "_wrapped_video_status_route",
        "auth_mode": "session + [timelapse] wrapped_enabled + revealed year",
        "response_shape": "200 application/json {ok: true, ...job status, available}; 400/403 {ok: false, reason}",
        "callers": ("Wrapped page JS poller (webui/data.py)", "tests/test_wrapped_video_jobs.py"),
    },
    {
        "method": "GET",
        "pattern": "/api/wrapped/reel-status",
        "policy": routes.SESSION,
        "handler": "_wrapped_reel_status_route",
        "auth_mode": "session + [timelapse] wrapped_enabled + revealed year",
        "response_shape": "200 application/json {ok: true, ...job status, available}; 400/403 {ok: false, reason}",
        "callers": ("Wrapped page JS poller (webui/data.py)", "tests/test_wrapped_pasta_reel.py"),
    },
    {
        "method": "GET",
        "pattern": "/api/cost",
        "policy": routes.SESSION,
        "handler": "_cost_page",
        "auth_mode": "session (open install, X-WebUI-Token header, or login cookie)",
        "response_shape": "200 text/html; charset=utf-8 rendered Print cost HTML page via _cost_page (audit finding: not JSON); 401/429 {ok: false, reason}",
        "callers": ("routes.ROUTES compatibility entry", "tests/test_webui_route_policy.py"),
    },
    {
        "method": "GET",
        "pattern": "/api/printers/*",
        "policy": routes.SESSION,
        "handler": "_printer_status_route",
        "auth_mode": "session (open install, X-WebUI-Token header, or login cookie)",
        "response_shape": "Dispatches /status and /spools (JSON), /camera/snapshot and /screen/snapshot (200 image/jpeg, error JSON {ok: false, reason}); unknown tail 404 {ok: false, reason}",
        "callers": ("ha-print-handy", "Status dashboard <img>", "Printers/Screen <img>", "tests/test_webui_status.py"),
    },
    {
        "method": "GET",
        "pattern": "/api/v1/events",
        "policy": routes.SESSION,
        "handler": "_api_v1_events",
        "auth_mode": "session (open install, X-WebUI-Token header, or login cookie)",
        "response_shape": "200 text/event-stream; frames are id, event and data {topic, seq} only, plus a heartbeat comment; since or Last-Event-ID behind the buffer sends event resync",
        "callers": ("webui/chat.py poll", "tests/webui/test_1771_remaining.py"),
    },
    {
        "method": "GET",
        "pattern": "/api/v1/*",
        "policy": routes.SESSION,
        "handler": "_api_v1_get",
        "auth_mode": "session (open install, X-WebUI-Token header, or login cookie)",
        "response_shape": "200 application/json {ok: true, data: <same body the page function returns>}; unknown tail 404 {ok: false, reason}",
        "callers": ("tests/webui/test_1771_remaining.py",),
    },
    {
        "method": "POST",
        "pattern": "/api/upload",
        "policy": routes.HEADER,
        "handler": "_api_upload_post",
        "auth_mode": "header (open install or X-WebUI-Token header; login cookie rejected)",
        "response_shape": "200 application/json {ok: true, filename}; 400/411/413/415/503/507 {ok: false, reason}",
        "callers": ("ha-print-handy", "external API/curl clients", "tests/test_webui_ha_1548.py"),
    },
    {
        "method": "POST",
        "pattern": "/api/printers/*",
        "policy": routes.HEADER,
        "handler": "_printer_post_route",
        "auth_mode": "header (open install or X-WebUI-Token header; login cookie rejected) + [webui] controls_enabled",
        "response_shape": "Dispatches printer control verbs and /spools/<action> JSON handlers: 200 {ok: true, id, ...}; 400/403/404/409/413/415/501/502/504 {ok: false, reason}",
        "callers": ("ha-print-handy", "external API/curl clients", "tests/test_webui_controls.py", "tests/test_webui_spools.py"),
    },
)

# All 16 logical /api/* rows in docs/WEBUI-API-AUDIT.md keyed by (Method, Route).
API_ENDPOINT_AUDIT = (
    {
        "method": "GET",
        "route": "/api/status",
        "policy": routes.SESSION,
        "handler": "_api_status",
        "auth_tokens": ("Open", "X-WebUI-Token", "login session cookie", "always JSON"),
        "response_tokens": ("200 application/json", "slice_failures", "ok: bool", "components"),
        "error_tokens": ("401", "429", '"ok": false', '"reason"'),
        "callers": ("ha-print-handy", "tests/test_webui_status.py", "tests/test_webui_ha_1400.py", "tests/test_webui_webserver.py"),
    },
    {
        "method": "GET",
        "route": "/api/printers",
        "policy": routes.SESSION,
        "handler": "_api_printers",
        "auth_tokens": ("Open", "X-WebUI-Token", "login session cookie"),
        "response_tokens": ("200 application/json", '"ok": true', "instance_id", "temperature_limits_c"),
        "error_tokens": ("401", "429", "policy middleware"),
        "callers": ("ha-print-handy", "external API clients", "tests/test_webui_ha_1400.py"),
    },
    {
        "method": "GET",
        "route": "/api/data",
        "policy": routes.SESSION,
        "handler": "_data_route",
        "auth_tokens": ("X-WebUI-Token", "login session cookie", "data_enabled"),
        "response_tokens": ("200 application/json", '"ok": true', "selection", "spoolman_lifetime"),
        "error_tokens": ("400", "403", "data_enabled"),
        "callers": ("External API clients", "tests/webui/test_data_page_redo.py", "tests/test_webui_1588.py"),
    },
    {
        "method": "GET",
        "route": "/api/wrapped",
        "policy": routes.SESSION,
        "handler": "_data_route",
        "auth_tokens": ("X-WebUI-Token", "login session cookie", "wrapped_enabled"),
        "response_tokens": ("200 application/json", "share_exports", "sealed: true", "reel_job"),
        "error_tokens": ("400", "403", "wrapped_enabled"),
        "callers": ("External API clients", "tests/test_print_stats_wrapped.py", "tests/test_wrapped_pasta_reel.py"),
    },
    {
        "method": "GET",
        "route": "/api/wrapped/video-status",
        "policy": routes.SESSION,
        "handler": "_wrapped_video_status_route",
        "auth_tokens": ("X-WebUI-Token", "wrapped_enabled", "revealed year"),
        "response_tokens": ("200 application/json", '"ok": true', "video job status", '"available": bool'),
        "error_tokens": ("400", "403", "sealed"),
        "callers": ("webui/data.py::_video_progress", "tests/test_wrapped_video_jobs.py"),
    },
    {
        "method": "GET",
        "route": "/api/wrapped/reel-status",
        "policy": routes.SESSION,
        "handler": "_wrapped_reel_status_route",
        "auth_tokens": ("X-WebUI-Token", "wrapped_enabled", "revealed year"),
        "response_tokens": ("200 application/json", '"ok": true', "reel job status", '"available": bool'),
        "error_tokens": ("400", "403", "sealed"),
        "callers": ("webui/data.py::_video_progress", "tests/test_wrapped_pasta_reel.py"),
    },
    {
        "method": "GET",
        "route": "/api/cost",
        "policy": routes.SESSION,
        "handler": "_cost_page",
        "auth_tokens": ("Open", "X-WebUI-Token", "login session cookie"),
        "response_tokens": ("Audit finding", "200 text/html", "not JSON"),
        "error_tokens": ("401", "429"),
        "callers": ("routes.ROUTES", "tests/test_webui_route_policy.py"),
    },
    {
        "method": "GET",
        "route": "/api/printers/<id>/status",
        "policy": routes.SESSION,
        "handler": "_printer_status_route",
        "auth_tokens": ("Open", "X-WebUI-Token", "login session cookie"),
        "response_tokens": ("200 application/json", '"ok": true', "temperature_limits_c", "unavailable", "hardware"),
        "error_tokens": ("404", '"ok": false', "no printer with id"),
        "callers": ("ha-print-handy", "tests/test_webui_status.py", "tests/test_webui_ha_1400.py", "tests/test_webui_ha_1548.py"),
    },
    {
        "method": "GET",
        "route": "/api/printers/<id>/spools",
        "policy": routes.SESSION,
        "handler": "_printer_status_route",
        "auth_tokens": ("Open", "X-WebUI-Token", "login session cookie"),
        "response_tokens": ("200 application/json", '"ok": true', "slots", "shelf", "conflicts"),
        "error_tokens": ("404", "503", "502"),
        "callers": ("ha-print-handy", "external API clients", "tests/test_webui_spools.py"),
    },
    {
        "method": "GET",
        "route": "/api/printers/<id>/camera/snapshot",
        "policy": routes.SESSION,
        "handler": "_printer_status_route",
        "auth_tokens": ("Open", "X-WebUI-Token", "login session cookie"),
        "response_tokens": ("200 image/jpeg", "Cache-Control: no-store"),
        "error_tokens": ("400", "404", "502", '"ok": false'),
        "callers": ("webui/dashboard.py", "ha-print-handy", "tests/test_webui_camera.py"),
    },
    {
        "method": "GET",
        "route": "/api/printers/<id>/screen/snapshot",
        "policy": routes.SESSION,
        "handler": "_printer_status_route",
        "auth_tokens": ("Open", "X-WebUI-Token", "login session cookie"),
        "response_tokens": ("200 image/jpeg", "Cache-Control: no-store"),
        "error_tokens": ("404", "502", '"ok": false'),
        "callers": ("webui/printers_page.py", "webui/screen.py", "docs/ZMOD.md", "tests/test_webui_1720.py", "tests/test_webui_screen.py"),
    },
    {
        "method": "GET",
        "route": "/api/printers/<id>/print/<job>",
        "policy": routes.SESSION,
        "handler": "_printer_status_route",
        "auth_tokens": ("Open", "X-WebUI-Token", "login session cookie"),
        "response_tokens": ("200 application/json", '"state"', '"uncertain"'),
        "error_tokens": ("404", '"ok": false'),
        "callers": ("ha-print-handy", "tests/test_webui_api_print.py"),
    },
    {
        "method": "GET",
        "route": "/api/v1/events",
        "policy": routes.SESSION,
        "handler": "_api_v1_events",
        "auth_tokens": ("Open", "X-WebUI-Token", "login session cookie"),
        "response_tokens": ("200 text/event-stream", "heartbeat", "topic", "seq"),
        "error_tokens": ("401", "429"),
        "callers": ("webui/chat.py", "tests/webui/test_1771_remaining.py"),
    },
    {
        "method": "GET",
        "route": "/api/v1/<name>",
        "policy": routes.SESSION,
        "handler": "_api_v1_get",
        "auth_tokens": ("Open", "X-WebUI-Token", "login session cookie"),
        "response_tokens": ("200 application/json", '"ok": true', '"data"'),
        "error_tokens": ("404", '"ok": false'),
        "callers": ("tests/webui/test_1771_remaining.py",),
    },
    {
        "method": "POST",
        "route": "/api/upload",
        "policy": routes.HEADER,
        "handler": "_api_upload_post",
        "auth_tokens": ("X-WebUI-Token", "login session cookie never authorizes"),
        "response_tokens": ("200 application/json", '"ok": true', '"filename"'),
        "error_tokens": ("400", "411", "413", "415", "503", "507", "Retry-After: 30"),
        "callers": ("ha-print-handy", "tests/test_webui_ha_1548.py"),
    },
    {
        "method": "POST",
        "route": "/api/printers/<id>/<verb>",
        "policy": routes.HEADER,
        "handler": "_printer_post_route",
        "auth_tokens": ("X-WebUI-Token", "session cookie never authorizes", "controls_enabled = true"),
        "response_tokens": ("200 application/json", '"ok": true', '"detail": str'),
        "error_tokens": ("400", "403", "404", "409", "413", "415", "501", "502", "504"),
        "callers": ("ha-print-handy", "tests/test_webui_controls.py", "tests/test_webui_ha_1548.py"),
    },
    {
        "method": "POST",
        "route": "/api/printers/<id>/spools/<action>",
        "policy": routes.HEADER,
        "handler": "_printer_post_route",
        "auth_tokens": ("X-WebUI-Token", "session cookie never authorizes", "controls_enabled = true"),
        "response_tokens": ("200 application/json", '"ok": true', '"action": str', '"detail": str'),
        "error_tokens": ("400", "403", "404", "409", "413", "415", "502", "purchase/create"),
        "callers": ("ha-print-handy", "tests/test_webui_spools.py"),
    },
    {
        "method": "POST",
        "route": "/api/printers/<id>/print",
        "policy": routes.HEADER,
        "handler": "_printer_post_route",
        "auth_tokens": ("X-WebUI-Token", "session cookie never authorizes", "controls_enabled = true"),
        "response_tokens": ("202 application/json", '"ok": true', '"job": str'),
        "error_tokens": ("400", "403", "404", "409", "413", "415"),
        "callers": ("ha-print-handy", "tests/test_webui_api_print.py"),
    },
)

NON_API_POLL_AND_JSON_ROUTES = (
    {
        "method": "GET",
        "pattern": "/healthz",
        "doc_route": "/healthz",
        "policy": routes.PUBLIC,
        "handler": "_healthz",
        "payload_tokens": ("200", "503", "HEARTBEAT_KEYS"),
        "callers": ("Container healthcheck", "tests"),
    },
    {
        "method": "GET",
        "pattern": "/readyz",
        "doc_route": "/readyz",
        "policy": routes.SESSION,
        "handler": "_readyz",
        "payload_tokens": ("200", "503", "spoolman", "slicer", "ready: bool"),
        "callers": ("Readiness probes", "tests/test_webui_status.py", "tests/test_webui_webserver.py"),
    },
    {
        "method": "GET",
        "pattern": "/chat/state",
        "doc_route": "/chat/state",
        "policy": routes.SESSION,
        "handler": "_chat_state",
        "payload_tokens": ("200", '"seq": int', '"pending": bool'),
        "callers": ("webui/chat.py::poll_script", "tests/test_webui_chat.py", "tests/test_webui_design_conversation.py"),
    },
    {
        "method": "GET",
        "pattern": "/workflow/state",
        "doc_route": "/workflow/state",
        "policy": routes.SESSION,
        "handler": "_workflow_state",
        "payload_tokens": ("200", '"seq": int', '"pending": bool'),
        "callers": ("webui/workflow.py", "tests/test_webui_workflow.py"),
    },
    {
        "method": "GET",
        "pattern": "/settings-report/*",
        "doc_route": "/settings-report/<job>",
        "policy": routes.SESSION,
        "handler": "_settings_report_route",
        "payload_tokens": ("200", "404", "conversion decisions"),
        "callers": ("Sliced files page", "tests"),
    },
    {
        "method": "POST",
        "pattern": "/config/save",
        "doc_route": "/config/save",
        "policy": routes.SESSION_CSRF,
        "handler": "_settings_save",
        "payload_tokens": ("200", "400", "409", '"ok": true', '"errors"', '"confirm"'),
        "callers": ("webui/pages.py", "webui/printer_settings.py", "webui/walkthrough.py", "tests"),
    },
    {
        "method": "POST",
        "pattern": "/config/field",
        "doc_route": "/config/field",
        "policy": routes.SESSION_CSRF,
        "handler": "_config_field_save",
        "payload_tokens": ("200", "400", "404", "409", '"ok": true', '"error"'),
        "callers": ("Older clients", "tests"),
    },
    {
        "method": "POST",
        "pattern": "/dashboard/estop/*",
        "doc_route": "/dashboard/estop/<id>",
        "policy": routes.SESSION_CSRF,
        "handler": "_dashboard_estop_post",
        "payload_tokens": ("emergency stop", "printer_control_func"),
        "callers": ("webui/dashboard.py", "tests"),
    },
    {
        "method": "POST",
        "pattern": "/printers/*/screen/touch",
        "doc_route": "/printers/<id>/screen/touch",
        "policy": routes.SESSION_CSRF,
        "handler": "_screen_touch_post",
        "payload_tokens": ("screen.touch", '"ok": true/false'),
        "callers": ("webui/printers_page.py", "webui/screen.py", "tests"),
    },
    {
        "method": "POST",
        "pattern": "/printers/*/screen/pair",
        "doc_route": "/printers/<id>/screen/pair",
        "policy": routes.SESSION_CSRF,
        "handler": "_screen_pair_post",
        "payload_tokens": ("screen.pair", "6-digit pairing"),
        "callers": ("webui/screen.py", "tests/test_webui_1720.py"),
    },
)


def _split_markdown_row(line: str) -> list[str]:
    """Split a Markdown pipe-table row on unescaped ``|`` characters."""
    cells: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line.strip():
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == "|":
            cells.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if escaped:
        buf.append("\\")
    cells.append("".join(buf).strip())
    if cells and cells[0] == "":
        cells = cells[1:]
    if cells and cells[-1] == "":
        cells = cells[:-1]
    return cells


def _strip_code(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        return text[1:-1]
    return text


def _parse_markdown_tables(doc_text: str) -> list[tuple[list[str], list[dict[str, str]]]]:
    """Parse every Markdown pipe table in ``doc_text`` into ``(headers, rows)``."""
    tables: list[tuple[list[str], list[dict[str, str]]]] = []
    lines = doc_text.splitlines()
    i = 0
    while i < len(lines) - 1:
        line = lines[i].strip()
        sep = lines[i + 1].strip()
        if line.startswith("|") and sep.startswith("|") and re.fullmatch(r"[\|\s:-]+", sep):
            headers = _split_markdown_row(line)
            rows: list[dict[str, str]] = []
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                vals = _split_markdown_row(lines[i])
                rows.append(dict(zip(headers, vals, strict=True)))
                i += 1
            tables.append((headers, rows))
            continue
        i += 1
    return tables


class WebUIAPIAuditTests(unittest.TestCase):
    def test_audit_matches_routes_table_api_entries_exactly(self):
        declared_api = [
            (r.method, r.pattern, r.policy, r.handler)
            for r in routes.ROUTES
            if r.pattern.startswith("/api/")
        ]
        audited = [
            (row["method"], row["pattern"], row["policy"], row["handler"])
            for row in API_ROUTE_TABLE_AUDIT
        ]
        self.assertEqual(declared_api, audited)
        for row in API_ROUTE_TABLE_AUDIT:
            with self.subTest(route=(row["method"], row["pattern"])):
                self.assertTrue(row["auth_mode"].strip())
                self.assertTrue(row["response_shape"].strip())
                self.assertTrue(row["callers"])

    def test_audit_doc_table_rows_match_audit_metadata(self):
        doc = AUDIT_DOC.read_text(encoding="utf-8")
        tables = _parse_markdown_tables(doc)
        self.assertGreaterEqual(len(tables), 2)

        api_rows = {
            (_strip_code(r["Method"]), _strip_code(r["Route"])): r
            for headers, rows in tables
            if "Auth behavior" in headers
            for r in rows
        }
        expected_api_keys = {(e["method"], e["route"]) for e in API_ENDPOINT_AUDIT}
        self.assertEqual(set(api_rows), expected_api_keys)

        for entry in API_ENDPOINT_AUDIT:
            key = (entry["method"], entry["route"])
            row = api_rows[key]
            with self.subTest(api_route=key):
                self.assertEqual(_strip_code(row["Policy"]), entry["policy"])
                self.assertIn(entry["handler"], row["Handler"])
                for token in entry["auth_tokens"]:
                    self.assertIn(token, row["Auth behavior"])
                for token in entry["response_tokens"]:
                    self.assertIn(token, row["Success response shape"])
                for token in entry["error_tokens"]:
                    self.assertIn(token, row["Error responses"])
                for caller in entry["callers"]:
                    self.assertIn(caller, row["Callers"])

        non_api_rows = {
            (_strip_code(r["Method"]), _strip_code(r["Route"])): r
            for headers, rows in tables
            if "Purpose and payload shape" in headers
            for r in rows
        }
        declared_routes = {(r.method, r.pattern, r.policy) for r in routes.ROUTES}
        for entry in NON_API_POLL_AND_JSON_ROUTES:
            key = (entry["method"], entry["doc_route"])
            with self.subTest(poller=key):
                self.assertIn((entry["method"], entry["pattern"], entry["policy"]), declared_routes)
                self.assertIn(key, non_api_rows)
                row = non_api_rows[key]
                self.assertEqual(_strip_code(row["Policy"]), entry["policy"])
                self.assertIn(entry["handler"], row["Handler"])
                for token in entry["payload_tokens"]:
                    self.assertIn(token, row["Purpose and payload shape"])
                for caller in entry["callers"]:
                    self.assertIn(caller, row["Callers"])

        for subroute in EXPECTED_PRINTER_GET_SUBROUTES:
            with self.subTest(subroute=subroute):
                self.assertIn((("GET", subroute)), api_rows)
        for verb in EXPECTED_CONTROL_VERBS:
            with self.subTest(control_verb=verb):
                self.assertIn(f"- `{verb}`", doc)
        for action in EXPECTED_SPOOL_ACTIONS:
            with self.subTest(spool_action=action):
                self.assertIn(f"- `{action}`", doc)

    def test_existing_api_routes_keep_policies_and_resolve_unchanged(self):
        sample_requests = [
            ("GET", "/api/status", routes.SESSION, "_api_status"),
            ("GET", "/api/printers", routes.SESSION, "_api_printers"),
            ("GET", "/api/data", routes.SESSION, "_data_route"),
            ("GET", "/api/wrapped", routes.SESSION, "_data_route"),
            ("GET", "/api/wrapped/video-status", routes.SESSION, "_wrapped_video_status_route"),
            ("GET", "/api/wrapped/reel-status", routes.SESSION, "_wrapped_reel_status_route"),
            ("GET", "/api/cost", routes.SESSION, "_cost_page"),
            ("GET", "/api/printers/p1/status", routes.SESSION, "_printer_status_route"),
            ("GET", "/api/printers/p1/spools", routes.SESSION, "_printer_status_route"),
            ("GET", "/api/printers/p1/camera/snapshot", routes.SESSION, "_printer_status_route"),
            ("GET", "/api/printers/p1/screen/snapshot", routes.SESSION, "_printer_status_route"),
            ("POST", "/api/upload", routes.HEADER, "_api_upload_post"),
            ("POST", "/api/printers/p1/pause", routes.HEADER, "_printer_post_route"),
            ("POST", "/api/printers/p1/spools/assign", routes.HEADER, "_printer_post_route"),
            ("POST", "/api/printers/p1/print", routes.HEADER, "_printer_post_route"),
            ("GET", "/api/printers/p1/print/abc", routes.SESSION, "_printer_status_route"),
        ]
        for method, path, policy, handler in sample_requests:
            with self.subTest(request=(method, path)):
                matched, _capture = routes.resolve(method, path)
                self.assertIsNotNone(matched)
                self.assertEqual(matched.policy, policy)
                self.assertEqual(matched.handler, handler)


if __name__ == "__main__":
    unittest.main()
