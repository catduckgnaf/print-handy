"""The #2230 viewport audit: what each page looks like at 375, 768 and 1440 px.

Real Chromium against the real loopback server, with the same gate as
``tests/test_webui_browser_smoke.py`` (``PRINT_HANDY_BROWSER_SMOKE=1`` plus
playwright), so it runs only in the "Web UI browser smoke (Chromium)" CI job.
The seeded route sweep there covers every page once. The tests here load the
pages #1757, #1764, #1765, #1768, #1769 and #1770 name with long titles, long
filament names and many rows, open every fold, and hold each page to the
limits those issues set.

Every page and width is saved as ``webui-audit/<width>-<page>.png`` in the
``webui-layout-screenshots`` artifact. The checks prove measurable layout in
one browser with synthetic data; they do not replace looking at the pictures
or at a real phone.
"""
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from print_handy.core import design
from print_handy.runtime import spool_sync
from print_handy.runtime.discord_print_summary import filament_label
from print_handy.webui import data as data_module
from tests.test_webui_browser_smoke import BROWSER_SMOKE, GATE_REASON, BrowserCase
from tests.webui_layout_audit import VIEWPORTS, measure_content, measure_layout

PHONE_HEIGHT = 812
# The kind of title that used to break as "Duck_Booken ds_PAIR_22m m" (#1768).
LONG_TITLE = "Duck_Bookends_PAIR_22mm articulated wall mounted headphone and controller holder, version 12"
LONG_FILAMENTS = {
    31: "PolyTerra Matte Sakura Pink High Speed Refill",
    37: "Silk Dual Color Chocolate Coffee and Champagne Gold",
    39: "Carbon Fiber Reinforced Charcoal Black Matte",
    41: "Glass Fiber Reinforced Translucent Smoke Gray",
}
PRINTING = {"state": "printing", "filename": "Duck_Bookends_PAIR_22mm_PLA_3h12m.gcode",
            "progress": 0.42, "hotend_c": 210.4, "bed_c": 60.2, "hotend_target_c": 210,
            "bed_target_c": 60, "layer": 130, "total_layers": 1100, "remaining_min": 125}
IDLE = {"state": "idle", "filename": "", "progress": None, "hotend_c": 23.0, "bed_c": 21.0,
        "hotend_target_c": 0, "bed_target_c": 0, "layer": None, "total_layers": None,
        "remaining_min": None}


