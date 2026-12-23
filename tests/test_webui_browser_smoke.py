"""Real-browser Web UI smoke set (deep-dive item 10, P2) -- harness only.

GATE: every test in this file is skipped unless BOTH hold:

* the environment variable ``PRINT_HANDY_BROWSER_SMOKE=1`` is set, and
* a browser driver is importable (``playwright`` -- the sync API).

This mirrors how the repo gates its real-slicer tests
(``tests/slicer/test_orca_real.py``: ``PRINT_HANDY_REAL_SLICER=1`` plus
the real binary). The normal offline suite therefore collects this
file and skips every test with the reason below; nothing here imports
playwright at module level, and no browser is ever launched outside
the gate.

What the browser CI job provides:

* a dedicated blocking job (separate from the offline legs) with
  ``PRINT_HANDY_BROWSER_SMOKE=1`` in its environment;
* ``playwright`` installed (``pip install playwright``) and a headless
  Chromium for it (``playwright install --with-deps chromium``);
* the repo importable in that job (``pip install ".[test]"`` is
  enough -- the server under test is the in-process Web UI on an
  ephemeral loopback port, the same seam ``tests/test_webui_login.py``
  uses; no printer, slicer, network or real camera is involved: the
  camera source is the server's injected fake snapshot function).

Inside the gate the smoke set walks the real served pages in a real
browser: the login page renders, logging in lands on the status page,
the first-run walkthrough renders and advances one step, actual settings
search filters using JavaScript and a control POST without authorization is refused;
the camera snapshot route loads, and every page is asserted free of
uncaught JavaScript errors (``pageerror``) with its expected markers
present. A page that returns 200 with broken JavaScript is exactly
the failure this set exists to catch -- the in-process Web UI tests
cannot see it.
"""
import json
import os
import re
import sys
import threading
import unittest
import zlib
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

GATE_ENV = "PRINT_HANDY_BROWSER_SMOKE"
GATE_REASON = ("set PRINT_HANDY_BROWSER_SMOKE=1 and install playwright plus a headless "
               "Chromium (playwright install chromium) to run the real-browser Web UI "
               "smoke set; see this file's docstring for the CI browser job requirements")


def _playwright_importable():
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return True


BROWSER_SMOKE = os.environ.get(GATE_ENV) == "1" and _playwright_importable()

# A 1x1 white JPEG-shaped payload is unnecessary: the fake snapshot seam
# takes any bytes; the browser only needs the page and its <img> wiring.
FAKE_SNAPSHOT = {
    # Match the real snapshot contract. A tiny dict missing bot/listener
    # reaches a Web UI 500 rather than exercising the actual page.
    "version": "0.browser", "host": "browser-fixture", "ok": True,
    "printer": {"name": "Flashforge AD5X", "model": "flashforge.ad5x",
                "vendor": "flashforge", "connection": "moonraker"},
    "bot": {"platform": "discord", "mode": "standalone",
            "ok": True, "reason": "connected",
            "heartbeat": {"connected": True}},
    "listener": {"required": True, "ok": True, "reason": "alive"},
    "spoolman": {"bundled": True, "url": "http://127.0.0.1:8000", "ok": True,
                 "detail": "HTTP 200"},
    "services": {"spoolman_url": "http://127.0.0.1:8000"},
    "doctor": [{"label": "settings", "status": "ok", "detail": "fine"}],
}
TOKEN = "smoke-token-value"
JPEG_BYTES = (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
              b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\x09\x09\x08\x0a\x0c\x14\x0d\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a\x1f\x1e\x1d\x1a\x1c\x1c $.,\"wxyz\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xc4\x00\x1f\x00\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0a\x0b\xff\xc4\x00\xb5\x10\x00\x02\x01\x03\x03\x02\x04\x03\x05\x05\x04\x04\x00\x00\x01\x7d\x01\x02\x03\x00\x04\x11\x05\x12\x21\x31\x41\x06\x13\x51\x61\x07\x61\x71\x14\x22\x32\x81\x91\xa1\x08\x23\x42\xb1\xc1\x15\x52\xd1\xf0\x24\x33\x62\x72\x82\x09\x0a\x16\x17\x18\x19\x1a\x25\x26\x27\x28\x29\x2a\x34\x35\x36\x37\x38\x39\x3a\x43\x44\x45\x46\x47\x48\x49\x4a\x53\x54\x55\x56\x57\x58\x59\x5a\x63\x64\x65\x66\x67\x68\x69\x6a\x73\x74\x75\x76\x77\x78\x79\x7a\x83\x84\x85\x86\x87\x88\x89\x8a\x92\x93\x94\x95\x96\x97\x98\x99\x9a\xa2\xa3\xa4\xa5\xa6\xa7\xa8\xa9\xaa\xb2\xb3\xb4\xb5\xb6\xb7\xb8\xb9\xba\xc2\xc3\xc4\xc5\xc6\xc7\xc8\xc9\xca\xd2\xd3\xd4\xd5\xd6\xd7\xd8\xd9\xda\xe1\xe2\xe3\xe4\xe5\xe6\xe7\xe8\xe9\xea\xf1\xf2\xf3\xf4\xf5\xf6\xf7\xf8\xf9\xfa\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\xfb\xd2\x8a\x28\x03\xff\xd9")


# Window properties a bare identifier silently falls through to when the local
# it meant is out of scope: window.name is "" and no error is raised. No Web UI
# script means any of them, so every read or write is reported with the page
# and the calling script position. window.top cannot be redefined.
AMBIENT_GLOBALS = ("name", "status", "event", "length", "parent", "self", "closed",
                   "origin", "opener", "frames", "external", "screen")
AMBIENT_GLOBALS_PROBE = r"""(() => {
  const report = (prop, how) => {
    const caller = (new Error().stack || '').split('\n')[3] || '';
    window.__phAmbientGlobal(prop, how, caller.trim());
  };
  for (const prop of %s) {
    const own = Object.getOwnPropertyDescriptor(window, prop);
    if (!own || !own.configurable || !own.get) continue;
    Object.defineProperty(window, prop, {configurable: true, enumerable: own.enumerable,
      get() { report(prop, 'read'); return own.get.call(window); },
      set(value) { report(prop, 'write'); if (own.set) own.set.call(window, value); }});
  }
})();""" % json.dumps(AMBIENT_GLOBALS)
# (page path, global, read or write) findings that are known and tolerated.
# An entry whose page was visited in a run without the finding firing fails
# the run, so a fixed script cannot leave its entry behind.
EXPECTED_AMBIENT_GLOBALS = set()


