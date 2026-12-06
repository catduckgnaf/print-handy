"""#1755 / #1771: Web UI /api/* route audit contract and drift guard.

Verifies that every ``/api/*`` route declared in ``print_handy.webui.routes.ROUTES``,
every concrete ``/api/printers/*`` GET sub-route, POST control verb, and POST
spool action, plus the documented non-``/api/`` polling/JSON endpoints are
recorded in ``API_ROUTE_AUDIT`` and ``docs/WEBUI-API-AUDIT.md`` with their
declared auth mode, response shape, and callers, without modifying any
existing ``/api/*`` behavior.
"""
from __future__ import annotations

import pathlib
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
        "callers": ("external API clients", "tests/webui/test_data_page_redo.py", "tests/test_webui_1588.py"),
    },
    {
        "method": "GET",
        "pattern": "/api/wrapped",
        "policy": routes.SESSION,
        "handler": "_data_route",
        "auth_mode": "session + [timelapse] wrapped_enabled",
        "response_shape": "200 application/json {ok: true, ...wrapped fields} or {ok: true, sealed: true, year, opens_on, years_available}; 400/403 {ok: false, reason}",
        "callers": ("external API clients", "tests/test_print_stats_wrapped.py", "tests/test_wrapped_pasta_reel.py"),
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

NON_API_POLL_AND_JSON_ROUTES = (
    ("GET", "/healthz", routes.PUBLIC),
    ("GET", "/readyz", routes.SESSION),
    ("GET", "/chat/state", routes.SESSION),
    ("GET", "/workflow/state", routes.SESSION),
    ("POST", "/config/field", routes.SESSION_CSRF),
    ("POST", "/dashboard/estop/*", routes.SESSION_CSRF),
    ("POST", "/printers/*/screen/touch", routes.SESSION_CSRF),
    ("POST", "/printers/*/screen/pair", routes.SESSION_CSRF),
)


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

    def test_audit_doc_names_every_api_route_verb_spool_action_and_poller(self):
        doc = AUDIT_DOC.read_text(encoding="utf-8")
        for row in API_ROUTE_TABLE_AUDIT:
            with self.subTest(route=(row["method"], row["pattern"])):
                self.assertIn(f"`{row['method']}`", doc)
                self.assertIn(f"`{row['policy']}`", doc)
                self.assertIn(row["handler"], doc)
                if "*" not in row["pattern"]:
                    self.assertIn(row["pattern"], doc)
        for subroute in EXPECTED_PRINTER_GET_SUBROUTES:
            with self.subTest(subroute=subroute):
                self.assertIn(subroute, doc)
        for verb in EXPECTED_CONTROL_VERBS:
            with self.subTest(control_verb=verb):
                self.assertIn(f"`{verb}`", doc)
        for action in EXPECTED_SPOOL_ACTIONS:
            with self.subTest(spool_action=action):
                self.assertIn(f"`{action}`", doc)
        declared_routes = {(r.method, r.pattern, r.policy) for r in routes.ROUTES}
        for method, pattern, policy in NON_API_POLL_AND_JSON_ROUTES:
            doc_path = pattern.replace("*", "<id>")
            with self.subTest(poller=doc_path):
                self.assertIn((method, pattern, policy), declared_routes)
                self.assertIn(doc_path, doc)
                self.assertIn(f"`{policy}`", doc)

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
        ]
        for method, path, policy, handler in sample_requests:
            with self.subTest(request=(method, path)):
                matched, _capture = routes.resolve(method, path)
                self.assertIsNotNone(matched)
                self.assertEqual(matched.policy, policy)
                self.assertEqual(matched.handler, handler)


if __name__ == "__main__":
    unittest.main()