@unittest.skipUnless(BROWSER_SMOKE, GATE_REASON)
class ViewportAuditTests(BrowserCase):
    """Each named page, seeded with long content, at the three audit widths."""

    def setUp(self):
        super().setUp()
        for filament_id, name in LONG_FILAMENTS.items():
            self.seed.fake_spoolman.filaments[filament_id]["name"] = name
        artifacts = Path(os.environ.get("PRINT_HANDY_SCREENSHOT_DIR", self.tmp / "screenshots"))
        self.shots = artifacts / "webui-audit"
        self.shots.mkdir(parents=True, exist_ok=True)
        self.measured = {}
        self.addCleanup(self._save_measurements)
        self.login()

    def _save_measurements(self):
        (self.shots / f"{self._testMethodName}.json").write_text(
            json.dumps(self.measured, indent=2, sort_keys=True), encoding="utf-8")

    # -- helpers -------------------------------------------------------

    def each_width(self):
        for width, height, _label in VIEWPORTS:
            self.page.set_viewport_size({"width": width, "height": height})
            yield width

    def open_page(self, route):
        response = self.page.goto(self.base + route, wait_until="load")
        self.assertEqual(response.status, 200, route)

    def open_folds(self):
        self.page.evaluate("document.querySelectorAll('main details').forEach(d => { d.open = true; })")

    def audit(self, name, width):
        """Photograph the page as it stands and check it can be read; returns the counts."""
        key = f"{width}-{name}"
        self.page.screenshot(path=str(self.shots / f"{key}.png"), full_page=True)
        boxes, content = measure_layout(self.page), measure_content(self.page)
        counts = content.pop("counts")
        problems = {kind: found for kind, found in content.items() if found}
        if boxes["docWidth"] > width:
            problems["document"] = boxes["docWidth"]
        for kind in ("overflow", "oneChar") + (("smallTargets",) if width == 375 else ()):
            if boxes[kind]:
                problems[kind] = boxes[kind]
        self.measured[key] = {"counts": counts, "problems": problems}
        with self.subTest(page=name, width=width):
            self.assertGreater(counts["words"], 0, "an empty page proves nothing")
            self.assertEqual(problems, {}, key)
        return counts

    def top_of(self, selector):
        return self.page.locator(selector).evaluate("e => e.getBoundingClientRect().top + scrollY")

    def box(self, selector):
        return self.page.locator(selector).first.evaluate(
            "e => { const r = e.getBoundingClientRect(); return {left: r.left, right: r.right, top: r.top}; }")

    def seed_live_status(self, live):
        self.httpd.printer_status_func = lambda printer_id: (200, {
            "ok": True, "id": printer_id, "name": "Workshop AD5X", "model": "flashforge.ad5x",
            "status": dict(live), "last_job": {"title": LONG_TITLE}})

    # -- #1764 Settings ------------------------------------------------

    def test_1764_every_settings_section(self):
        from print_handy.webui.pages import GROUPS

        for width in self.each_width():
            for section, heading in GROUPS:
                self.open_page(f"/config?section={section}")
                self.assertIn(heading, self.page.locator("main").inner_text())
                self.assertGreater(
                    # A section with no Basic field (AI) shows its advanced fold instead.
                    self.page.locator("main form input:visible, main form select:visible, "
                                      "main form textarea:visible, main form a:visible, "
                                      "main form details.advanced-settings > summary:visible").count(), 0,
                    f"{section} shows nothing to set")
                self.audit(f"settings-{section}", width)
                self.open_folds()
                counts = self.audit(f"settings-{section}-advanced", width)
                self.assertGreater(counts["helps"], 0, f"{section} has no help text to check")

    # -- #1765 Status --------------------------------------------------

    def test_1765_status(self):
        # The nickname would stand in for the long filament name on slot 1.
        del self.seed.fake_spoolman.spools[20]["extra"][spool_sync.PH_NICKNAME_FIELD]
        filaments = self.seed.fake_spoolman.filaments
        labels = [filament_label(name, filaments[number]["material"]) for number, name in LONG_FILAMENTS.items()]
        for state, live in (("idle", IDLE), ("printing", PRINTING)):
            self.seed_live_status(live)
            for width in self.each_width():
                self.open_page("/")
                text = self.page.locator("main").inner_text()
                for label in labels:
                    self.assertIn(label, text)
                self.audit(f"status-{state}", width)
                cards, side = self.box(".status-cards"), self.box(".status-side")
                before_advanced = self.top_of("#status-advanced")
                self.measured[f"{width}-status-{state}"]["beforeAdvanced"] = before_advanced
                with self.subTest(state=state, width=width):
                    if width == 1440:
                        head = self.box(".status-head")
                        self.assertGreater(side["left"], cards["right"], "the desktop has two columns")
                        self.assertEqual(head["left"], side["left"], "headline and history share a column")
                        self.assertLessEqual(abs(head["top"] - cards["top"]), 1)
                    else:
                        self.assertEqual(side["left"], cards["left"], "one column below the desktop width")
                    if width == 375:
                        self.assertLess(before_advanced, 1.5 * PHONE_HEIGHT,
                                        "a phone reaches Advanced within 1.5 screens")
                self.open_folds()
                self.audit(f"status-{state}-open", width)

    # -- #1768 Files ---------------------------------------------------

    def test_1768_files_pages(self):
        from print_handy.webui import upload

        data = self.httpd.settings_data
        for number in range(8):
            job = self.seed.archive / f"long-title-{number}"
            job.mkdir()
            plates = [f"plate_{plate}.gcode" for plate in range(1, 4)]
            for plate in plates:
                (job / plate).write_text("; synthetic plate\n", encoding="utf-8")
            (job / "JOB.json").write_text(json.dumps({
                # Two slices of each model, so repeats group on one card.
                "title": f"{LONG_TITLE}, color {number // 2}", "gcode": plates[0],
                "derived_plates": [{"gcode": plate, "name": plate} for plate in plates[1:]],
            }), encoding="utf-8")
        inbox = upload.inbox_dir(data)
        inbox.mkdir(parents=True, exist_ok=True)
        watched = self.tmp / "watched"
        watched.mkdir()
        for number in range(6):
            name = f"Duck_Bookends_PAIR_22mm articulated headphone holder {number}"
            (inbox / f"{name}.stl").write_bytes(b"solid fixture\nendsolid fixture\n")
            (watched / f"{name}.gcode").write_text(f"; synthetic {number}\nG28\n", encoding="utf-8")
        upload.create_link(data, self.httpd.access.credential_fingerprint())
        data["external_intake"] = {"enabled": True, "directory": str(watched)}
        sessions = sorted(design.sessions_root(self.seed.cache).glob("*/session.json"))
        self.assertTrue(sessions, "the seed has designs")
        for session in sessions:
            saved = json.loads(session.read_text(encoding="utf-8"))
            saved["description"] = LONG_TITLE
            session.write_text(json.dumps(saved), encoding="utf-8")
        # A watched file becomes a card once two visits see it unchanged.
        self.open_page("/external-intake")
        pages = (("sliced", "/sliced", LONG_TITLE), ("designs", "/chat?view=design", "Duck_Bookends_PAIR_22mm"),
                 ("inbox", "/upload", "Duck_Bookends_PAIR_22mm"),
                 ("external-intake", "/external-intake", "Duck_Bookends_PAIR_22mm"),
                 ("sources", "/sources", "Printables"))
        for width in self.each_width():
            for name, route, marker in pages:
                self.open_page(route)
                self.assertIn(marker, self.page.locator("main").inner_text(), name)
                self.audit(f"files-{name}", width)
                self.open_folds()
                self.audit(f"files-{name}-open", width)

    # -- #1769 Print cost ----------------------------------------------

    def test_1769_print_cost(self):
        for width in self.each_width():
            self.open_page("/cost")
            self.audit("cost", width)
            height = self.page.evaluate("document.documentElement.scrollHeight")
            self.measured[f"{width}-cost"]["pageHeight"] = height
            if width == 375:
                with self.subTest("phone height"):
                    self.assertLess(height, 2 * PHONE_HEIGHT, "a phone shows the form in under two screens")
            self.open_folds()
            counts = self.audit("cost-advanced", width)
            self.assertGreaterEqual(counts["helps"], 9, "every defaulted input carries its note")
            self.page.fill("#cost-amount", "123.4")
            self.page.fill("#cost-hours", "3.5")
            with self.page.expect_navigation(wait_until="load"):
                self.page.locator(".cost-submit button").click()
            self.assertEqual(self.page.locator("#cost-result").count(), 1)
            self.audit("cost-result", width)

    # -- #1770 Printers and Firmware -----------------------------------

    def seed_firmware(self):
        from print_handy import firmware_feed, firmware_update
        from print_handy.webui import firmware_page

        lines = []
        for number, (kind, name) in enumerate((
                ("firmware", "ZMod for Flashforge Adventurer 5M and AD5X"), ("firmware", "Klipper"),
                ("firmware", "Forge-X"), ("stock", "Flashforge stock firmware"), ("stock", "QIDI stock firmware"),
                ("plugin", "Bambufy multicolor plugin"), ("plugin", "OrcaSlicer network plugin"))):
            release = {"version": f"v1.{number}.12-rc3-build20261118", "tag": "release",
                       "published_at": "2026-11-18T10:00:00Z",
                       "url": "https://github.com/example/firmware/releases/tag/release"}
            lines.append({"id": f"line-{number}", "name": name, "kind": kind,
                          "models": ["flashforge.ad5x", "klipper.generic"],
                          "update": "Its own updater on the printer screen, or a USB stick with the release file.",
                          "latest": release, "latest_stable": release, "audited": "v1.0.9-build20260930"})
        feed = firmware_feed.parse({"schema": firmware_feed.SCHEMA,
                                    "generated_at": "2026-11-18T10:00:00Z", "firmware": lines})

        def transport(method, path, body=None, timeout=None):
            if method == "GET" and path == firmware_update.UPDATE_STATUS_PATH:
                return {"result": {"busy": False, "version_info": {
                    name: {"version": "v0.12.0-289", "remote_version": "v0.12.0-310",
                           "channel": "stable", "configured_type": "git_repo"}
                    for name in ("klipper", "moonraker", "KlipperScreen")}}}
            if method == "GET" and path == firmware_update.PRINT_STATE_PATH:
                return {"result": {"status": {"print_stats": {"state": "standby"}}}}
            raise AssertionError(f"Unexpected firmware fixture call: {method} {path}")

        for patch in (mock.patch.object(firmware_feed, "_shared", firmware_feed.FeedCache(fetcher=lambda: feed)),
                      mock.patch.object(firmware_page, "_default_transport", lambda _data: lambda _pid: transport)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_1770_printers_and_firmware(self):
        data = self.httpd.settings_data
        data["printers"].append({"id": "fixture-klipper", "model": "klipper.generic",
                                 "name": "Garage workbench Klipper printer with the hardened nozzle",
                                 "services": {}})
        data["webui"]["controls_enabled"] = True
        self.seed_live_status(PRINTING)
        self.seed_firmware()
        for width in self.each_width():
            for name, route in (("printers", "/printers"), ("firmware", "/firmware"),
                                ("firmware-checked", "/firmware?printer=fixture-klipper")):
                self.open_page(route)
                self.audit(name, width)
                self.open_folds()
                counts = self.audit(f"{name}-open", width)
                if width > 640 and name != "printers":
                    # Four headers in each of the three groups, per printer and in the catalog.
                    self.assertGreaterEqual(counts["headers"], 24, "the firmware tables show their headers")

    # -- #1757 Restock -------------------------------------------------

    def test_1757_restock_list(self):
        colors = [*LONG_FILAMENTS.values(), *(f"Limited Edition Metallic Autumn Copper Batch {n}" for n in range(6))]
        started = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        for number, color in enumerate(colors):
            (self.seed.prints / f"restock-{number}.json").write_text(json.dumps({
                "print_number": 100 + number, "title": LONG_TITLE, "status": "completed",
                "printer": "Synthetic AD5X", "started_at": started, "print_duration_seconds": 3600,
                "filament_used_g": 900.0, "filament_material": "PLA", "filament_color": color}), encoding="utf-8")
        data_module.clear_cache()  # signing in opened Status, which cached the records
        for width in self.each_width():
            self.open_page("/data")
            section = self.page.locator("#data-running-low")
            self.assertEqual(section.locator("table").count(), 0, "cards, not a table")
            lists = section.locator(".restock-cards").evaluate_all("""lists => lists.map(list =>
                [...list.children].map(card => { const r = card.getBoundingClientRect();
                  return {left: r.left, right: r.right, top: r.top, bottom: r.bottom}; }))""")
            self.assertEqual(len(lists), 2, "running low and restock")
            for cards in lists:
                self.assertGreaterEqual(len(cards), len(colors))
                for card in cards:
                    self.assertGreaterEqual(card["left"], 0)
                    self.assertLessEqual(card["right"], width)
                if width == 375:
                    self.assertEqual({card["left"] for card in cards}, {cards[0]["left"]}, "one card per row")
                    for above, below in zip(cards, cards[1:], strict=False):
                        self.assertGreaterEqual(below["top"], above["bottom"], "cards do not overlap")
            self.audit("data-restock", width)
            self.open_folds()
            self.audit("data-restock-open", width)


if __name__ == "__main__":
    unittest.main()