class BrowserCase(unittest.TestCase):
    """A fresh seeded server and a real browser page for each test."""

    # Lines a subclass appends to the settings file the server loads.
    extra_settings = ""

    @classmethod
    def setUpClass(cls):
        # Across the whole run: the paths the probe saw load and the tolerated
        # findings that fired. A run that skips a page cannot judge its entry.
        cls.ambient_pages_visited = set()
        cls.ambient_expected_fired = set()

    @classmethod
    def tearDownClass(cls):
        unused = sorted(entry for entry in EXPECTED_AMBIENT_GLOBALS
                        if entry[0] in cls.ambient_pages_visited
                        and entry not in cls.ambient_expected_fired)
        if unused:
            raise AssertionError(
                f"EXPECTED_AMBIENT_GLOBALS entries never fired on a visited page: {unused}. "
                "The script no longer does this; delete these entries.")

    def setUp(self):
        from playwright.sync_api import sync_playwright

        from print_handy import settings
        from print_handy.webui import server, walkthrough

        import tempfile

        self.tmp = Path(tempfile.mkdtemp(prefix="ph-browser-smoke-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        local = self.tmp / "local.yaml"
        local.write_text(f"paths:\n  state_home: {self.tmp}/hermes\n"
                         "webui:\n  enabled: true\n  port: 8765\n" + self.extra_settings)
        self.environ = {"PRINT_HANDY_CONFIG": str(local), "WEBUI_ACCESS_TOKEN": TOKEN}
        data = settings.load(local=local, environ=self.environ)
        from tests.fixtures.webui_seeded import SeededWebUI

        self.seed = SeededWebUI(root=self.tmp / "seed")
        self.addCleanup(self.seed.close)
        self.settings_data = self.seed.configure(data)
        # The walkthrough test explicitly re-enables it.
        walkthrough.save_state(self.settings_data, {"step": 0, "done": True})
        self.httpd = server.make_server(
            data, environ=self.environ, port=0,
            snapshot_func=lambda: FAKE_SNAPSHOT,
            camera_snapshot_func=lambda printer_id=None: (200, JPEG_BYTES, "image/jpeg"))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        self.browser = self.playwright.chromium.launch()
        self.addCleanup(self.browser.close)
        self.page = self.browser.new_page()
        self.page_errors = []
        self.console_errors = []
        self.page.on("pageerror", lambda exc: self.page_errors.append(str(exc)))
        self._expected_settings_refusal = False
        self.page.on("console", self._record_console_error)
        self.page.on("response", self._record_response_error)
        self.ambient_globals = []
        self.page.on("framenavigated", lambda frame: self.ambient_pages_visited.add(
            urlsplit(frame.url).path))
        self.page.expose_binding("__phAmbientGlobal", self._record_ambient_global)
        self.page.add_init_script(AMBIENT_GLOBALS_PROBE)

    def tearDown(self):
        self.assertEqual(self.page_errors, [],
                         "no uncaught JavaScript errors on any visited page")
        self.assertEqual(self.console_errors, [],
                         "no console errors or unexpected HTTP errors on any visited page")
        self.assertEqual(self.ambient_globals, [],
                         "a page script reached a window global by a bare name")

    # -- helpers -------------------------------------------------------

    def _is_expected_refusal(self, url):
        return self._expected_settings_refusal and url == self.base + "/config/save"

    def _record_console_error(self, message):
        if message.type == "error":
            text = message.text
            if ("status of 400" in text or "status of 409" in text) \
                    and self._is_expected_refusal(message.location.get("url")):
                return
            self.console_errors.append(text)

    def _record_ambient_global(self, source, prop, how, caller):
        path = urlsplit(source["frame"].url).path
        if (path, prop, how) in EXPECTED_AMBIENT_GLOBALS:
            self.ambient_expected_fired.add((path, prop, how))
        else:
            self.ambient_globals.append((path, prop, how, caller))

    def _record_response_error(self, response):
        expected = (self._is_expected_refusal(response.url) and response.status in (400, 409)
                    and response.request.method == "POST")
        if response.status >= 400 and not expected:
            self.console_errors.append(f"HTTP {response.status}: {response.url}")

    def login(self):
        self.page.goto(self.base + "/login")
        self.page.fill('input[name="token"]', TOKEN)
        self.page.click('button[type="submit"], input[type="submit"]')
        self.page.wait_for_load_state("load")


@unittest.skipUnless(BROWSER_SMOKE, GATE_REASON)
class WebUIBrowserSmokeTests(BrowserCase):
    """The gated smoke set."""

    def test_seeded_layout_audit(self):
        from unittest.mock import patch

        from print_handy import firmware_update, settings
        from print_handy.webui import firmware_page, screen, server, upload, walkthrough
        from tests.webui_layout_audit import (
            PAGE_ROUTES, PAGE_SELECTORS, VIEWPORTS, content_problems, measure_layout)

        self.login()
        data = self.httpd.settings_data
        printer = settings.default_printer_id(data)
        data["printers"].append({"id": "fixture-klipper", "model": "klipper.generic",
                                 "name": "Fixture Klipper", "services": {}})
        data["webui"]["controls_enabled"] = True
        self.httpd.screen_probe_func = lambda _pid: (True, "Seeded screen", screen.SOURCE_ZMOD)
        self.httpd.screen_snapshot_func = lambda _pid: (200, self.seed._png_preview(), "image/png")

        def fake_transport(method, path, body=None, timeout=None):
            if method == "GET" and path == firmware_update.UPDATE_STATUS_PATH:
                return {"result": {"busy": False, "version_info": {
                    "klipper": {"version": "v0.12.0-289", "remote_version": "v0.12.0-310",
                                "channel": "stable", "configured_type": "git_repo"},
                }}}
            if method == "GET" and path == firmware_update.PRINT_STATE_PATH:
                return {"result": {"status": {"print_stats": {"state": "standby"}}}}
            raise AssertionError(f"Unexpected firmware fixture call: {method} {path}")

        firmware = patch.object(firmware_page, "_default_transport", lambda _data: lambda _pid: fake_transport)
        firmware.start()
        self.addCleanup(firmware.stop)
        grant = upload.create_link(data, self.httpd.access.credential_fingerprint())
        service = server.chat_service_for(self.httpd)
        for entry in self.seed.chat_entries:
            service._append(entry)
        # Make the captured chat screenshots demonstrate the feature, not just
        # the fixture's unrelated ordinary conversation.
        color_sample = {"kind": "message", "content":
                        "Filament colors: Blue `#008BDA`, near-white `#FFFFFF`, near-black `#000000`."}
        service._append(color_sample)

        artifact_root = Path(os.environ.get("PRINT_HANDY_SCREENSHOT_DIR", self.tmp / "screenshots"))
        screenshots = artifact_root / "webui"
        screenshots.mkdir(parents=True, exist_ok=True)
        observations = {}
        checked_links = {}
        try:
            for width, height, label in VIEWPORTS:
                self.page.set_viewport_size({"width": width, "height": height})
                for pattern, (route, marker) in PAGE_ROUTES.items():
                    route = route.format(grant=grant, printer=printer)
                    safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", pattern.strip("/")).rstrip("_") or "home"
                    if "*" in pattern:
                        safe += "-detail"
                    with self.subTest(viewport=label, route=pattern):
                        if pattern == "/walkthrough":
                            walkthrough.restart(data)
                        error_start = len(self.page_errors), len(self.console_errors)
                        try:
                            response = self.page.goto(self.base + route, wait_until="load")
                            self.page.screenshot(path=str(screenshots / f"{label}-{safe}.png"), full_page=True)
                        finally:
                            if pattern == "/walkthrough":
                                walkthrough.save_state(data, {"step": 0, "done": True})
                        self.assertIsNotNone(response, pattern)
                        self.assertEqual(response.status, 200, pattern)
                        self.assertEqual(self.page.url, self.base + route, f"unexpected navigation for {pattern}")
                        self.assertIn("text/html", response.headers.get("content-type", ""), pattern)
                        if marker:
                            self.assertIn(marker, self.page.locator("body").inner_text(), pattern)
                        if pattern == "/chat":
                            transcript = self.page.locator(".chat-log")
                            self.assertIn("Blue #008BDA", transcript.inner_text())
                            self.assertEqual(transcript.locator('[data-color="#008BDA"]').count(), 1)
                            self.assertEqual(transcript.locator('[data-color="#FFFFFF"]').count(), 1)
                            self.assertEqual(transcript.locator('[data-color="#000000"]').count(), 1)
                        if selector := PAGE_SELECTORS.get(pattern):
                            self.assertEqual(self.page.locator(selector).count(), 1, pattern)
                        if pattern == "/printers/*/screen":
                            self.assertTrue(self.page.locator("#printer-screen").evaluate(
                                "img => img.complete && img.naturalWidth > 0"), "fixture screen frame did not load")
                        audit = measure_layout(self.page)
                        observations[f"{label}:{pattern}"] = audit
                        errors = self.page_errors[error_start[0]:] + self.console_errors[error_start[1]:]
                        self.assertEqual(errors, [], "browser errors on " + pattern)
                        self.assertLessEqual(audit["docWidth"], width + 2, f"document overflow {pattern}")
                        self.assertEqual(audit["overflow"], [], f"element overflow {pattern}")
                        self.assertEqual(audit["oneChar"], [], f"one-character line {pattern}")
                        self.assertEqual(content_problems(self.page), {}, f"unreadable content {pattern}")
                        if width == 375:
                            self.assertEqual(audit["smallTargets"], [], f"target below 44px {pattern}")
                        if pattern == "/":
                            header_metrics = self.page.evaluate("""() => {
                                const nav = document.querySelector("header.site nav.pills");
                                const tabs = Array.from(document.querySelectorAll("header.site nav.pills a")).map(el => {
                                    const r = el.getBoundingClientRect();
                                    return {top: r.top, height: r.height};
                                });
                                const quick = document.querySelector("header.site .header-quicklinks");
                                const wrap = document.querySelector("header.site .wrap");
                                const mainWrap = document.querySelector("main .wrap");
                                const wrapCs = getComputedStyle(wrap);
                                const mainCs = getComputedStyle(mainWrap);
                                return {
                                    overflowX: getComputedStyle(nav).overflowX,
                                    tabs,
                                    quickRight: quick.getBoundingClientRect().right,
                                    wrapContentRight: wrap.getBoundingClientRect().right - parseFloat(wrapCs.paddingRight),
                                    mainContentRight: mainWrap.getBoundingClientRect().right - parseFloat(mainCs.paddingRight),
                                };
                            }""")
                            if label == "mobile":
                                self.assertIn(header_metrics["overflowX"], ("auto", "scroll"))
                                first_top = header_metrics["tabs"][0]["top"]
                                for tab in header_metrics["tabs"]:
                                    self.assertLessEqual(abs(tab["top"] - first_top), 4.0)
                                    self.assertGreaterEqual(tab["height"], 44.0)
                            elif label in ("tablet", "desktop"):
                                self.assertLessEqual(abs(header_metrics["quickRight"] - header_metrics["wrapContentRight"]), 2.0)
                                self.assertLessEqual(abs(header_metrics["quickRight"] - header_metrics["mainContentRight"]), 2.0)
                        links = self.page.locator("header a[href], nav a[href]").evaluate_all("""els =>
                            els.map(a => new URL(a.href)).filter(u => u.origin === location.origin)
                               .map(u => u.pathname + u.search)""")
                        for href in sorted(set(links)):
                            if href not in checked_links:
                                checked_links[href] = self.page.request.get(
                                    self.base + href, headers={"Accept": "text/html"}).status
                        if width == 375:
                            self.assertEqual(audit["smallTargets"], [], f"target below 44px {pattern}")
        finally:
            (artifact_root / "layout-measurements.json").write_text(
                json.dumps(observations, indent=2, sort_keys=True), encoding="utf-8")

        self.assertIn("/", checked_links, "shell crawl did not find the status link")
        dead_links = sorted(link for link, code in checked_links.items() if code == 404)
        self.assertEqual(dead_links, [], "a header or nav link 404s")

    def test_route_inventory_is_complete_and_classified(self):
        from tests.webui_layout_audit import PAGE_PATTERNS, PAGE_ROUTES, assert_route_inventory

        assert_route_inventory()
        self.assertEqual(set(PAGE_ROUTES), set(PAGE_PATTERNS))

    def test_seeded_fixture_contains_isolated_records_and_spools(self):
        from print_handy.core import print_stats
        records, skipped = print_stats.load_records(self.seed.root / "vault")
        self.assertEqual(skipped, [])
        self.assertEqual(len(records), 40)
        self.assertEqual({row["status"] for row in records},
                         {"completed", "failed", "cancelled", "printing", "stale"})
        self.assertEqual(len(self.seed.fake_spoolman.spools), 10)
        from print_handy.core import design
        sessions = design.list_sessions(design.sessions_root(self.seed.cache))
        self.assertEqual(len(sessions), 3)
        png = (design.sessions_root(self.seed.cache) / sessions[0]["id"] / "turn-1.png").read_bytes()
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        offset = 8
        chunks = []
        while offset < len(png):
            length = int.from_bytes(png[offset:offset + 4], "big")
            chunk_type = png[offset + 4:offset + 8]
            payload = png[offset + 8:offset + 8 + length]
            crc = int.from_bytes(png[offset + 8 + length:offset + 12 + length], "big")
            self.assertEqual(crc, zlib.crc32(chunk_type + payload) & 0xFFFFFFFF)
            chunks.append(chunk_type)
            offset += 12 + length
        self.assertEqual(chunks, [b"IHDR", b"IDAT", b"IEND"])
        self.assertEqual(len(list((self.seed.archive / "seeded-multiplate").glob("*.gcode"))), 3)
        self.assertTrue(all(str(self.seed.root) in str(path)
                            for path in (self.seed.prints, self.seed.archive, self.seed.cache)))

    def test_seeded_pages_render_populated_data_and_chat(self):
        self.login()
        checks = {
            "/spools": ("Pink, PLA · #20", "866 g left"),
            "/data": ("Synthetic AD5X",),
            "/sliced": ("Long synthetic archive job title",),
        }
        for path, markers in checks.items():
            self.page.goto(self.base + path)
            for marker in markers:
                self.assertIn(marker, self.page.locator("body").inner_text(), path)
        from print_handy.webui import server as web_server
        service = web_server.chat_service_for(self.httpd)
        for entry in self.seed.chat_entries:
            service._append(entry)
        self.page.goto(self.base + "/chat")
        text = self.page.locator("body").inner_text()
        for marker in ("Can I slice this?", "Confirm before slicing", "Slice summary"):
            self.assertIn(marker, text)

    def test_ambient_global_probe_sees_every_listed_global(self):
        # A browser that stops exposing one of these as a configurable own
        # property would turn the probe off for it without any error.
        script = "(function(){return [%s];})();" % ",".join(AMBIENT_GLOBALS)
        self.page.route(self.base + "/ambient-probe", lambda route: route.fulfill(
            body=f"<!doctype html><script>{script}</script>", content_type="text/html"))
        self.page.goto(self.base + "/ambient-probe")
        self.page.evaluate("0")
        self.assertEqual(sorted(prop for _path, prop, _how, _caller in self.ambient_globals),
                         sorted(AMBIENT_GLOBALS))
        self.ambient_globals.clear()

    def _chat_view_metrics(self):
        return self.page.evaluate("""() => {
            const rows = document.querySelectorAll('#live-region .chat-log > li');
            const last = rows[rows.length - 1];
            const composer = document.querySelector('form.chat-composer');
            const input = document.getElementById('c-text');
            const send = composer.querySelector('button[type=submit]');
            const onTop = el => {
                const r = el.getBoundingClientRect();
                return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2) === el;
            };
            const box = composer.getBoundingClientRect();
            const row = last.getBoundingClientRect();
            return {lastText: last.innerText, lastTop: row.top, lastBottom: row.bottom,
                    composerTop: box.top, composerBottom: box.bottom, height: innerHeight,
                    inputOnTop: onTop(input), sendOnTop: onTop(send),
                    docWidth: document.documentElement.scrollWidth};
        }""")

    def _assert_newest_and_composer_in_view(self, metrics, newest, where):
        self.assertIn(newest, metrics["lastText"], where)
        self.assertGreaterEqual(metrics["composerTop"], 0, f"composer above the viewport {where}")
        self.assertLessEqual(metrics["composerBottom"], metrics["height"] + 1,
                             f"composer below the viewport {where}")
        self.assertTrue(metrics["inputOnTop"], f"message box covered {where}")
        self.assertTrue(metrics["sendOnTop"], f"Send covered {where}")
        self.assertGreaterEqual(metrics["lastTop"], 0, f"newest message above the viewport {where}")
        self.assertLessEqual(metrics["lastBottom"], metrics["composerTop"] + 1,
                             f"newest message below or under the composer {where}")

    def test_long_chat_keeps_newest_message_and_composer_in_view(self):
        """#1771: with a 50-message transcript at 375, 768 and 1440 the composer
        sits in the first viewport, the newest message is in view after load
        and after a reply, and nothing scrolls sideways."""
        import asyncio
        from unittest import mock

        from print_handy.bot.web import CHAT_ID
        from print_handy.webui import server as web_server
        from tests.webui_layout_audit import VIEWPORTS

        self.login()
        service = web_server.chat_service_for(self.httpd)
        for number in range(1, 51):
            kind = "operator" if number % 2 else "message"
            service._append({"kind": kind, "content": f"Seeded message {number}"})
        release = threading.Event()

        async def reply_when_released(event):
            # A turn often posts more than one message, so the reply can
            # outgrow the space the working row left above the composer.
            await asyncio.to_thread(release.wait, 30)
            await service.adapter.send(CHAT_ID, "Checking the model.\n\nIt fits the bed.")
            await service.adapter.send(CHAT_ID, "Slice summary: 3 plates, 2h 14m.\n\nPLA, 41 g.")
            await service.adapter.send(CHAT_ID, f"Reply to {event.text}")

        process = mock.patch.object(service.core, "process", reply_when_released)
        process.start()
        self.addCleanup(process.stop)
        self.addCleanup(release.set)
        newest = "Seeded message 50"
        for width, height, label in VIEWPORTS:
            with self.subTest(viewport=label):
                self.page.set_viewport_size({"width": width, "height": height})
                self.page.goto(self.base + "/chat", wait_until="load")
                metrics = self._chat_view_metrics()
                self._assert_newest_and_composer_in_view(metrics, newest, f"after load at {width}px")
                self.assertLessEqual(metrics["docWidth"], width + 2, f"horizontal scroll at {width}px")

                # The reply is held until the page is back from the post, so
                # it arrives through the page's poll, not in the next render.
                release.clear()
                self.page.fill("#c-text", f"question at {width}")
                with self.page.expect_navigation(wait_until="load"):
                    self.page.locator("form.chat-composer button[type=submit]").click()
                release.set()
                newest = f"Reply to question at {width}"
                self.page.locator("#live-region .chat-log > li:last-child",
                                  has_text=newest).wait_for(timeout=15000)
                metrics = self._chat_view_metrics()
                self._assert_newest_and_composer_in_view(metrics, newest, f"after a reply at {width}px")
                self.assertLessEqual(metrics["docWidth"], width + 2, f"horizontal scroll at {width}px")

    def test_login_page_renders_with_a_token_form(self):
        self.page.goto(self.base + "/login")
        self.assertEqual(self.page.title() != "", True)
        self.assertIsNotNone(self.page.query_selector('input[name="token"]'),
                             "the login page carries the token form")
        self.assertIn("token", self.page.content().lower())

    def test_login_lands_on_the_status_page(self):
        self.login()
        self.assertTrue(self.page.url.rstrip("/").endswith(
            (":%d" % self.httpd.server_address[1], "/")), self.page.url)
        self.assertIn("Flashforge AD5X", self.page.content(),
                      "the status page must show the real snapshot contract")
        self.assertNotIn("Print Handy error", self.page.content())

    def test_walkthrough_renders_and_advances(self):
        from print_handy.webui import walkthrough

        self.login()
        walkthrough.restart(self.settings_data)
        self.page.goto(self.base + "/walkthrough")
        self.assertTrue(self.page.url.endswith("/walkthrough"), self.page.url)
        self.assertEqual(self.page.locator('input[name="step"]').input_value(), "printer")
        self.assertIn("Printer", self.page.content())
        self.page.locator('button[name="action"][value="skip"]').click()
        self.assertEqual(self.page.locator('input[name="step"]').input_value(), "chat")

    def test_settings_tabs_switch_in_place_without_reloading(self):
        self.login()
        self.page.goto(self.base + "/config?section=printers")
        self.page.evaluate("window.__sameDocument = true")
        self.assertTrue(self.page.locator("#group-printers").is_visible())
        self.assertFalse(self.page.locator("#group-camera").is_visible())
        self.page.locator('.config-tabs a[data-section="camera"]').click()
        # Same document: no reload, so no jump back to the top of a new page.
        self.assertTrue(self.page.evaluate("window.__sameDocument === true"))
        self.assertTrue(self.page.locator("#group-camera").is_visible())
        self.assertFalse(self.page.locator("#group-printers").is_visible())
        self.assertTrue(self.page.url.endswith("/config?section=camera"), self.page.url)
        self.assertEqual(self.page.locator(
            '.config-tabs a[data-section="camera"]').get_attribute("aria-current"), "page")
        self.assertEqual(self.page.locator("#field-search").count(), 1)

    def test_settings_search_reaches_other_sections_and_advanced_fields(self):
        self.login()
        self.page.goto(self.base + "/config?section=printers")
        row = self.page.locator("#row-webui\\.controls_enabled")
        self.assertFalse(row.is_visible())
        search = self.page.locator("#field-search")
        search.fill("Web UI printer controls")
        # An advanced field of a section that was not the selected one.
        self.assertTrue(row.is_visible())
        self.assertTrue(self.page.locator("#group-webui").is_visible())
        self.assertFalse(self.page.locator("#group-printers").is_visible())
        search.fill("")
        self.assertTrue(self.page.locator("#group-printers").is_visible())
        self.assertFalse(self.page.locator("#group-webui").is_visible())

    def test_restart_setup_follows_the_selected_settings_tab(self):
        self.login()
        self.page.goto(self.base + "/config?section=printers")
        restart = self.page.get_by_role("button", name="Restart setup")
        self.assertTrue(restart.is_visible())
        self.page.locator('.config-tabs a[data-section="camera"]').click()
        self.assertFalse(restart.is_visible())
        self.page.locator('.config-tabs a[data-section="printers"]').click()
        self.assertTrue(restart.is_visible())
        self.page.goto(self.base + "/config?section=camera")
        self.assertFalse(restart.is_visible())

    def _open_fold_of(self, name):
        # Advanced fields sit in the closed "Show advanced settings" fold.
        self.page.locator(f'details.advanced-settings:has([name="{name}"]) > summary').click()

    def test_settings_edits_are_staged_and_saved_together(self):
        self.login()
        local = self.tmp / "local.yaml"
        before = local.read_text()
        self.page.goto(self.base + "/config?section=spools")
        bar, count = self.page.locator("div.staged-bar"), self.page.locator(".staged-count")
        self.assertFalse(bar.is_visible())
        # prompt_brand defaults on (#1718), so the change is switching it off.
        self.page.locator('input[name="spool.prompt_brand"]').uncheck()
        count.filter(has_text="1 unsaved change").wait_for()

        self.page.locator('.config-tabs a[data-section="camera"]').click()
        self._open_fold_of("visual_watch.sensitivity")
        sensitivity = self.page.locator('input[name="visual_watch.sensitivity"]')
        sensitivity.fill("99")
        count.filter(has_text="2 unsaved changes").wait_for()
        self.assertEqual(local.read_text(), before, "a staged edit must not be written")

        self.page.locator('.config-tabs a[data-section="spools"]').click()
        self._expected_settings_refusal = True
        try:
            with self.page.expect_response(lambda r: self._is_expected_refusal(r.url)) as result:
                bar.get_by_role("button", name="Save").click()
            self.assertEqual(result.value.status, 400)
            # The refusal lands on its row, and that row's section is opened.
            self.page.locator("#row-visual_watch\\.sensitivity .save-state").filter(
                has_text="at most 5").wait_for()
        finally:
            self._expected_settings_refusal = False
        self.assertTrue(sensitivity.is_visible())
        self.assertEqual(local.read_text(), before, "one refused value must hold back the whole save")

        sensitivity.fill("4")
        bar.get_by_role("button", name="Review").click()
        review = self.page.locator(".staged-review li")
        self.assertEqual(review.count(), 2)
        self.assertIn("On \u2192 Off", " ".join(review.all_text_contents()))
        bar.get_by_role("button", name="Save").click()
        count.filter(has_text="Saved. Restart Print Handy").wait_for()
        self.assertFalse(bar.get_by_role("button", name="Save").is_visible())
        self.assertTrue(self.page.locator(".restart-needed").is_visible())
        text = local.read_text()
        self.assertIn("prompt_brand: false", text)
        self.assertIn("sensitivity: 4", text)
        self.assertEqual(len(list(self.tmp.glob("local.yaml.bak-*"))), 1)

    def test_settings_discard_restores_and_a_dangerous_save_asks(self):
        self.login()
        local = self.tmp / "local.yaml"
        before = local.read_text()
        self.page.goto(self.base + "/config?section=platform")
        self._open_fold_of("discord.approval_all_users")
        bar, count = self.page.locator("div.staged-bar"), self.page.locator(".staged-count")

        def edit():
            self.page.locator('input[name="discord.approval_all_users"]').check()
            count.filter(has_text="1 unsaved change").wait_for()

        edit()
        bar.get_by_role("button", name="Discard").click()
        self.assertFalse(bar.is_visible())
        asked = []

        def answer(accept):
            def handle(dialog):
                asked.append(dialog.message)
                dialog.accept() if accept else dialog.dismiss()
            self.page.once("dialog", handle)

        edit()
        self._expected_settings_refusal = True
        try:
            answer(False)
            bar.get_by_role("button", name="Save").click()
            count.filter(has_text="Nothing was saved.").wait_for()
            self.assertEqual(local.read_text(), before)
            answer(True)
            bar.get_by_role("button", name="Save").click()
            count.filter(has_text="Saved. Restart Print Handy").wait_for()
        finally:
            self._expected_settings_refusal = False
        self.assertEqual(len(asked), 2)
        self.assertIn("approve a print start", asked[0])
        self.assertIn("approval_all_users: true", local.read_text())

    def test_settings_sections_are_a_picker_on_a_phone_and_a_list_on_desktop(self):
        self.login()
        picker = self.page.locator("#section-picker")
        tabs = self.page.locator(".config-tabs")
        self.page.set_viewport_size({"width": 375, "height": 812})
        self.page.goto(self.base + "/config?section=printers")
        self.assertTrue(picker.is_visible())
        self.assertFalse(tabs.is_visible())
        row = self.page.locator(".section-picker").bounding_box()
        self.assertLess(row["height"], 60, "the picker is one row")
        picker.select_option("camera")
        self.assertTrue(self.page.locator("#group-camera").is_visible())
        self.assertFalse(self.page.locator("#group-printers").is_visible())

        self.page.set_viewport_size({"width": 1440, "height": 900})
        self.assertFalse(picker.is_visible())
        self.assertTrue(tabs.is_visible())
        links = [link.bounding_box() for link in tabs.locator("a").all()]
        self.assertEqual(len({link["x"] for link in links}), 1, "the sections are one column")
        form = self.page.locator(".config-form").bounding_box()
        self.assertGreater(form["x"], links[0]["x"] + links[0]["width"] - 1)
        self.assertLess(form["y"], links[-1]["y"], "the form sits beside the list")

    def test_printer_editor_stages_edits_and_saves_through_the_same_bar(self):
        self.login()
        self.page.goto(self.base + "/printer-settings")
        name = self.page.locator('input[name="printer.name"], input[name="entry.name"]')
        name.fill("Renamed in a browser")
        bar, count = self.page.locator("div.staged-bar"), self.page.locator(".staged-count")
        count.filter(has_text="1 unsaved change").wait_for()
        self.assertNotIn("Renamed in a browser", (self.tmp / "local.yaml").read_text())
        with self.page.expect_response(self.base + "/config/save") as result:
            bar.get_by_role("button", name="Save").click()
        self.assertEqual(result.value.status, 200)
        count.filter(has_text="Saved. Restart Print Handy").wait_for()
        self.assertIn("Renamed in a browser", (self.tmp / "local.yaml").read_text())

    def test_control_post_refuses_browser_cookie_without_api_header(self):
        self.login()
        response = self.page.request.post(
            self.base + "/api/printers/default/emergency_stop",
            data={"confirm": True})
        self.assertEqual(response.status, 401,
                         "browser login cookies may never authorize printer commands")

    def test_camera_snapshot_serves_the_fake_frame(self):
        self.login()
        # The camera surface is the per-printer snapshot endpoint; a real
        # browser fetch of it must return the fake source's JPEG bytes.
        response = self.page.request.get(
            self.base + "/api/printers/default/camera/snapshot")
        self.assertEqual(response.status, 200, response.text() if response.status != 200 else "")
        self.assertEqual(response.headers.get("content-type"), "image/jpeg")
        self.assertEqual(response.body(), JPEG_BYTES)
        self.assertTrue(response.body().startswith(b"\xff\xd8"),
                        "the snapshot is a JPEG from the fake source")

    def test_embedded_printer_screen_only_sends_single_finger_taps(self):
        from print_handy.webui import printers_page

        roster = [{"id": "demo", "name": "Print Handy test printer",
                   "model": "flashforge.ad5x", "default": True}]
        html = printers_page.render(roster, form_token="fixture-csrf",
                                    screen_for=lambda _pid: True, screen_touch=True)
        with self.browser.new_context(viewport={"width": 375, "height": 812},
                                      is_mobile=True, has_touch=True) as context:
            page = context.new_page()
            page.on("pageerror", lambda exc: self.page_errors.append(str(exc)))
            posts = []

            def serve_touch(route):
                posts.append(route.request.post_data)
                route.fulfill(json={"ok": True, "detail": "Fixture recorded the tap."})

            page.route("**/*", lambda route: route.abort())
            page.route(self.base + "/printers/demo/screen/touch", serve_touch)
            page.route(self.base + "/api/printers/demo/screen/snapshot*",
                       lambda route: route.fulfill(content_type="image/jpeg", body=JPEG_BYTES))
            page.route(self.base + "/printers", lambda route: route.fulfill(body=html,
                       content_type="text/html"))
            page.goto(self.base + "/printers")
            image = page.locator("img[data-printer-screen]")
            image.scroll_into_view_if_needed()
            marker = page.locator(".printer-tap-marker")
            for sequence in ([['pointerdown', 0, 1], ['pointermove', 40, 1],
                              ['pointermove', 0, 1], ['pointerup', 0, 1]],
                             [['pointerdown', 0, 1], ['pointermove', 40, 1, True],
                              ['pointermove', 0, 1], ['pointerup', 0, 1]],
                             [['pointerdown', 0, 1], ['pointerdown', 30, 2],
                              ['pointerup', 30, 2], ['pointerup', 0, 1]],
                             [['pointerdown', 0, 1], ['pointerdown', 30, 2, True],
                              ['pointerup', 30, 2, True], ['pointerup', 0, 1]],
                             [['pointerdown', 0, 1], ['pointercancel', 0, 1],
                              ['pointerup', 0, 1]]):
                page.evaluate("""events => {
                    const img = document.querySelector('img[data-printer-screen]');
                    const rect = img.getBoundingClientRect();
                    for (const [type, dx, id, outside] of events) {
                        (outside ? document.body : img).dispatchEvent(new PointerEvent(type, {
                            bubbles: true, button: 0, pointerId: id, pointerType: 'touch',
                            isPrimary: id === 1, clientX: rect.left + rect.width / 2 + dx,
                            clientY: rect.top + rect.height / 2,
                        }));
                    }
                }""", sequence)
                self.assertFalse(marker.is_visible(), json.dumps(sequence))
            with page.expect_response(lambda response: response.url.endswith("/screen/touch")):
                image.tap()
            self.assertTrue(marker.is_visible())
            self.assertEqual(posts, ["_csrf=fixture-csrf&x=400&y=240"])

    def test_designs_page_is_one_conversation(self):
        """#1636: one message box starts the design, the reply and the turn's
        preview land in the thread (the page's own poll swaps them in),
        a question's button answers in place, and the next message iterates.
        The design pipeline is doubled as in tests/test_webui_design_workshop.py."""
        from unittest import mock

        from print_handy.bot.handlers import design as design_handler
        from print_handy.core import design
        from print_handy.runtime import _config

        sys.path.insert(0, str(ROOT / "tests"))
        from test_webui_design_workshop import GOOD, THICKER, _runner, _scripted

        self.settings_data["llm"] = {"chat_url": "http://design.test/v1", "model": "fake",
                                     "api_key_env": "LLM_API_KEY", "timeout_s": 20}
        self.settings_data["design"] = {"enabled": True, "model": "fake", "timeout_s": 30,
                                        "repair_attempts": 1}
        complete = _scripted([GOOD, THICKER])
        engine = mock.patch.object(design_handler, "_design_engine", lambda cfg, _c:
                                   design.DesignEngine(cfg["paths"]["cache"], complete,
                                                       cfg=cfg, runner=_runner))
        for patch in (engine, mock.patch.object(_config, "_override", self.settings_data)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(lambda: getattr(self.httpd, "chat_service", None)
                        and self.httpd.chat_service.close())

        self.login()
        self.page.goto(self.base + "/chat?view=design")
        self.assertEqual(self.page.locator("form.design-composer").count(), 1)
        self.page.fill("#d-text", "a 40x20 plate with two holes")
        self.page.locator("form.design-composer button[type=submit]").click()
        # The poll updates the page once the question is asked.
        question = self.page.locator(".chat-prompt button", has_text="Change it")
        question.wait_for(timeout=30000)
        log = self.page.locator("ol.chat-log")
        self.assertIn("a 40x20 plate with two holes", log.locator(".chat-op").first.inner_text())
        self.assertIn("Design turn 1", log.inner_text())
        preview = 'ol.chat-log img[src*="/preview?turn=1"]'
        image = self.page.locator(preview)
        self.assertEqual(image.count(), 1)
        # The question can show before the preview's fetch has finished.
        self.page.wait_for_function("sel => document.querySelector(sel)?.complete",
                                    arg=preview, timeout=30000)
        self.assertGreater(image.evaluate("img => img.naturalWidth"), 0,
                           "turn 1 preview did not decode")

        question.click()
        self.page.locator("ol.chat-log", has_text="Say the change").wait_for(timeout=30000)
        self.page.fill("#d-text", "give it a 6 mm lip")
        self.page.locator("form.design-composer button[type=submit]").click()
        self.page.locator('ol.chat-log img[src*="/preview?turn=2"]').wait_for(timeout=30000)
        self.assertIn("Design turn 2", self.page.locator("ol.chat-log").inner_text())
        self.assertEqual(self.page.locator("form.design-composer").count(), 1)

    def _held_design_turn(self):
        """Double the design pipeline (one good turn, then its question) and
        hold the turn until the returned event is set."""
        from unittest import mock

        from print_handy.bot.handlers import design as design_handler
        from print_handy.core import design
        from print_handy.runtime import _config

        sys.path.insert(0, str(ROOT / "tests"))
        from test_webui_design_workshop import GOOD, _runner, _scripted

        self.settings_data["llm"] = {"chat_url": "http://design.test/v1", "model": "fake",
                                     "api_key_env": "LLM_API_KEY", "timeout_s": 20}
        self.settings_data["design"] = {"enabled": True, "model": "fake", "timeout_s": 30,
                                        "repair_attempts": 1}
        complete = _scripted([GOOD])
        gate = threading.Event()
        self.addCleanup(gate.set)

        def held(messages):
            gate.wait(30)
            return complete(messages)

        engine = mock.patch.object(design_handler, "_design_engine", lambda cfg, _c:
                                   design.DesignEngine(cfg["paths"]["cache"], held,
                                                       cfg=cfg, runner=_runner))
        for patch in (engine, mock.patch.object(_config, "_override", self.settings_data)):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(lambda: getattr(self.httpd, "chat_service", None)
                        and self.httpd.chat_service.close())
        return gate

    def _start_design_turn(self, text):
        self.login()
        self.page.goto(self.base + "/chat?view=design")
        self.page.fill("#d-text", text)
        self.page.locator("form.design-composer button[type=submit]").click()
        self.page.locator("#design-live .chat-working").wait_for(timeout=30000)

    def _fail_one_design_fetch(self, failure, after):
        """Fail the design view's first in-place page fetch made once
        ``after()`` is true: ``"500"`` answers it with an error status,
        ``"abort"`` drops it. Later fetches pass. The event stream is closed
        (a 204 ends it without a reconnect) so only the page's poll follows
        the turn. Returns the failures made."""
        failed = []

        def page_fetch(route):
            if route.request.resource_type == "fetch" and not failed and after():
                failed.append(failure)
                if failure == "abort":
                    route.abort()
                else:
                    route.fulfill(status=500, body="")
            else:
                route.continue_()

        self.page.route(lambda url: "/api/v1/events" in url,
                        lambda route: route.fulfill(status=204))
        self.page.route(lambda url: url.endswith("/chat?view=design"), page_fetch)
        return failed

    def _take_injected_errors(self, failure):
        """The failed fetch is logged like any other; take exactly its lines
        out of the console errors the teardown checks."""
        expected = (["Failed to load resource: net::ERR_FAILED"] if failure == "abort" else
                    [f"HTTP 500: {self.base}/chat?view=design",
                     "Failed to load resource: the server responded with a status of 500 "
                     "(Internal Server Error)"])
        self.assertEqual(sorted(self.console_errors), sorted(expected))
        self.console_errors.clear()

    def test_design_view_updates_in_place_while_a_turn_runs(self):
        """#1771: a reply landing in the design view swaps the thread in place.
        The same document stays, so typed text and focus in the message box
        survive; a full reload used to wipe them."""
        gate = self._held_design_turn()
        self._start_design_turn("a 40x20 plate with two holes")
        self.page.evaluate("() => { window.keptDocument = true; }")
        self.page.fill("#d-text", "half typed")
        self.page.focus("#d-text")
        gate.set()
        self.page.locator(".chat-prompt button", has_text="Change it").wait_for(timeout=30000)
        self.assertIn("Design turn 1", self.page.locator("ol.chat-log").inner_text())
        self.assertTrue(self.page.evaluate("() => window.keptDocument === true"),
                        "the page reloaded instead of updating in place")
        self.assertEqual(self.page.input_value("#d-text"), "half typed")
        self.assertEqual(self.page.evaluate("() => document.activeElement.id"), "d-text")
        self.assertEqual(self.page.locator("#d-text-label").inner_text(), "Message")

    def test_design_view_retries_a_failed_page_fetch_while_the_turn_runs(self):
        """A page fetch that fails after the state changed is tried again on
        a later poll, so a reply landing mid-turn still shows."""
        self.settings_data["llm"] = {"chat_url": "http://design.test/v1", "model": "fake",
                                     "api_key_env": "LLM_API_KEY", "timeout_s": 20}
        self.settings_data["design"] = {"enabled": True, "model": "fake", "timeout_s": 30}
        reply = self._held_turns()
        replied = []
        failed = self._fail_one_design_fetch("500", after=lambda: bool(replied))
        self._start_design_turn("a bracket for a shelf")
        replied.append(True)
        reply("Still working on the bracket.", "a bracket for a shelf")
        self.page.locator("#design-live", has_text="Still working on the bracket.").wait_for(
            timeout=15000)
        self.assertEqual(failed, ["500"])
        self.assertEqual(self.page.locator("#design-live .chat-working").count(), 1)
        self._take_injected_errors("500")

    def test_design_view_shows_the_finished_turn_after_its_page_fetch_failed(self):
        """The poll does not stop on the state that finishes the turn until
        that state's page is in, so a failed fetch there is tried again."""
        gate = self._held_design_turn()
        finished = []

        def state(route):
            response = route.fetch()
            if not response.json().get("pending"):
                finished.append(True)
            route.fulfill(response=response)

        self.page.route(lambda url: url.endswith("/chat/state?view=design"), state)
        failed = self._fail_one_design_fetch("abort", after=lambda: bool(finished))
        self._start_design_turn("a 40x20 plate with two holes")
        gate.set()
        self.page.locator(".chat-prompt button", has_text="Change it").wait_for(timeout=15000)
        self.assertEqual(failed, ["abort"])
        self.assertIn("Design turn 1", self.page.locator("ol.chat-log").inner_text())
        self._take_injected_errors("abort")

    def _held_turns(self):
        """Double BotCore.process: a turn asks one question when its text ends
        in "?", otherwise it stays busy until the test ends. Returns
        reply(text, sent): a bot reply, through service.adapter.send, into the
        conversation the message ``sent`` was typed in."""
        import asyncio
        import time
        from unittest import mock

        from print_handy.bot import runtime, web
        from print_handy.core import link_intake
        from print_handy.webui import server as web_server

        service = web_server.chat_service_for(self.httpd)
        self.addCleanup(service.close)
        release = threading.Event()
        self.addCleanup(release.set)
        scopes = {}

        async def turn(event, **kwargs):
            scopes[event.text] = event.source.thread_id
            if event.text.endswith("?"):
                await link_intake.ask(service.adapter, event.source, runtime.session_key(event.source),
                                      "Which color?", ["Black", "White"])
            else:
                await asyncio.get_running_loop().run_in_executor(None, release.wait, 60)

        held = mock.patch.object(service.core, "process", turn)
        held.start()
        self.addCleanup(held.stop)

        def reply(text, sent):
            deadline = time.time() + 10
            while not any(sent in typed for typed in scopes) and time.time() < deadline:
                time.sleep(0.05)
            [scope] = [scope for typed, scope in scopes.items() if sent in typed]
            asyncio.run_coroutine_threadsafe(service.adapter.send(
                web.CHAT_ID, text, metadata={"thread_id": scope}), service._loop).result(10)

        return reply

    def _logged_in_page(self, **options):
        """A page in its own browser context: its own login, so its own chat."""
        context = self.browser.new_context(**options)
        page = context.new_page()
        page.on("pageerror", lambda exc: self.page_errors.append(str(exc)))
        page.goto(self.base + "/login")
        page.fill('input[name="token"]', TOKEN)
        page.click('button[type="submit"], input[type="submit"]')
        page.wait_for_load_state("load")
        return context, page

    def test_typed_text_and_focus_survive_an_incoming_reply(self):
        """#1763: a reply patches the transcript in place; a half-typed message
        and the focus stay where they were, and the page does not reload."""
        reply = self._held_turns()
        self.login()
        self.page.goto(self.base + "/chat")
        self.page.fill("#c-text", "slice the widget")
        self.page.locator("form.chat-composer button[type=submit]").click()
        self.page.locator("#live-region .chat-working").wait_for()
        self.page.evaluate("window.__sameDocument = true")
        self.page.fill("#c-text", "and make it blue")
        reply("Sliced. Ready when you are.", "slice the widget")
        self.page.locator("#live-region", has_text="Sliced. Ready when you are.").wait_for(timeout=15000)
        self.assertTrue(self.page.evaluate("window.__sameDocument === true"))
        self.assertEqual(self.page.input_value("#c-text"), "and make it blue")
        self.assertEqual(self.page.evaluate("document.activeElement.id"), "c-text")

    def test_chat_workflow_and_designs_follow_events_and_fall_back_without_them(self):
        """#1755: each page shows a reply the event stream announces; with the
        stream blocked it still does by its poll, and with JavaScript off by
        its no-script refresh."""
        self.settings_data["llm"] = {"chat_url": "http://design.test/v1", "model": "fake",
                                     "api_key_env": "LLM_API_KEY", "timeout_s": 20}
        self.settings_data["design"] = {"enabled": True, "model": "fake", "timeout_s": 30}
        reply = self._held_turns()
        # page: (its name, where its message is typed, the box, the form, its poll)
        pages = {"/chat": ("chat", "/chat", "#c-text", "form.chat-composer", "/chat/state"),
                 "/workflow": ("workflow", "/chat", "#c-text", "form.chat-composer", "/workflow/state"),
                 "/chat?view=design": ("design", "/chat?view=design", "#d-text", "form.design-composer",
                                       "/chat/state?view=design")}
        for path, (name, start, box, form, poll) in pages.items():
            for mode in ("events", "stream down", "no script"):
                with self.subTest(page=path, mode=mode):
                    context, page = self._logged_in_page(java_script_enabled=mode != "no script")
                    try:
                        self._reply_shows(reply, context, page, path, mode, start=start, box=box,
                                          form=form, poll=poll, sent=f"{mode} in the {name} page")
                    finally:
                        context.close()

    def _reply_shows(self, reply, context, page, path, mode, *, start, box, form, poll, sent):
        held_poll = mode == "events" and path != "/chat"
        # On /chat the message asks a question: the poll stops while one is
        # open, so only a stream event brings the reply in.
        asks = mode == "events" and path == "/chat"
        if mode == "stream down":
            context.route(lambda url: "/api/v1/events" in url, lambda route: route.abort())
        frozen = {}
        if held_poll:
            # The reload pages' poll is held at the state the page was
            # rendered with, so only a stream event reloads them.
            def freeze(route):
                frozen.setdefault("state", route.fetch().json())
                route.fulfill(json=frozen["state"])

            context.route(lambda url: url.endswith(poll), freeze)
        polled = []
        page.on("request", lambda request: polled.append(request.url) if poll in request.url else None)
        sent += "?" if asks else ""
        page.goto(self.base + start)
        page.fill(box, sent)
        page.locator(f"{form} button[type=submit]").click()
        page.wait_for_load_state("load")
        page.goto(self.base + path)
        if asks:
            page.locator(".chat-prompt").wait_for(timeout=15000)
            page.wait_for_timeout(1500)
            before = len(polled)
            page.wait_for_timeout(2000)
            self.assertEqual(len(polled), before, "the poll stopped once the question was open")
        while held_poll and "state" not in frozen:
            page.wait_for_timeout(100)
        text = f"Reply to {sent}"
        reply(text, sent)
        page.locator("body", has_text=text).wait_for(timeout=20000)

    def test_spools_page_has_no_horizontal_overflow_across_phone_and_tablet_widths(self):
        """#1762: Spools page passes layout audit at 375 / 390 / 430 / 768 and formats weights in whole grams."""
        from print_handy import settings
        from tests.webui_layout_audit import measure_layout

        self.login()
        printer = settings.default_printer_id(self.httpd.settings_data)
        self.seed.fake_spoolman.spools[20]["remaining_weight"] = 865.722
        route = f"/spools/{printer}"
        for width, height in ((375, 812), (390, 844), (430, 932), (768, 1024)):
            with self.subTest(width=width, height=height):
                self.page.set_viewport_size({"width": width, "height": height})
                response = self.page.goto(self.base + route, wait_until="load")
                self.assertIsNotNone(response)
                self.assertEqual(response.status, 200)
                body_text = self.page.locator("body").inner_text()
                self.assertIn("866 g", body_text)
                self.assertNotIn("865.722 g", body_text)
                audit = measure_layout(self.page)
                self.assertLessEqual(audit["docWidth"], width + 2, f"document overflow at {width}px")
                self.assertEqual(audit["overflow"], [], f"element overflow at {width}px")
                self.assertEqual(audit["oneChar"], [], f"one-character line at {width}px")
                if width <= 430:
                    self.assertEqual(audit["smallTargets"], [], f"small targets at {width}px")


if __name__ == "__main__":
    unittest.main()
